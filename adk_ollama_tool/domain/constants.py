"""
domain/constants.py — 방울토마토 스마트팜 하드웨어 인터페이스 상수 정의

이 파일의 상수는 물리 장치 및 외부 시스템과의 계약(Contract)이므로
변경 시 하드웨어 팀과의 협의가 필수적입니다.
"""
from enum import StrEnum
from dataclasses import dataclass


# ── 장치 식별자 (Google Home SYNC 응답과 1:1 매핑) ──
class DeviceId(StrEnum):
    INDOOR_TEMPERATURE = "indoor-temperature"
    INDOOR_HUMIDITY = "indoor-humidity"
    # mcp_server SYNC에서 추가 정의된 외부 센서 (Phase 1에서는 참조만)
    OUTDOOR_TEMPERATURE = "outdoor-temperature"
    OUTDOOR_HUMIDITY = "outdoor-humidity"


# ── MQTT 토픽 (Arduino 펌웨어와 1:1 매핑) ──
class MqttTopic(StrEnum):
    TEMPERATURE = "smarthome/arduino/temperature"
    HUMIDITY = "smarthome/arduino/humidity"
    CONTROL_REQUEST = "smarthome/arduino/control/request"
    CONTROL_RESPONSE = "smarthome/arduino/control/response"



# MQTT 토픽 → 장치 ID 매핑 테이블
TOPIC_TO_DEVICE: dict[str, DeviceId] = {
    MqttTopic.TEMPERATURE: DeviceId.INDOOR_TEMPERATURE,
    MqttTopic.HUMIDITY: DeviceId.INDOOR_HUMIDITY,
}


# ── 방울토마토 생육 환경 임계값 ──
@dataclass(frozen=True)
class TomatoThreshold:
    """방울토마토(체리토마토) 최적 생육 환경 기준값.
    농촌진흥청 시설원예 가이드 기반."""
    temp_min: float = 15.0       # °C — 생육 하한
    temp_max: float = 35.0       # °C — 생육 상한 (폭염 경보)
    temp_optimal_day: float = 25.0   # °C — 주간 적정
    temp_optimal_night: float = 18.0  # °C — 야간 적정
    humidity_min: float = 40.0   # % — 과건 경보
    humidity_max: float = 80.0   # % — 과습 경보 (곰팡이 위험)
    humidity_optimal: float = 60.0   # % — 적정 습도


TOMATO = TomatoThreshold()


# ── 센서 데이터 유효성 가드 ──
SENSOR_STALE_SECONDS = 300          # 5분 이상 미수신 시 stale 처리
SENSOR_TEMP_VALID_RANGE = (-10.0, 60.0)   # °C 물리적 유효 범위
SENSOR_HUMIDITY_VALID_RANGE = (0.0, 100.0) # % 물리적 유효 범위


# ── Anomaly Event 유형 ──
class AnomalyType(StrEnum):
    HEAT_WAVE = "heat_wave"           # temp > temp_max
    FROST_RISK = "frost_risk"         # temp < temp_min
    OVER_HUMID = "over_humid"         # humidity > humidity_max
    UNDER_HUMID = "under_humid"       # humidity < humidity_min
    SENSOR_STALE = "sensor_stale"     # 데이터 미수신
    SENSOR_INVALID = "sensor_invalid" # 범위 외 값
