"""
domain/models.py — 센서 텔레메트리 및 이상 이벤트 데이터 모델
ADK Session/State와 완전 분리된 도메인 전용 모델입니다 (§3-2 준수).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from .constants import DeviceId, AnomalyType


@dataclass
class SensorReading:
    """단일 센서 측정값."""
    device_id: DeviceId
    value: float
    unit: str                        # "°C" | "%"
    timestamp: datetime
    is_valid: bool = True
    raw_payload: str = ""


@dataclass
class TelemetrySnapshot:
    """특정 시점의 전체 환경 스냅샷."""
    temperature: Optional[SensorReading] = None
    humidity: Optional[SensorReading] = None
    captured_at: datetime = field(default_factory=datetime.now)

    @property
    def is_complete(self) -> bool:
        return (self.temperature is not None and self.humidity is not None
                and self.temperature.is_valid and self.humidity.is_valid)


@dataclass
class AnomalyEvent:
    """환경 이상 이벤트. Ambient Execution 트리거로 사용될 예정."""
    anomaly_type: AnomalyType
    device_id: DeviceId
    current_value: float
    threshold_value: float
    detected_at: datetime
    message: str
    severity: str = "warning"        # "warning" | "critical"


@dataclass
class ControlProposal:
    """AI가 제안한 하드웨어 제어 명령 (HITL 승인 대기용).
    ControlExecution과 철저히 분리 (§3-5 준수)."""
    proposal_id: str
    target_device: str
    action: str                      # e.g. "set_temperature", "toggle_fan"
    target_value: Optional[float] = None
    reason: str = ""
    proposed_at: datetime = field(default_factory=datetime.now)
    approved: Optional[bool] = None
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None


@dataclass
class ControlExecution:
    """승인된 제어 명령의 실행 기록."""
    proposal_id: str
    executed_at: datetime
    success: bool
    response_payload: str = ""
    error_message: str = ""
