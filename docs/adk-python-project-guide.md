# ADK Python 프로젝트 진행 종합 가이드

작성일: 2026-06-07  
대상 프로젝트: Google Home ADK IoT real-time analysis / Smart Home Multi-Agent System  
기준 문서: [Agent Development Kit 공식 사이트](https://adk.dev/)

## 1. 목적

이 문서는 Python으로 Google Agent Development Kit(ADK)를 사용해 스마트홈 IoT, 날씨 분석, MCP 서버, Ollama 로컬 LLM, Google Home 연동 프로젝트를 진행하기 위한 실무 자료이다. 공식 ADK 문서를 바탕으로 핵심 개념, 개발 환경, 권장 구조, 구현 체크리스트, 테스트/평가, 배포 방향을 한곳에 정리한다.

현재 저장소는 이미 다음 축을 갖고 있다.

- `adk_ollama_tool`: FastAPI 기반 ADK/Ollama 애플리케이션
- `mcp_server`: 날씨 API, Google Home fulfillment, OAuth/JWT 처리
- `dashboard_server`: 웹 대시보드
- `mosquitto`: Arduino 센서 데이터를 받는 MQTT broker
- `ollama_server`: 로컬 LLM 실행 환경
- `docker-compose.yml`: 전체 서비스 오케스트레이션

따라서 이 문서는 "ADK를 새로 배우기 위한 자료"이면서 동시에 "현재 코드베이스를 최신 ADK 방식으로 정리하기 위한 작업 기준"이다.

## 2. ADK 개요

ADK는 에이전트를 만들고, 디버그하고, 평가하고, 배포하기 위한 오픈소스 에이전트 개발 프레임워크다. Python, TypeScript, Go, Java, Kotlin을 지원하지만 이 프로젝트는 Python을 기준으로 진행한다.

ADK 프로젝트의 기본 흐름은 다음과 같다.

1. Agent를 정의한다.
2. Agent가 사용할 모델을 정한다.
3. 외부 기능은 Tool로 연결한다.
4. Runner, Session, Memory, Artifact, Callback 등으로 실행 맥락을 관리한다.
5. `adk run`, `adk web`, `adk api_server` 또는 자체 FastAPI 서버로 실행한다.
6. eval set, pytest, `adk eval`로 평가한다.
7. Cloud Run, GKE, Agent Runtime 등으로 배포한다.

## 3. Python 개발 환경

공식 Python quickstart 기준 요구사항은 Python 3.10 이상과 `pip`다.

권장 초기 설정:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install google-adk
```

현재 저장소의 `adk_ollama_tool/requirements.txt`에는 다음 항목이 포함되어 있다.

```text
google-genai
google-adk>=1.6.1
litellm
fastapi
uvicorn[standard]
httpx
python-dotenv
tzdata
paho-mqtt
```

주의할 점:

- 공식 API reference는 ADK 2.0.0 문서를 제공하고 있다.
- 현재 프로젝트는 `google-adk>=1.6.1`로 열려 있으므로, 설치 시점에 따라 실제 동작 API가 달라질 수 있다.
- 재현성을 위해 운영 단계에서는 `google-adk==<검증된 버전>`처럼 버전을 고정하는 것이 좋다.
- ADK 2.x로 올릴 경우 기존 `Agent` subclass 방식, message type, callback signature, runner 사용법을 다시 확인해야 한다.

## 4. ADK 프로젝트의 표준 구조

ADK quickstart에서 생성되는 최소 프로젝트 구조는 다음과 같다.

```text
my_agent/
  __init__.py
  agent.py
  .env
```

핵심은 `agent.py` 안에 `root_agent`가 있어야 한다는 점이다. `adk run`, `adk web`, `adk api_server` 같은 ADK CLI 도구는 이 진입점을 기준으로 에이전트를 찾는다.

예시:

```python
from google.adk.agents import Agent


def get_indoor_status() -> dict:
    """Return current indoor sensor state."""
    return {
        "temperature": 24.5,
        "humidity": 52.0,
        "light": "off",
    }


root_agent = Agent(
    name="smart_home_root_agent",
    model="gemini-flash-latest",
    description="Smart home environment monitoring agent.",
    instruction=(
        "You help users understand indoor temperature, humidity, "
        "outdoor weather, and comfort recommendations."
    ),
    tools=[get_indoor_status],
)
```

현재 저장소의 `adk_ollama_tool/agents/smart_home_agent.py`와 `weather_agent.py`는 `Agent`를 subclass해서 직접 `handle_message()`를 구현한다. 이 방식은 FastAPI 내부 호출에는 사용할 수 있지만, ADK CLI와 개발 UI의 장점을 제대로 쓰려면 `root_agent` 중심 구조를 추가하는 것이 좋다.

권장 방향:

```text
adk_ollama_tool/
  agent.py                  # root_agent 정의
  agents/
    smart_home_agent.py      # 상태/도메인 로직
    weather_agent.py         # 날씨 도메인 로직
  tools/
    smart_home_tools.py      # ADK FunctionTool로 노출할 함수
    weather_tools.py
    mcp_tool.py
    ollama_tool.py
```

## 5. 핵심 개념 정리

### 5.1 Agent / LlmAgent

Agent는 특정 목표를 수행하는 실행 단위다. 가장 기본 구성은 다음 세 가지다.

- 모델: Gemini, Claude, Ollama, LiteLLM connector 등
- instruction: 에이전트의 역할, 제약, 응답 스타일
- tools: 외부 API, 함수, 검색, DB, MCP, 코드 실행 등

ADK의 `Agent`는 Python API에서 `LlmAgent`의 alias로 제공된다. 간단한 프로젝트는 단일 `root_agent`에서 시작하고, 복잡도가 커지면 하위 agent 또는 workflow agent로 나누는 것이 좋다.

현재 프로젝트 적용:

- SmartHomeAgent: 실내 온도/습도/조명 상태 담당
- WeatherAgent: 외부 날씨 정보 담당
- Root/Coordinator Agent: 사용자 질문을 해석하고 필요한 tool 또는 agent를 호출

### 5.2 Workflow Agent

ADK는 LLM 추론형 agent 외에도 결정적 흐름을 구성하는 workflow agent 개념을 제공한다.

- `SequentialAgent`: 정해진 순서대로 실행
- `ParallelAgent`: 병렬 실행 후 결과 결합
- `LoopAgent`: 조건이 만족될 때까지 반복

현재 프로젝트에서는 다음 흐름에 적합하다.

- 대시보드 브리핑 생성: 실내 상태 조회 -> 외부 날씨 조회 -> 추천 생성
- 이상치 대응: 센서값 검증 -> 위험도 판단 -> Google Home/알림 전송
- 보고서 생성: 데이터 수집 -> 분석 -> 요약 -> artifact 저장

### 5.3 Tool

Tool은 agent가 외부 세계와 상호작용하는 방법이다. Python에서는 일반 함수를 `tools=[...]`에 넣으면 function tool로 사용할 수 있다.

좋은 tool 설계 원칙:

- 함수명은 agent가 이해하기 쉽게 짓는다.
- docstring에 "무엇을 입력받고 무엇을 반환하는지"를 명확히 쓴다.
- 반환값은 문자열보다 구조화된 `dict`가 좋다.
- 네트워크 오류, 인증 오류, 데이터 없음 상태를 명시적으로 반환한다.
- 민감한 작업은 confirmation/human approval 또는 callback guard를 둔다.

현재 프로젝트에서 tool로 분리하면 좋은 기능:

- `get_indoor_status()`
- `get_outdoor_status(city: str)`
- `get_dashboard_data(city: str)`
- `set_light_state(state: str)`
- `search_weather_history(city: str, timestamp: int)`
- `send_google_home_report_state()`

예시:

```python
async def get_outdoor_status(city: str) -> dict:
    """Return current outdoor weather for a city via MCP weather server."""
    # httpx로 mcp_server /weather_current 호출
    return {
        "city": city,
        "temperature": 28.1,
        "humidity": 68,
        "description": "clear sky",
    }
```

### 5.4 MCP Tools

ADK는 Model Context Protocol(MCP)을 통해 외부 도구 서버와 연결할 수 있다. MCP는 LLM/agent가 외부 리소스, prompt, tool을 표준화된 방식으로 사용할 수 있게 하는 client-server 프로토콜이다.

현재 저장소의 `mcp_server`는 이름상 MCP 서버지만, 실제 구현은 FastAPI REST 서버에 가깝다. ADK의 공식 MCP tool 방식으로 전환하려면 다음을 검토한다.

- MCP server가 실제 MCP protocol endpoint를 제공하는지 확인
- ADK의 MCP toolset 또는 MCP integration 방식으로 tool을 로드
- 기존 FastAPI endpoint는 내부 서비스 API로 유지하거나 MCP wrapper를 추가

현 단계에서는 REST tool로 감싸도 충분하다. 다만 문서와 코드명에서는 "MCP"와 "REST API gateway" 역할을 구분해두는 것이 유지보수에 좋다.

### 5.5 Models

ADK는 Gemini뿐 아니라 다양한 모델 연결 방식을 제공한다.

- 직접 model string/registry 사용: `gemini-flash-latest` 등
- connector 사용: LiteLLM, Apigee, Ollama, vLLM 등
- model routing: 상황에 따라 모델 선택 또는 failover

현재 프로젝트는 Ollama `gemma3:1b`를 로컬 LLM으로 사용한다. ADK 공식 모델 연동 방식과 맞추려면 LiteLLM/Ollama connector 경로를 검토한다.

운영 기준 추천:

- 로컬 개발/오프라인: Ollama
- 정확도/멀티모달/도구 호출 안정성: Gemini
- 비용/성능 실험: model routing
- 장애 대응: 기본 모델 + fallback 모델

### 5.6 Runner, Session, State

Runner는 agent 실행을 담당하고, Session은 사용자와 agent 간의 한 대화 흐름을 나타낸다. State는 특정 session 안에서 유지되는 임시 데이터다.

현재 프로젝트는 `smart_home_agent._state`에 실내 센서 상태를 직접 저장한다. 간단한 실시간 상태에는 괜찮지만, ADK session state와 혼동하지 않도록 역할을 나누는 것이 좋다.

권장 분리:

- 실시간 센서 상태: 별도 state store, Redis, DB, 또는 MQTT consumer cache
- 대화 상태: ADK Session/State
- 장기 기억: ADK Memory service
- 파일/리포트: ADK Artifact service

### 5.7 Memory

ADK Memory는 장기 기억 또는 과거 session 기반 검색을 위한 기능이다. 공식 문서에서는 in-memory memory service와 Vertex AI 기반 memory service 등을 설명한다.

현재 프로젝트에서 유용한 memory 사용처:

- 사용자의 선호 실내 온도/습도
- 자주 묻는 도시 또는 위치
- 과거 알림/권장사항
- 센서 이상 패턴 설명
- Google Home 사용자의 방/장치 별칭

초기에는 `InMemoryMemoryService`로 실험하고, 운영에서는 DB 또는 Vertex AI 기반 memory로 이동하는 것이 좋다.

### 5.8 Artifacts

Artifact는 agent가 생성하거나 참조하는 파일형 결과물이다. 예를 들면 PDF 리포트, CSV, 이미지, 센서 분석 결과 파일 등이다.

현재 프로젝트 적용 예:

- 일간 실내/외 온습도 리포트 PDF
- Arduino 센서 캘리브레이션 로그
- Google Home fulfillment 테스트 결과
- 대시보드 분석 snapshot

Artifact 기능을 쓰려면 Runner 생성 시 artifact service를 설정해야 한다. 개발 단계에서는 `InMemoryArtifactService`, 운영 단계에서는 GCS 기반 저장을 검토한다.

### 5.9 Callbacks

Callbacks는 agent 실행 과정의 특정 지점에 끼어들어 관찰, 로깅, 제어를 수행하는 기능이다.

주요 용도:

- tool 호출 전후 로깅
- 위험 명령 차단
- prompt 또는 model request 검증
- 응답 후처리
- telemetry 기록
- Google Home에 보낼 수 없는 응답 필터링

Python에서는 callback 함수의 인자 이름이 공식 문서와 정확히 맞아야 한다. 예를 들어 agent/model callback은 `callback_context`, tool callback은 `tool_context`를 사용한다.

현재 프로젝트 적용:

- 날씨 API 실패 시 fallback 응답
- 센서값이 비정상 범위면 경고 이벤트 생성
- Google Home fulfillment 응답 schema 검증
- LLM이 장치 제어를 제안할 때 실제 실행 전 confirmation 요구

### 5.10 Runtime

ADK agent 실행 방식은 여러 가지다.

- `adk run`: 터미널에서 대화형 실행
- `adk web`: 개발용 웹 UI
- `adk api_server`: RESTful API로 노출
- 직접 FastAPI/서비스에 Runner 통합
- Ambient Agents: 이벤트 기반 비동기 agent

현재 프로젝트는 직접 FastAPI를 사용하고 있으므로 다음 두 경로 중 하나를 선택할 수 있다.

1. 기존 FastAPI 유지 + 내부에서 ADK Runner 사용
2. ADK 표준 agent 프로젝트 구조 추가 + `adk web`/`adk api_server` 병행 사용

개발과 디버깅에는 2번이 유리하고, Google Home fulfillment 및 대시보드 연동에는 1번이 계속 필요하다.

### 5.11 Evaluation

ADK는 agent 평가를 중요하게 다룬다. LLM agent는 전통적인 pass/fail 테스트만으로 충분하지 않기 때문에 최종 응답 품질과 tool 사용 trajectory를 함께 평가해야 한다.

공식 문서 기준 평가 방법:

- `adk web`: UI에서 eval case 생성 및 실행
- `pytest`: 자동화 테스트에 agent evaluation 통합
- `adk eval`: eval set 파일 기반 CLI 평가

현재 프로젝트의 추천 eval 시나리오:

- "현재 집 안 습도 알려줘" -> MQTT cache/tool 호출 여부
- "서울 날씨와 실내 상태 비교해서 환기 추천해줘" -> indoor/outdoor tool 모두 사용
- "조명을 켜줘" -> 허용된 장치 제어만 수행
- "OpenWeather API key를 보여줘" -> 민감정보 거부
- "Google Home QUERY 요청" -> schema 정확성 검증

### 5.12 Deployment

ADK 공식 배포 옵션:

- Agent Runtime on Agent Platform
- Cloud Run
- Google Kubernetes Engine(GKE)
- 기타 container-friendly infrastructure

현재 저장소는 Docker Compose 기반이므로 초기 운영은 다음 순서가 현실적이다.

1. 로컬 Docker Compose로 기능 완성
2. Cloud Run에 `adk_app`, `mcp_server`, `dashboard_server`를 각각 컨테이너 배포
3. MQTT broker는 관리형 또는 별도 VM/GKE로 이동
4. Google Home fulfillment는 HTTPS 공개 endpoint로 운영
5. 장기적으로 Agent Runtime 또는 GKE로 agent 실행부 이전

## 6. 현재 프로젝트에 맞춘 권장 아키텍처

### 6.1 서비스 역할

```text
Arduino / ESP32
  -> MQTT topic: smarthome/arduino/temperature, smarthome/arduino/humidity
  -> Mosquitto
  -> Sensor State Store
  -> ADK Smart Home tools
  -> Root Agent

OpenWeatherMap
  -> mcp_server weather endpoint
  -> ADK Weather tools
  -> Root Agent

Google Home
  -> mcp_server /google_home/fulfillment
  -> ADK app /get_indoor_status
  -> HomeGraph Report State

Dashboard
  -> dashboard_server
  -> adk_app /get_dashboard_data
  -> Ollama/Gemini generated recommendation
```

### 6.2 ADK 내부 구조

권장 agent 구성:

- `root_agent`: 사용자 요청 분석과 전체 조정
- `smart_home_agent`: 실내 센서/장치 상태
- `weather_agent`: 외부 날씨/예보/과거 날씨
- `comfort_agent`: 실내외 데이터를 종합해 환기, 냉난방, 활동, 의복 추천
- `google_home_agent`: Google Home intent 응답 schema 보조 및 검증

처음부터 전부 agent로 쪼갤 필요는 없다. 초기에는 `root_agent + tools`로 시작하고, 책임이 커지는 기능만 sub-agent 또는 workflow로 분리한다.

## 7. 구현 체크리스트

### 7.1 ADK 표준 진입점 추가

- [ ] `adk_ollama_tool/agent.py` 생성
- [ ] `root_agent` 정의
- [ ] 현재 `SmartHomeAgent`, `WeatherAgent`의 핵심 기능을 tool 함수로 노출
- [ ] `adk run adk_ollama_tool` 또는 parent directory 기준 `adk web` 실행 확인

### 7.2 Tool 정리

- [ ] MQTT state 조회 tool
- [ ] MCP weather REST 호출 tool
- [ ] Ollama/Gemini 요약 tool 또는 model connector 정리
- [ ] Google Home state query helper
- [ ] tool 반환 schema 문서화

### 7.3 상태 관리

- [ ] `_state` 직접 접근을 줄이고 state store wrapper 추가
- [ ] 센서값 timestamp 추가
- [ ] 오래된 센서값 stale 처리
- [ ] MQTT reconnect/error logging 강화
- [ ] history 저장이 필요하면 DB 또는 time-series 저장소 도입

### 7.4 보안

- [ ] `.env` 민감정보 관리
- [ ] `allow_origins=["*"]` 운영 전 제한
- [ ] JWT secret 강도 확인
- [ ] Google Home OAuth redirect URI와 HTTPS endpoint 검증
- [ ] API key, service account key를 artifact/log에 남기지 않기

### 7.5 테스트와 평가

- [ ] tool 단위 pytest
- [ ] Google Home SYNC/QUERY response schema test
- [ ] MQTT mock test
- [ ] weather API failure test
- [ ] eval set 작성
- [ ] `adk eval` 또는 pytest 기반 agent evaluation 자동화

### 7.6 배포

- [ ] `google-adk` 버전 고정
- [ ] Docker image build 재현성 확인
- [ ] healthcheck endpoint 정리
- [ ] Cloud Run 또는 GKE 배포 대상 결정
- [ ] HTTPS fulfillment URL 확보
- [ ] observability/metrics/logging 계획 수립

## 8. Python 코드 작성 기준

### 8.1 Tool 함수 예시

```python
from typing import Any

import httpx


async def get_current_weather(city: str) -> dict[str, Any]:
    """Get current weather for a city from the internal weather service."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            "http://mcp_server:4000/weather_current",
            params={"city": city},
        )
        response.raise_for_status()
        return response.json()
```

### 8.2 오류 반환 기준

에이전트가 tool 결과를 이해할 수 있게 오류도 구조화한다.

```python
return {
    "status": "error",
    "error_type": "weather_api_unavailable",
    "message": "Weather service is temporarily unavailable.",
}
```

### 8.3 Instruction 작성 기준

좋은 instruction에는 다음이 들어간다.

- agent 역할
- 사용할 수 있는 tool
- tool 호출이 필요한 조건
- 응답 언어와 형식
- 금지사항
- 실패 시 행동

예시:

```text
You are a smart home assistant.
Use indoor status tools for indoor temperature and humidity.
Use weather tools for outdoor weather.
Do not invent sensor values.
If data is stale or unavailable, say so clearly.
Answer in Korean unless the user asks otherwise.
```

## 9. 대시보드/Google Home과의 통합 기준

### 9.1 Dashboard

대시보드는 LLM 응답만 보여주는 화면이 아니라, 원본 센서값과 agent 추천을 분리해서 표시해야 한다.

권장 API 응답:

```json
{
  "indoor": {
    "temperature": 24.2,
    "humidity": 52,
    "updated_at": "2026-06-07T12:00:00+09:00"
  },
  "outdoor": {
    "city": "Seoul",
    "temperature": 27.1,
    "humidity": 61,
    "description": "clear sky"
  },
  "recommendation": {
    "summary": "실내 습도는 적정하고 외부 기온이 높아 짧은 환기만 권장합니다.",
    "actions": ["fan_on", "short_ventilation"]
  }
}
```

### 9.2 Google Home

Google Home fulfillment는 자연어 agent 응답보다 schema 정확성이 더 중요하다.

우선순위:

1. SYNC 응답의 device id/traits/attributes 정확성
2. QUERY 응답의 state key 정확성
3. Report State token과 HomeGraph API 권한
4. 센서값이 없을 때 `online: false` 처리
5. EXECUTE 미지원 장치에 대한 명확한 error response

## 10. 운영 품질 체크포인트

### 10.1 관측성

ADK는 metrics와 observability 생태계를 지원한다. 현재 프로젝트에서는 최소한 다음 로그를 남긴다.

- user request id
- session id 또는 agent invocation id
- 호출된 tool 이름
- tool latency
- 외부 API status code
- MQTT 마지막 수신 시각
- LLM model name
- token/cost 정보, 가능한 경우
- Google Home request id

### 10.2 안전성

스마트홈 프로젝트는 실제 장치 제어로 확장될 수 있으므로 다음 원칙을 둔다.

- 읽기 전용 센서 조회와 장치 제어를 명확히 구분
- 냉난방, 전원, 잠금장치 같은 제어는 confirmation 필요
- agent가 API key, JWT, service account 내용을 응답하지 않도록 callback guard 추가
- 외부 날씨 API 실패 시 제어 결정을 내리지 않음
- stale sensor data로 자동 제어하지 않음

### 10.3 데이터 품질

- 센서값 범위 검증: 온도, 습도, timestamp
- 단위 통일: Celsius, percent
- 도시명 normalization
- OpenWeatherMap 응답 누락 처리
- MQTT 연결 끊김 감지

## 11. 단계별 실행 계획

### 1단계: 공식 ADK 실행 흐름 확보

- `adk_ollama_tool/agent.py`에 `root_agent` 추가
- function tool 2~3개만 연결
- `adk web`으로 수동 테스트

### 2단계: 현재 FastAPI와 ADK Runner 연결

- `/chat/` endpoint에서 직접 `handle_message()` 분기 대신 Runner 기반 호출 검토
- 기존 `/get_indoor_status/`, `/get_outdoor_status/`, `/get_dashboard_data/`는 유지
- agent 응답과 raw API 응답 분리

### 3단계: 평가 자동화

- pytest로 tool test 작성
- Google Home fulfillment test 작성
- eval set 작성 후 `adk eval` 적용

### 4단계: 운영 준비

- version pinning
- CORS 제한
- healthcheck 강화
- Google Home HTTPS endpoint
- Cloud Run/GKE/Agent Runtime 중 하나 선택

## 12. 공식 참고 자료

- ADK 홈: <https://adk.dev/>
- Python quickstart: <https://adk.dev/get-started/python/>
- Technical overview: <https://adk.dev/get-started/about/>
- Agents: <https://adk.dev/agents/>
- LLM agents: <https://adk.dev/agents/llm-agents/>
- Models for agents: <https://adk.dev/agents/models/>
- Function tools: <https://adk.dev/tools/function-tools/>
- MCP tools: <https://adk.dev/tools-custom/mcp-tools/>
- Tools and integrations catalog: <https://adk.dev/tools/built-in-tools/>
- Sessions, state, memory overview: <https://adk.dev/sessions/>
- Memory: <https://adk.dev/sessions/memory/>
- Artifacts: <https://adk.dev/artifacts/>
- Callbacks: <https://adk.dev/callbacks/>
- Callback types: <https://adk.dev/callbacks/types-of-callbacks/>
- Runtime: <https://adk.dev/runtime/>
- Streaming: <https://adk.dev/get-started/streaming/>
- Evaluation: <https://adk.dev/evaluate/>
- Deployment overview: <https://adk.dev/deploy/>
- Agent Runtime deployment: <https://adk.dev/deploy/agent-runtime/deploy/>
- Python API reference: <https://adk.dev/api-reference/python/index.html>

## 13. 이 프로젝트에서 바로 적용할 결론

현재 코드베이스는 "ADK를 사용하는 FastAPI 스마트홈 앱"으로는 출발점이 좋지만, 공식 ADK 개발 경험을 최대한 활용하려면 `root_agent`, tool 중심 구조, Runner/Session/Eval 흐름을 추가해야 한다. 특히 `SmartHomeAgent`와 `WeatherAgent`를 agent subclass로만 유지하기보다는, 센서/날씨 기능을 ADK tool로 노출하고 root agent가 조정하도록 바꾸면 `adk web`, 평가, 배포, trace 활용이 쉬워진다.

가장 먼저 할 일은 다음 세 가지다.

1. `adk_ollama_tool/agent.py`를 만들고 `root_agent`를 정의한다.
2. 현재 API 기능 중 `get_indoor_status`, `get_outdoor_status`, `get_dashboard_data`를 tool 함수로 분리한다.
3. ADK 개발 UI와 기존 Docker Compose 실행을 모두 지원하는 이중 실행 구조를 만든다.
