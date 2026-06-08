"""
infra/sensor_hub_lifecycle.py — 센서 허브 인스턴스 생명주기 및 Phase 3 자율 기동(Ambient) 런타임 제어

병목 ② 교정 완료:
- Lazy Singleton: 어떤 진입 경로(FastAPI / ADK CLI)에서든 동일 인스턴스
- 최초 get_sensor_hub() 호출 시 자동 start()
- stop()은 멱등(idempotent) — 여러 번 호출해도 안전
- atexit로 프로세스 종료 시 자동 정리 (ADK CLI 대비)
- FastAPI는 shutdown_event에서 명시적 stop() 가능 (이중 안전)
"""
from __future__ import annotations

import os
import atexit
import logging
import threading
import asyncio
from datetime import datetime
from typing import Optional, Any

from domain.telemetry_repository import SQLiteTelemetryStore
from infra.mqtt_sensor_hub import MqttSensorHub

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_instance: Optional[MqttSensorHub] = None
_store_instance: Optional[SQLiteTelemetryStore] = None
_started = False
_stopped = False

# ── Phase 3: Ambient Reflex & Dormancy Gate State ──
main_event_loop: Optional[asyncio.AbstractEventLoop] = None
workflow_runner: Optional[Any] = None  # Lazily imported InMemoryRunner

# Flapping/De-bouncing Guard: (device_id, anomaly_type) -> session_id
_active_ambient_sessions: dict[tuple[str, str], str] = {}
_completed_sessions: set[str] = set()


def set_main_event_loop(loop: asyncio.AbstractEventLoop):
    """메인 비동기 이벤트 루프 및 InMemoryRunner 등록."""
    global main_event_loop, workflow_runner
    with _lock:
        main_event_loop = loop
        from google.adk.runners import InMemoryRunner
        from agent import root_agent
        workflow_runner = InMemoryRunner(node=root_agent, app_name="smart_farm_ambient")
        # auto_create_session 속성을 True로 활성화하여 세션 자동 생성을 강제합니다.
        workflow_runner.auto_create_session = True
        logger.info("Main event loop and InMemoryRunner successfully registered to lifecycle.")


def get_workflow_runner():
    """등록된 워크플로우 러너 접근자."""
    return workflow_runner


def mark_session_completed(session_id: str):
    """세션이 최종적으로 종료 및 완료되었음을 기록 (플래핑 락 해제)."""
    with _lock:
        _completed_sessions.add(session_id)
        logger.info(f"Session {session_id} marked as completed in lifecycle.")


def _trigger_ambient_workflow(event):
    """MqttSensorHub의 _emit_anomaly 콜백에 연결되어 실행되는 자율 기동 함수.

    동기 스레드인 telemetry-writer에서 호출되므로, run_coroutine_threadsafe를 통해
    메인 비동기 이벤트 루프 상에서 워크플로우를 기동시킵니다.
    """
    global main_event_loop, workflow_runner
    
    device_id = str(event.device_id)
    anomaly_type = str(event.anomaly_type)
    
    # ── [플래핑 가드] 중복 기동 차단 (Throttling) ──
    with _lock:
        active_session_id = _active_ambient_sessions.get((device_id, anomaly_type))
        if active_session_id and active_session_id not in _completed_sessions:
            logger.info(f"Flapping Guard: 동일 장치({device_id}) 및 이상 유형({anomaly_type})에 대해 "
                        f"이미 실행 중이거나 휴면(Dormant) 상태인 세션({active_session_id})이 있어 기동을 차단합니다.")
            return

    if main_event_loop is None or not main_event_loop.is_running():
        logger.warning("Main event loop is not registered or not running. Ambient trigger skipped.")
        return

    # 세션 ID 발급 및 기록
    session_id = f"ambient_{device_id}_{anomaly_type}_{int(datetime.now().timestamp())}"
    with _lock:
        _active_ambient_sessions[(device_id, anomaly_type)] = session_id

    # 비동기 실행 태스크
    async def run_ambient():
        logger.warning(f"🚨 [Ambient Trigger] 이상 감지: {anomaly_type} ({event.message}) -> 워크플로우 자율 기동. Session ID: {session_id}")
        query = f"경보 발생: {event.message}. 현재 스마트팜 환경을 분석하고 권장사항을 작성해줘."
        
        try:
            from google.genai import types
            
            # 이중 안전 장치: 세션 수동 명시적 생성 선행
            await workflow_runner.session_service.create_session(
                app_name="smart_farm_ambient",
                user_id="ambient_system",
                session_id=session_id
            )
            
            # query 문자열을 types.Content로 감싸서 run_async의 규격 충족
            new_message = types.Content(role="user", parts=[types.Part(text=query)])
            
            has_paused = False
            async for ev in workflow_runner.run_async(
                user_id="ambient_system",
                session_id=session_id,
                new_message=new_message
            ):
                from google.adk.workflow.utils._workflow_hitl_utils import has_request_input_function_call
                if has_request_input_function_call(ev):
                    logger.warning(f"⚠️ [Dormancy Gate Actived] 제어 승인 대기로 인해 워크플로우가 안전하게 일시 정지(Dormant) 되었습니다. Session ID: {session_id}")
                    has_paused = True
            
            # 일시 정지하지 않고 완전히 종료된 워크플로우인 경우 완료 처리
            if not has_paused:
                mark_session_completed(session_id)
                logger.info(f"Workflow completed immediately without dormancy. Session ID: {session_id}")
                
        except Exception as ex:
            logger.error(f"Error executing ambient workflow {session_id}: {ex}")
            # 에러 발생 시에도 블록을 풀기 위해 완료 마크
            mark_session_completed(session_id)

    # 비동기 루프에 스레드 세이프하게 등록
    asyncio.run_coroutine_threadsafe(run_ambient(), main_event_loop)


def get_sensor_hub() -> MqttSensorHub:
    """센서 허브 Lazy Singleton.

    최초 호출 시:
    1. SQLiteTelemetryStore 생성
    2. MqttSensorHub 생성
    3. sensor_hub.start() 호출
    4. atexit에 stop() 등록
    """
    global _instance, _store_instance, _started, _stopped

    if _instance is not None and _started:
        return _instance  # Fast path (lock-free)

    with _lock:
        if _instance is not None and _started:
            return _instance  # Double-check

        broker = os.getenv("MQTT_BROKER_HOST",
                           os.getenv("MQTT_BROKER", "mosquitto"))
        port = int(os.getenv("MQTT_BROKER_PORT",
                             os.getenv("MQTT_PORT", "1883")))
        db_path = os.getenv("TELEMETRY_DB_PATH", "telemetry.db")

        if _store_instance is None:
            _store_instance = SQLiteTelemetryStore(db_path=db_path)

        if _instance is None:
            _instance = MqttSensorHub(
                broker=broker,
                port=port,
                telemetry_store=_store_instance,
                anomaly_callback=_trigger_ambient_workflow  # Callback 연결
            )

        if not _started and not _stopped:
            _instance.start()
            _started = True
            atexit.register(shutdown_sensor_hub)
            logger.info(f"SensorHub singleton started: {broker}:{port}")

        return _instance


def get_telemetry_store() -> SQLiteTelemetryStore:
    """TelemetryStore 접근자. get_sensor_hub() 전이라도 안전."""
    global _store_instance
    if _store_instance is None:
        with _lock:
            if _store_instance is None:
                db_path = os.getenv("TELEMETRY_DB_PATH", "telemetry.db")
                _store_instance = SQLiteTelemetryStore(db_path=db_path)
    return _store_instance


def shutdown_sensor_hub() -> None:
    """멱등 셧다운. 여러 번 호출해도 안전."""
    global _started, _stopped
    with _lock:
        if _instance and _started and not _stopped:
            _instance.stop()
            _stopped = True
            logger.info("SensorHub singleton stopped")
        if _store_instance:
            _store_instance.close()
