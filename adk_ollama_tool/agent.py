"""
adk_ollama_tool/agent.py — ADK 2.0 표준 진입점: Smart Farm Root Workflow

아키텍처 (Workflow DAG):

  START
    ↓
  sensor_collector_node (@node) — 센서 수집 + 스냅샷
    ↓
  model_routing_node (@node) — 인터넷 연결 여부에 따른 모델 라우팅 분기
    ├── cloud_analysis_agent (Agent) — 클라우드/인터넷 활성 시 정밀 분석
    └── local_analysis_agent (Agent) — 오프라인/인터넷 장애 시 로컬 대안 분석 (Ollama)
    └── (동적 분기)
  hitl_gate_node (@node) — HITL: 제어 제안 시 승인 대기 구조 (Dormancy Gate)
    ↓
  (end)
"""
from __future__ import annotations

import os
import logging
import asyncio
import socket
import json
from datetime import datetime

from dotenv import load_dotenv

# ── ADK 2.0 GA Imports ──
from google.adk import Agent, Workflow, Context
from google.adk.workflow import node
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool import McpToolset, SseConnectionParams
from google.adk.events import RequestInput

from domain.constants import TOMATO, DeviceId, AnomalyType, MqttTopic
from domain.models import ControlProposal, ControlExecution
from infra.sensor_hub_lifecycle import get_sensor_hub, get_telemetry_store, mark_session_completed

load_dotenv()
if "GOOGLE_API_KEY" in os.environ and "GEMINI_API_KEY" not in os.environ:
    os.environ["GEMINI_API_KEY"] = os.environ["GOOGLE_API_KEY"]
logger = logging.getLogger(__name__)


# ── 환경 변수 ──
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:4000")
# [호스트네임 가드]: 로컬 베어메탈 구동 시 mcp_server 호스트명을 127.0.0.1로 안전하게 Fallback
if MCP_SERVER_URL == "http://mcp_server:4000":
    MCP_SERVER_URL = "http://127.0.0.1:4000"
elif "mcp_server" in MCP_SERVER_URL and not os.path.exists("/.dockerenv"):
    MCP_SERVER_URL = MCP_SERVER_URL.replace("mcp_server", "127.0.0.1")

CITY = os.getenv("CITY", "Seoul")
MODEL_NAME = os.getenv("ADK_MODEL", "gpt-4o-mini")
LOCAL_MODEL_NAME = os.getenv("LOCAL_ADK_MODEL", "ollama/gemma3:1b")

# ── MCP Toolset 설정 (네이티브 SSE 연결) ──
weather_mcp_toolset = McpToolset(
    connection_params=SseConnectionParams(
        url=f"{MCP_SERVER_URL.rstrip('/')}/mcp/sse"
    )
)

# ── 병목 ② 교정: Lazy Singleton으로 센서 허브 획득 ──
sensor_hub = get_sensor_hub()
telemetry_store = get_telemetry_store()


# ══════════════════════════════════════════════════════════════
# @node: 결정론적 커스텀 노드
# ══════════════════════════════════════════════════════════════

@node
async def sensor_collector_node(ctx: Context) -> dict:
    """센서 데이터 수집 노드 (결정론적, LLM 미사용).

    MqttSensorHub 인메모리 캐시에서 최신 스냅샷을 가져오고,
    이상 이벤트 이력도 함께 수집하여 state에 주입합니다.
    """
    snapshot = sensor_hub.get_latest_snapshot()
    indoor_status = sensor_hub.get_indoor_status_compat()

    recent_anomalies = telemetry_store.get_recent_anomalies(hours=6)
    anomaly_summary = [
        {"type": e.anomaly_type, "value": e.current_value,
         "threshold": e.threshold_value, "time": e.detected_at.isoformat(),
         "message": e.message, "severity": e.severity}
        for e in recent_anomalies
    ]

    thresholds = {
        "temp_min": TOMATO.temp_min, "temp_max": TOMATO.temp_max,
        "temp_optimal_day": TOMATO.temp_optimal_day,
        "temp_optimal_night": TOMATO.temp_optimal_night,
        "humidity_min": TOMATO.humidity_min,
        "humidity_max": TOMATO.humidity_max,
        "humidity_optimal": TOMATO.humidity_optimal,
    }

    return {
        **ctx.state.to_dict(),
        "indoor_status": indoor_status,
        "snapshot_complete": snapshot.is_complete,
        "recent_anomalies": anomaly_summary,
        "anomaly_count": len(anomaly_summary),
        "tomato_thresholds": thresholds,
        "collected_at": datetime.now().isoformat(),
    }


def check_network_sync() -> bool:
    """동기식 네트워크 포트 체크 소켓 연동."""
    try:
        socket.setdefaulttimeout(2.0)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("8.8.8.8", 53))
        s.close()
        return True
    except OSError:
        return False


@node
async def model_routing_node(ctx: Context):
    """네트워크 상태 및 API 키 유효성을 확인하여 클라우드 또는 로컬 LLM을 분기 처리합니다.

    [가드레일 반영]: 소켓 네트워크 검증부를 run_in_executor로 격리하여
    비동기 메인 이벤트 루프의 블로킹을 원천 차단합니다.
    """
    loop = asyncio.get_running_loop()
    has_network = await loop.run_in_executor(None, check_network_sync)
    has_api_key = bool(os.getenv("OPENAI_API_KEY") or os.getenv("GEMINI_API_KEY"))

    if has_network and has_api_key:
        logger.info("model_routing_node: 네트워크 및 API 키 정상 작동 -> cloud_analysis_agent 분기")
        ctx.route = "cloud_analysis_agent"
    else:
        logger.warning("model_routing_node: 인터넷 단절 또는 API 키 결손 -> local_analysis_agent 분기 (Ollama)")
        ctx.route = "local_analysis_agent"


@node(rerun_on_resume=True)
async def hitl_gate_node(ctx: Context):
    """HITL(인간 개입) 가드레일 노드 (Dormancy Gate).

    analysis_agent 응답에 하드웨어 제어 제안이 포함되면 감지하여
    워크플로우를 일시정지(Dormant)하고 인간의 외부 입력(RequestInput)을 대기합니다.
    
    [가드레일]: Python의 비동기 제너레이터 함수 내에서는 값(dict)을 직접 return할 수 없으므로,
    ctx.state에 직접 상태값을 병합하고 빈 return으로 종결하도록 문법 오류를 교정합니다.
    """
    control_keywords = ["팬 가동", "관수", "냉방", "난방", "환기 시작",
                        "fan_on", "irrigation", "cooling", "heating",
                        "환기", "차광", "물주기", "물 주기"]

    analysis_result = ctx.state.get("analysis_result", "")
    has_control_proposal = any(kw in str(analysis_result) for kw in control_keywords)

    if has_control_proposal:
        # Check if we already have a resolved response in resume_inputs
        approved = None
        if ctx.resume_inputs:
            for val in ctx.resume_inputs.values():
                if isinstance(val, bool):
                    approved = val
                    break
        
        if approved is None:
            logger.warning("HITL Gate: 물리적 제어 명령 감지 -> Dormancy 대기 진입")
            # RequestInput을 yield하여 실행 정지 및 인간 입력 대기
            approved = yield RequestInput(
                message=f"⚠️ [제어 승인 대기] AI가 다음 제어를 제안했습니다: '{analysis_result}'. 승인하시겠습니까?",
                response_schema=bool
            )
            logger.info(f"HITL Gate: 승인 결과 수신 (yield) -> {approved}")
        else:
            logger.info(f"HITL Gate: 승인 결과 수신 (resume_inputs) -> {approved}")

        ctx.state["hitl_checked"] = True
        ctx.state["control_proposed"] = True
        ctx.state["approved"] = approved
        return

    ctx.state["hitl_checked"] = True
    ctx.state["control_proposed"] = False
    ctx.state["approved"] = None


# ══════════════════════════════════════════════════════════════
# ADK Tool Functions (analysis_agent 전용)
# ══════════════════════════════════════════════════════════════

def get_tomato_growing_guide() -> dict:
    """방울토마토 최적 생육 환경 가이드를 반환합니다.

    농촌진흥청 시설원예 가이드 기반의 온도/습도 기준값과
    각 조건에 대한 대응 가이드입니다.
    """
    return {
        "crop": "방울토마토 (체리토마토)",
        "temperature": {
            "optimal_day": f"{TOMATO.temp_optimal_day}°C",
            "optimal_night": f"{TOMATO.temp_optimal_night}°C",
            "min_alert": f"{TOMATO.temp_min}°C 미만 → 저온 장해, 착과 불량",
            "max_alert": f"{TOMATO.temp_max}°C 초과 → 고온 장해, 낙화 발생",
        },
        "humidity": {
            "optimal": f"{TOMATO.humidity_optimal}%",
            "min_alert": f"{TOMATO.humidity_min}% 미만 → 건조 스트레스, 잎 말림",
            "max_alert": f"{TOMATO.humidity_max}% 초과 → 곰팡이 병해 위험",
        },
    }


# ══════════════════════════════════════════════════════════════
# Analysis Agents
# ══════════════════════════════════════════════════════════════

cloud_analysis_agent = Agent(
    name="cloud_analysis_agent",
    model=MODEL_NAME,
    description="방울토마토 스마트팜 환경 분석 및 권장사항 생성 에이전트 (클라우드 정밀)",
    instruction="""당신은 방울토마토 스마트팜의 환경 분석 전문가입니다.

## 컨텍스트
sensor_collector_node가 수집한 실내 센서 데이터와 이상 이벤트 이력이
세션 state에 주입되어 있습니다. 이 데이터를 기반으로 분석합니다.

## 사용 가능한 도구
당신은 외부 날씨 데이터를 조회하는 도구(get_outdoor_weather)와
방울토마토 생육 가이드(get_tomato_growing_guide)를 가지고 있습니다.

## 분석 절차
1. state의 indoor_status에서 현재 실내 온/습도 확인
2. 반드시 get_outdoor_weather를 사용하여 현재 외부 날씨를 조회하여 실내 환경과 비교하십시오.
3. get_tomato_growing_guide로 생육 기준값 참조
4. 이상 이벤트(recent_anomalies)가 있으면 원인 분석
5. 환기, 관수, 차광 등 구체적 권장사항 제시

## 규칙
- 센서 값을 임의로 추측하지 마세요. state 데이터만 사용하세요.
- 데이터가 stale하거나 없으면 명확히 알리세요.
- 하드웨어 제어는 **제안만** 하세요 (직접 실행 금지).
- 한국어로 응답하세요.
- 온도는 °C, 습도는 %를 사용하세요.
- 외부 날씨 API 실패 시, 실내 데이터만으로 판단하되
  외부 정보 없이 제어 결정을 내리지 마세요.
""",
    tools=[
        weather_mcp_toolset,
        FunctionTool(get_tomato_growing_guide),
    ],
    output_key="analysis_result",
)

local_analysis_agent = Agent(
    name="local_analysis_agent",
    model=LOCAL_MODEL_NAME,
    description="방울토마토 스마트팜 환경 분석 및 권장사항 생성 에이전트 (로컬 백업)",
    instruction="""당신은 방울토마토 스마트팜의 환경 분석 전문가입니다. 현재 인터넷 연결 장애로 인해 외부 날씨 API 조회가 불가능합니다.

## 컨텍스트
sensor_collector_node가 수집한 실내 센서 데이터와 이상 이벤트 이력이
세션 state에 주입되어 있습니다. 이 데이터를 기반으로 분석합니다.

## 사용 가능한 도구
당신은 방울토마토 생육 가이드(get_tomato_growing_guide) 도구만을 사용할 수 있습니다.

## 분석 절차
1. state의 indoor_status에서 현재 실내 온/습도 확인
2. get_tomato_growing_guide로 생육 기준값 참조
3. 인터넷 장애 상황임을 서두에 명확히 밝히고, 외부 날씨 비교 없이 실내 데이터만으로 가능한 범위 내에서 안전 최우선의 권장사항을 작성하십시오.

## 규칙
- 센서 값을 임의로 추측하지 마세요. state 데이터만 사용하세요.
- 하드웨어 제어는 **제안만** 하세요 (직접 실행 금지).
- 한국어로 응답하세요.
""",
    tools=[
        FunctionTool(get_tomato_growing_guide),
    ],
    output_key="analysis_result",
)


# ══════════════════════════════════════════════════════════════
# Root Workflow (ADK 2.0 Workflow DAG)
# ══════════════════════════════════════════════════════════════

@node
async def control_execution_node(ctx: Context):
    """인간 승인 완료 시 하드웨어 제어 명령을 발행하고 최종 결과를 대기합니다.
    
    approved: True 인 경우에만 동작하며, MQTT를 통해 아두이노와 동기식 질의응답을 수행합니다.
    """
    approved = ctx.state.get("approved")
    if approved is not True:
        logger.info("Control Execution: 제어가 승인되지 않았거나 대기 중이므로 실행을 건너뜁니다.")
        ctx.state["execution_result"] = "Skipped (Not approved)"
        return

    # 분석결과 파싱하여 제어 대상 디바이스 추출
    analysis_result = ctx.state.get("analysis_result", "")
    target_device = "fan" # 기본값
    action = "toggle_fan"
    target_value = 1.0
    
    if "환기" in str(analysis_result) or "팬" in str(analysis_result) or "fan" in str(analysis_result).lower():
        target_device = "fan"
        action = "toggle_fan"
    elif "관수" in str(analysis_result) or "물주기" in str(analysis_result) or "irrigation" in str(analysis_result).lower():
        target_device = "irrigation"
        action = "toggle_irrigation"
    elif "차광" in str(analysis_result):
        target_device = "ventilator"
        action = "close_shading"

    # 1. DB에 ControlProposal 저장
    proposal_id = ctx.session.id
    proposal = ControlProposal(
        proposal_id=proposal_id,
        target_device=target_device,
        action=action,
        target_value=target_value,
        reason=str(analysis_result)[:200],
        approved=True,
        approved_by="human_operator",
        approved_at=datetime.now()
    )
    try:
        telemetry_store.save_control_proposal(proposal)
    except Exception as e:
        logger.error(f"Control Execution: ControlProposal save failed: {e}")

    # 2. MQTT Response Future 등록
    loop = asyncio.get_running_loop()
    future = sensor_hub.register_control_future(proposal_id, loop)

    # 3. MQTT Request 발행
    req_payload = {
        "proposal_id": proposal_id,
        "target_device": target_device,
        "action": action,
        "target_value": target_value,
        "reason": proposal.reason
    }
    
    logger.info(f"Control Execution: MQTT 요청 발행 -> {req_payload}")
    sensor_hub._client.publish(str(MqttTopic.CONTROL_REQUEST), json.dumps(req_payload))

    # 4. 아두이노 응답 대기 (타임아웃 5초)
    try:
        response_data = await asyncio.wait_for(future, timeout=5.0)
        success = response_data.get("success", False)
        err_msg = response_data.get("error_message", "")
        res_payload = response_data.get("response_payload", "")
        logger.info(f"Control Execution: 아두이노 피드백 수신 -> {response_data}")
    except asyncio.TimeoutError:
        # [최종 가드레일 반영]: 타임아웃 즉시 Future를 제거하여 메모리 누수를 방지
        sensor_hub._control_futures.pop(proposal_id, None)
        success = False
        err_msg = "TIMEOUT_ERROR: 아두이노로부터 5초 이내에 응답이 도착하지 않았습니다."
        res_payload = ""
        logger.error(f"Control Execution: {err_msg}")

    # 5. DB에 ControlExecution 저장
    execution_record = ControlExecution(
        proposal_id=proposal_id,
        executed_at=datetime.now(),
        success=success,
        response_payload=res_payload,
        error_message=err_msg
    )
    try:
        telemetry_store.save_control_execution(execution_record)
    except Exception as e:
        logger.error(f"Control Execution: ControlExecution save failed: {e}")

    # 6. [최종 가드레일 반영]: 제어 성공 시 2초간 비동기 유예 시간(Grace Period)을 부여하여 플래핑 레이스 방지
    if success:
        logger.info("Control Execution: 제어 반영 완료. 첫 텔레메트리 연동 대기를 위한 2초 Grace Period 개시...")
        await asyncio.sleep(2.0)

    # 7. 세션 락 해제
    try:
        mark_session_completed(proposal_id)
    except Exception as e:
        logger.error(f"Control Execution: Session release failed: {e}")

    ctx.state["execution_result"] = {
        "success": success,
        "error_message": err_msg,
        "response_payload": res_payload
    }


root_agent = Workflow(
    name="smart_farm_workflow",
    edges=[
        ("START", sensor_collector_node),
        (sensor_collector_node, model_routing_node),
        # model_routing_node의 문자열 분기값에 따른 라우팅 경로 (Pydantic dict mapping)
        (model_routing_node, {
            "cloud_analysis_agent": cloud_analysis_agent,
            "local_analysis_agent": local_analysis_agent
        }),
        # 두 분기 흐름을 hitl_gate_node로 완전 취합
        (cloud_analysis_agent, hitl_gate_node),
        (local_analysis_agent, hitl_gate_node),
        # hitl_gate_node 뒤에 control_execution_node 결속
        (hitl_gate_node, control_execution_node),
    ],
)
