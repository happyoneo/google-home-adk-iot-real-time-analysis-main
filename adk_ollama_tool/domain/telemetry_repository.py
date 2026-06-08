"""
domain/telemetry_repository.py — 센서 텔레메트리 시계열 저장소

설계 원칙 (§3-2 준수):
- ADK Native Session Storage에는 에이전트 세션만 위임
- 이 저장소는 오직 센서 시계열 + 이상 이벤트만 관리
- Phase 1: SQLite (WAL 모드 + 영속 커넥션), Phase 2+: TimescaleDB/InfluxDB

병목 ① 교정 반영:
- 영속 쓰기 커넥션 (Writer Thread 전용)
- thread-local 읽기 커넥션 (어느 스레드에서든 안전)
- 배치 INSERT API (save_readings_batch, save_anomalies_batch)
- PRAGMA synchronous=NORMAL (WAL 모드 안전 최적화)
- busy_timeout=5000 강제 (아키텍트 가드레일)
"""
from __future__ import annotations

import sqlite3
import logging
import threading
from datetime import datetime, timedelta
from typing import Optional, Protocol

from .models import SensorReading, TelemetrySnapshot, AnomalyEvent, ControlProposal, ControlExecution
from .constants import DeviceId

logger = logging.getLogger(__name__)


class TelemetryStore(Protocol):
    """텔레메트리 저장소 인터페이스 (DIP 준수)."""
    def save_reading(self, reading: SensorReading) -> None: ...
    def save_readings_batch(self, readings: list[SensorReading]) -> None: ...
    def save_anomaly(self, event: AnomalyEvent) -> None: ...
    def save_anomalies_batch(self, events: list[AnomalyEvent]) -> None: ...
    def save_control_proposal(self, proposal: ControlProposal) -> None: ...
    def save_control_execution(self, execution: ControlExecution) -> None: ...
    def get_latest_snapshot(self) -> TelemetrySnapshot: ...
    def get_readings(self, device_id: DeviceId, since: datetime,
                     until: datetime) -> list[SensorReading]: ...
    def get_recent_anomalies(self, hours: int = 24) -> list[AnomalyEvent]: ...
    def close(self) -> None: ...


class SQLiteTelemetryStore:
    """SQLite 기반 텔레메트리 저장소.

    - 쓰기: 영속 커넥션 1개 (Writer Thread 전용)
    - 읽기: thread-local 커넥션 (ADK 노드, FastAPI 등 어느 스레드에서든 안전)
    - busy_timeout=5000 강제 (모든 커넥션)
    """

    def __init__(self, db_path: str = "telemetry.db"):
        self._db_path = db_path
        self._write_conn: Optional[sqlite3.Connection] = None
        self._local = threading.local()
        self._init_schema()

    # ── 커넥션 관리 ──

    def _ensure_write_conn(self) -> sqlite3.Connection:
        """쓰기 전용 커넥션. 각 스레드별로 독립적으로 관리하여 스레드 혼선 방지."""
        conn = getattr(self._local, 'write_conn', None)
        if conn is None:
            conn = sqlite3.connect(self._db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.write_conn = conn
            logger.info(f"SQLite write connection opened for thread {threading.get_ident()}")
        return conn

    def _get_read_conn(self) -> sqlite3.Connection:
        """읽기 전용 thread-local 커넥션."""
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(self._db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        """스키마 초기화. 오퍼레이셔널 락 에러 로깅 가드 포함."""
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS sensor_readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    is_valid INTEGER NOT NULL DEFAULT 1,
                    raw_payload TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_readings_device_time
                    ON sensor_readings(device_id, timestamp DESC);

                CREATE TABLE IF NOT EXISTS anomaly_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    anomaly_type TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    current_value REAL NOT NULL,
                    threshold_value REAL NOT NULL,
                    detected_at TEXT NOT NULL,
                    message TEXT NOT NULL,
                    severity TEXT DEFAULT 'warning',
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_anomaly_time
                    ON anomaly_events(detected_at DESC);

                CREATE TABLE IF NOT EXISTS control_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    target_device TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target_value REAL,
                    reason TEXT,
                    proposed_at TEXT NOT NULL,
                    approved INTEGER,
                    approved_by TEXT,
                    approved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS control_executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proposal_id TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    response_payload TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    FOREIGN KEY(proposal_id) REFERENCES control_proposals(proposal_id)
                );
                CREATE INDEX IF NOT EXISTS idx_control_exec_prop
                    ON control_executions(proposal_id);
            """)
            conn.close()
            logger.info(f"SQLite schema initialized: {self._db_path}")
        except sqlite3.OperationalError as e:
            logger.error(f"SQLite schema init OperationalError (possible lock): {e}")
            raise
        except Exception as e:
            logger.error(f"SQLite schema init failed: {e}")
            raise

    # ── 단건 쓰기 (하위 호환용) ──

    def save_reading(self, reading: SensorReading) -> None:
        conn = self._ensure_write_conn()
        conn.execute(
            """INSERT INTO sensor_readings
               (device_id, value, unit, timestamp, is_valid, raw_payload)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (reading.device_id, reading.value, reading.unit,
             reading.timestamp.isoformat(), int(reading.is_valid),
             reading.raw_payload))
        conn.commit()

    def save_anomaly(self, event: AnomalyEvent) -> None:
        conn = self._ensure_write_conn()
        conn.execute(
            """INSERT INTO anomaly_events
               (anomaly_type, device_id, current_value, threshold_value,
                detected_at, message, severity)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (event.anomaly_type, event.device_id, event.current_value,
             event.threshold_value, event.detected_at.isoformat(),
             event.message, event.severity))
        conn.commit()

    def save_control_proposal(self, proposal: ControlProposal) -> None:
        conn = self._ensure_write_conn()
        conn.execute(
            """INSERT OR REPLACE INTO control_proposals
               (proposal_id, target_device, action, target_value, reason,
                proposed_at, approved, approved_by, approved_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (proposal.proposal_id, proposal.target_device, proposal.action,
             proposal.target_value, proposal.reason,
             proposal.proposed_at.isoformat(),
             int(proposal.approved) if proposal.approved is not None else None,
             proposal.approved_by,
             proposal.approved_at.isoformat() if proposal.approved_at else None))
        conn.commit()

    def save_control_execution(self, execution: ControlExecution) -> None:
        conn = self._ensure_write_conn()
        conn.execute(
            """INSERT INTO control_executions
               (proposal_id, executed_at, success, response_payload, error_message)
               VALUES (?, ?, ?, ?, ?)""",
            (execution.proposal_id, execution.executed_at.isoformat(),
             int(execution.success), execution.response_payload,
             execution.error_message))
        conn.commit()

    # ── 배치 쓰기 (병목 ① 교정: Writer Thread용) ──

    def save_readings_batch(self, readings: list[SensorReading]) -> None:
        """복수 측정값 배치 INSERT."""
        if not readings:
            return
        conn = self._ensure_write_conn()
        conn.executemany(
            """INSERT INTO sensor_readings
               (device_id, value, unit, timestamp, is_valid, raw_payload)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(r.device_id, r.value, r.unit, r.timestamp.isoformat(),
              int(r.is_valid), r.raw_payload) for r in readings])
        conn.commit()

    def save_anomalies_batch(self, events: list[AnomalyEvent]) -> None:
        """복수 이상 이벤트 배치 INSERT."""
        if not events:
            return
        conn = self._ensure_write_conn()
        conn.executemany(
            """INSERT INTO anomaly_events
               (anomaly_type, device_id, current_value, threshold_value,
                detected_at, message, severity)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [(e.anomaly_type, e.device_id, e.current_value, e.threshold_value,
              e.detected_at.isoformat(), e.message, e.severity) for e in events])
        conn.commit()

    # ── 읽기 ──

    def get_latest_snapshot(self) -> TelemetrySnapshot:
        conn = self._get_read_conn()
        snapshot = TelemetrySnapshot()
        for did in [DeviceId.INDOOR_TEMPERATURE, DeviceId.INDOOR_HUMIDITY]:
            row = conn.execute(
                """SELECT * FROM sensor_readings
                   WHERE device_id = ? AND is_valid = 1
                   ORDER BY timestamp DESC LIMIT 1""",
                (did,)).fetchone()
            if row:
                r = SensorReading(
                    device_id=DeviceId(row["device_id"]),
                    value=row["value"], unit=row["unit"],
                    timestamp=datetime.fromisoformat(row["timestamp"]),
                    is_valid=bool(row["is_valid"]),
                    raw_payload=row["raw_payload"])
                if did == DeviceId.INDOOR_TEMPERATURE:
                    snapshot.temperature = r
                else:
                    snapshot.humidity = r
        return snapshot

    def get_readings(self, device_id: DeviceId, since: datetime,
                     until: datetime) -> list[SensorReading]:
        conn = self._get_read_conn()
        rows = conn.execute(
            """SELECT * FROM sensor_readings
               WHERE device_id = ? AND timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC""",
            (device_id, since.isoformat(), until.isoformat())).fetchall()
        return [SensorReading(
            device_id=DeviceId(r["device_id"]), value=r["value"],
            unit=r["unit"],
            timestamp=datetime.fromisoformat(r["timestamp"]),
            is_valid=bool(r["is_valid"]),
            raw_payload=r["raw_payload"]) for r in rows]

    def get_recent_anomalies(self, hours: int = 24) -> list[AnomalyEvent]:
        since = datetime.now() - timedelta(hours=hours)
        conn = self._get_read_conn()
        rows = conn.execute(
            """SELECT * FROM anomaly_events WHERE detected_at >= ?
               ORDER BY detected_at DESC""",
            (since.isoformat(),)).fetchall()
        return [AnomalyEvent(
            anomaly_type=r["anomaly_type"], device_id=r["device_id"],
            current_value=r["current_value"],
            threshold_value=r["threshold_value"],
            detected_at=datetime.fromisoformat(r["detected_at"]),
            message=r["message"], severity=r["severity"]) for r in rows]

    def close(self) -> None:
        """명시적 정리. 앱 종료 시 호출."""
        if self._write_conn:
            try:
                self._write_conn.close()
            except sqlite3.ProgrammingError:
                pass # Suppress thread alignment errors during atexit cleanup
            self._write_conn = None
            logger.info("SQLite write connection closed")

