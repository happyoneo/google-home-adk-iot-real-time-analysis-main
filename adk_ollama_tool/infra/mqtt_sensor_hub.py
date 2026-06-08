"""
infra/mqtt_sensor_hub.py — MQTT 센서 데이터 수신 및 텔레메트리 DB 동기화 레이어

병목 ① 교정 완료:
- Producer-Consumer Queue 패턴: MQTT 콜백은 queue.put()만 수행 (~1μs)
- 전용 Writer Thread: 큐를 drain하여 배치 DB 저장 + 이상 감지
- 인메모리 캐시 갱신은 MQTT 스레드에서 즉시 수행 (읽기 지연 제로)
- Graceful Shutdown: 큐 잔여분 flush 보장

아키텍트 가드레일:
- Writer loop 내 개별 센서 처리를 try-except로 격리 (독약 패킷 방어)
"""
from __future__ import annotations

import logging
import queue
import threading
import json
import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

import paho.mqtt.client as mqtt
import pytz

from domain.constants import (
    DeviceId, MqttTopic, TOPIC_TO_DEVICE, TOMATO,
    SENSOR_TEMP_VALID_RANGE, SENSOR_HUMIDITY_VALID_RANGE, AnomalyType,
)
from domain.models import SensorReading, AnomalyEvent, TelemetrySnapshot
from domain.telemetry_repository import TelemetryStore

logger = logging.getLogger(__name__)
KST = pytz.timezone("Asia/Seoul")

AnomalyCallback = Callable[[AnomalyEvent], None]


@dataclass
class _SensorMessage:
    """MQTT 스레드 → Writer 스레드 전달용 내부 메시지."""
    reading: SensorReading


class MqttSensorHub:
    """MQTT 센서 데이터 수신 및 동기화 허브.

    Producer-Consumer 패턴:
    - MQTT 네트워크 스레드 (Producer): 검증 + 캐시 갱신 + queue.put()
    - Writer 스레드 (Consumer): queue drain → 배치 DB INSERT → 이상 감지
    """

    WRITER_DRAIN_INTERVAL = 0.1   # 100ms 배치 윈도우
    WRITER_MAX_BATCH = 50         # 1회 배치 최대 건수

    def __init__(self, broker: str, port: int, telemetry_store: TelemetryStore,
                 anomaly_callback: Optional[AnomalyCallback] = None):
        self._broker = broker
        self._port = port
        self._store = telemetry_store
        self._anomaly_callback = anomaly_callback
        self._lock = threading.Lock()
        self._latest_cache: dict[DeviceId, SensorReading] = {}
        self._control_futures: dict[str, tuple[asyncio.Future[dict], asyncio.AbstractEventLoop]] = {}

        # Producer-Consumer Queue
        self._write_queue: queue.Queue[_SensorMessage] = queue.Queue(maxsize=1000)
        self._writer_thread: Optional[threading.Thread] = None
        self._shutdown_event = threading.Event()

        # MQTT 클라이언트
        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect

    def register_control_future(self, proposal_id: str, loop: asyncio.AbstractEventLoop) -> asyncio.Future[dict]:
        """비동기 제어 응답을 대기하기 위한 Future 객체를 생성하고 등록합니다."""
        fut = loop.create_future()
        self._control_futures[proposal_id] = (fut, loop)
        return fut

    def start(self) -> None:
        """MQTT + Writer 스레드 시작."""
        # Writer 스레드 먼저 시작 (큐 소비자 준비 후 생산 시작)
        self._shutdown_event.clear()
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="telemetry-writer",
            daemon=True)
        self._writer_thread.start()

        # MQTT 연결
        try:
            self._client.connect(self._broker, self._port, keepalive=60)
            self._client.loop_start()
            logger.info(f"MqttSensorHub started: {self._broker}:{self._port}")
        except Exception as e:
            logger.error(f"MQTT connection failed: {e}")

    def stop(self) -> None:
        """Graceful shutdown: 큐 잔여분 flush 후 종료."""
        logger.info("MqttSensorHub stopping...")
        self._client.loop_stop()
        self._client.disconnect()
        self._shutdown_event.set()
        if self._writer_thread and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=5.0)
        logger.info("MqttSensorHub stopped")

    # ── MQTT 콜백 (Producer) ─────────────────────────────────

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            logger.info("MqttSensorHub connected to broker")
            for topic in MqttTopic:
                if topic == MqttTopic.CONTROL_REQUEST:
                    continue
                client.subscribe(str(topic))
                logger.info(f"Subscribed to {topic}")
        else:
            logger.error(f"MQTT connection failed: rc={rc}")

    def _on_disconnect(self, client, userdata, flags=None, rc=None, properties=None):
        logger.warning(f"MqttSensorHub disconnected: rc={rc}")

    def _on_message(self, client, userdata, msg):
        """MQTT 네트워크 스레드: 검증 + 캐시 갱신 + 큐 전달.
        실행 시간 목표: < 100μs. DB I/O 절대 금지."""
        topic = msg.topic
        try:
            payload = msg.payload.decode("utf-8").strip()
        except UnicodeDecodeError as e:
            logger.error(f"Unicode decode error on {topic}: {e}")
            return

        # 제어 응답 처리 (대뇌의 요청에 대한 아두이노의 피드백)
        if topic == MqttTopic.CONTROL_RESPONSE:
            try:
                data = json.loads(payload)
                proposal_id = data.get("proposal_id")
                if proposal_id in self._control_futures:
                    fut, loop = self._control_futures.pop(proposal_id)
                    # 스레드 안전하게 메인 루프에서 완료 처리
                    loop.call_soon_threadsafe(fut.set_result, data)
            except Exception as e:
                logger.error(f"Error handling control response: {e}")
            return

        # 센서 데이터 수집 처리
        try:
            value = float(payload)
        except ValueError as e:
            logger.error(f"Invalid numeric payload on {topic}: {payload} - {e}")
            return

        device_id = TOPIC_TO_DEVICE.get(topic)
        if device_id is None:
            logger.warning(f"Unknown MQTT topic: {topic}")
            return

        unit = "°C" if device_id == DeviceId.INDOOR_TEMPERATURE else "%"
        valid_range = (SENSOR_TEMP_VALID_RANGE
                       if device_id == DeviceId.INDOOR_TEMPERATURE
                       else SENSOR_HUMIDITY_VALID_RANGE)
        is_valid = valid_range[0] <= value <= valid_range[1]
        now = datetime.now(KST)

        reading = SensorReading(
            device_id=device_id, value=value, unit=unit,
            timestamp=now, is_valid=is_valid, raw_payload=payload)

        # ① 인메모리 캐시 즉시 갱신 (읽기 지연 제로)
        with self._lock:
            self._latest_cache[device_id] = reading

        # ② 큐에 전달 (비블로킹, DB I/O는 Writer에게 위임)
        try:
            self._write_queue.put_nowait(_SensorMessage(reading=reading))
        except queue.Full:
            logger.error(f"Write queue full — dropping {device_id}={value}. "
                         "시스템 과부하 의심.")

    # ── Writer 스레드 (Consumer) ──────────────────────────────

    def _writer_loop(self) -> None:
        """전용 Writer 스레드: 큐 drain → 배치 DB 저장 → 이상 감지."""
        logger.info("Writer thread started")
        while not self._shutdown_event.is_set():
            batch = self._drain_queue()
            if not batch:
                continue
            self._process_batch(batch)

        # Graceful shutdown: 잔여 큐 flush
        final_batch = self._drain_queue()
        if final_batch:
            self._process_batch(final_batch)
        logger.info("Writer thread stopped")

    def _process_batch(self, batch: list[_SensorMessage]) -> None:
        """배치 처리: DB 저장 + 이상 감지. 독약 패킷 방어 포함."""
        valid_readings: list[SensorReading] = []
        invalid_readings: list[SensorReading] = []

        for msg in batch:
            if msg.reading.is_valid:
                valid_readings.append(msg.reading)
            else:
                invalid_readings.append(msg.reading)

        # 배치 DB 저장
        if valid_readings:
            try:
                self._store.save_readings_batch(valid_readings)
            except Exception as e:
                logger.error(f"Batch save_readings failed: {e}")

        # 이상 감지 — 개별 처리 try-except 격리 (독약 패킷 방어)
        for reading in valid_readings:
            try:
                self._check_anomaly(reading)
            except Exception as e:
                logger.error(f"Anomaly check failed for {reading.device_id}="
                             f"{reading.value}: {e}")

        for reading in invalid_readings:
            try:
                self._emit_anomaly(AnomalyEvent(
                    anomaly_type=AnomalyType.SENSOR_INVALID,
                    device_id=reading.device_id,
                    current_value=reading.value,
                    threshold_value=0.0,
                    detected_at=reading.timestamp,
                    message=f"Out-of-range: {reading.device_id}={reading.value}",
                    severity="warning"))
            except Exception as e:
                logger.error(f"Invalid reading anomaly emit failed: {e}")

    def _drain_queue(self) -> list[_SensorMessage]:
        """배치 윈도우(100ms) 동안 큐에서 메시지 수집."""
        batch: list[_SensorMessage] = []
        try:
            first = self._write_queue.get(timeout=self.WRITER_DRAIN_INTERVAL)
            batch.append(first)
        except queue.Empty:
            return batch

        while len(batch) < self.WRITER_MAX_BATCH:
            try:
                batch.append(self._write_queue.get_nowait())
            except queue.Empty:
                break
        return batch

    # ── 이상 감지 ────────────────────────────────────────────

    def _check_anomaly(self, reading: SensorReading) -> None:
        """방울토마토 생육 임계치 기반 이상 감지."""
        checks: list[tuple] = []
        if reading.device_id == DeviceId.INDOOR_TEMPERATURE:
            if reading.value > TOMATO.temp_max:
                checks.append((AnomalyType.HEAT_WAVE, TOMATO.temp_max,
                    f"폭염 경보: {reading.value}°C > {TOMATO.temp_max}°C", "critical"))
            elif reading.value < TOMATO.temp_min:
                checks.append((AnomalyType.FROST_RISK, TOMATO.temp_min,
                    f"저온 경보: {reading.value}°C < {TOMATO.temp_min}°C", "critical"))
        elif reading.device_id == DeviceId.INDOOR_HUMIDITY:
            if reading.value > TOMATO.humidity_max:
                checks.append((AnomalyType.OVER_HUMID, TOMATO.humidity_max,
                    f"과습 경보: {reading.value}% > {TOMATO.humidity_max}%", "warning"))
            elif reading.value < TOMATO.humidity_min:
                checks.append((AnomalyType.UNDER_HUMID, TOMATO.humidity_min,
                    f"과건 경보: {reading.value}% < {TOMATO.humidity_min}%", "warning"))

        for atype, threshold, msg, sev in checks:
            self._emit_anomaly(AnomalyEvent(
                anomaly_type=atype, device_id=reading.device_id,
                current_value=reading.value, threshold_value=threshold,
                detected_at=reading.timestamp, message=msg, severity=sev))

    def _emit_anomaly(self, event: AnomalyEvent) -> None:
        """이상 이벤트 저장 및 콜백."""
        logger.warning(f"ANOMALY: {event.anomaly_type} — {event.message}")
        try:
            self._store.save_anomaly(event)
        except Exception as e:
            logger.error(f"Anomaly save failed: {e}")
        if self._anomaly_callback:
            try:
                self._anomaly_callback(event)
            except Exception as e:
                logger.error(f"Anomaly callback error: {e}")

    # ── 외부 조회 인터페이스 ──────────────────────────────────

    def get_latest_snapshot(self) -> TelemetrySnapshot:
        """인메모리 캐시에서 최신 스냅샷 반환 (빠른 응답용)."""
        with self._lock:
            return TelemetrySnapshot(
                temperature=self._latest_cache.get(DeviceId.INDOOR_TEMPERATURE),
                humidity=self._latest_cache.get(DeviceId.INDOOR_HUMIDITY),
                captured_at=datetime.now(KST))

    def get_indoor_status_compat(self) -> dict:
        """기존 SmartHomeAgent._state 호환 응답.
        /get_indoor_status/ 엔드포인트 규격 보존."""
        snapshot = self.get_latest_snapshot()
        result = {"temperature": "N/A", "humidity": "N/A",
                  "temperature_updated": None, "humidity_updated": None,
                  "online": False}
        if snapshot.temperature:
            result["temperature"] = snapshot.temperature.value
            result["temperature_updated"] = snapshot.temperature.timestamp.isoformat()
            result["online"] = True
        if snapshot.humidity:
            result["humidity"] = snapshot.humidity.value
            result["humidity_updated"] = snapshot.humidity.timestamp.isoformat()
        return result
