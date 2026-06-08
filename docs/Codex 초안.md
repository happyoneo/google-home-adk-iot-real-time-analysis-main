좋습니다. 승인 전에는 코드 수정과 터미널 실행을 하지 않겠습니다. 아래는 현재 유산 코드의 도메인 자산을 보존하면서 Google ADK 2.0 스타일의 결정론적 workflow 중심 구조로 전환하기 위한 이행 계획입니다.

**핵심 판단**
현재 프로젝트는 “FastAPI가 직접 문자열을 해석해서 `SmartHomeAgent -> WeatherAgent -> Ollama` 순서로 try-except 라우팅하는 구조”입니다. 이 구조를 유지하면 ADK 2.0의 장점인 agent graph, tool node, session/memory, evaluation, HITL pause를 제대로 쓰기 어렵습니다.

전환 목표는 다음입니다.

- `app.py`는 라우터가 아니라 ADK Runner/API adapter 역할만 수행
- 센서/MQTT/날씨 로직은 agent 내부가 아니라 Tool/Skill/Node로 분리
- 전체 판단 흐름은 `SequentialAgent`, `LoopAgent`, workflow graph로 결정론화
- 상태는 `_state` 인메모리 dict가 아니라 durable store/session schema로 이동
- 하드웨어 제어 전에는 반드시 HITL gate에서 멈춤

**보존 대상**
아래는 수정하지 않고 어댑터로 감쌉니다.

- 장치 ID: `indoor-temperature`, `indoor-humidity`
- MQTT topic: `smarthome/arduino/temperature`, `smarthome/arduino/humidity`
- Google Home QUERY/SYNC에서 쓰는 센서 state key 구조
- `weather_agent.py`, `mcp_server/tools/weather_api_tool.py`의 OpenWeatherMap 호출 및 파싱 규칙
- 기존 `/get_indoor_status/`, `/get_outdoor_status/`, `/get_dashboard_data/` API는 호환성 endpoint로 유지

**권장 파일 구조**
```text
adk_ollama_tool/
  app.py                         # FastAPI adapter only
  agent.py                       # root_agent / workflow entrypoint
  workflows/
    smart_farm_workflow.py        # DAG orchestration
    nodes.py                      # deterministic workflow nodes
  tools/
    indoor_telemetry_tool.py      # MQTT sensor state query tool
    weather_tool.py               # legacy weather logic adapter
    google_home_tool.py           # device id/state schema helpers
    control_tool.py               # hardware command proposal/execution split
  skills/
    mqtt_sensor_hub.py            # MQTT subscriber + durable persistence
    comfort_analysis_skill.py     # smart farm recommendation logic
  memory/
    schema.py                     # durable memory models
    repository.py                 # DB/Firestore/Redis repository abstraction
    session_service.py            # ADK session/memory integration
  safety/
    policy.py                     # safe/unsafe action classification
    hitl_gate.py                  # RequestInput/Event dormancy gate
  legacy/
    smart_home_legacy_adapter.py
    weather_legacy_adapter.py
```

`mcp_server/`는 당장 제거하지 않고 유지합니다. 단, 역할을 명확히 나눕니다.

```text
mcp_server/
  server.py                       # Google Home fulfillment + weather REST bridge
  tools/weather_api_tool.py       # legacy business logic preserved
```

**Workflow 설계**
스마트팜 요청은 하나의 root workflow로 들어갑니다.

```text
InputNormalizerNode
  -> IntentClassifierNode
  -> TelemetryReadNode
  -> WeatherReadNode
  -> ContextAssemblyNode
  -> AnalysisNode
  -> SafetyPolicyNode
  -> HITLGateNode, if control/action requested
  -> ActionExecutionNode, only after approval
  -> ResponseSynthesisNode
  -> MemoryCommitNode
```

읽기 전용 질문이면 HITL 없이 끝납니다.

예:
```text
"현재 실내 습도 알려줘"
Input -> Intent -> TelemetryRead -> Response -> MemoryCommit
```

추천 질문이면 날씨까지 조회합니다.

```text
"오늘 환기해도 돼?"
Input -> Intent -> TelemetryRead -> WeatherRead -> Analysis -> Response -> MemoryCommit
```

제어성 질문이면 반드시 멈춥니다.

```text
"습도 80%까지 올려"
Input -> Intent -> TelemetryRead -> WeatherRead -> Analysis
  -> SafetyPolicy -> HITL Pause -> 승인 후 ActionExecution
```

**Agent / Node 클래스 설계**
```python
root_agent
  - SmartFarmSequentialWorkflow
    - input_normalizer
    - intent_classifier
    - telemetry_reader
    - weather_reader
    - context_assembler
    - comfort_analyzer
    - safety_policy
    - hitl_gate
    - action_executor
    - response_synthesizer
    - memory_committer
```

ADK 2.0에서 실제 구현 시에는 가능한 한 `SequentialAgent`를 기본 골격으로 두고, 반복 확인이 필요한 제어 요청이나 센서 stale retry에는 `LoopAgent`를 사용합니다.

예:
```text
LoopAgent: SensorFreshnessLoop
  - read telemetry
  - validate timestamp
  - retry until fresh or timeout
```

**Tool / Skill 컴포넌트화**
MQTT는 agent가 직접 구독하지 않습니다.

- `MqttSensorHub`
  - topic 구독
  - payload float parsing
  - timestamp 부여
  - durable store 저장
  - topic 이름은 legacy 규격 그대로 사용

- `GetIndoorTelemetryTool`
  - durable store에서 최신 sensor reading 조회
  - device id를 `indoor-temperature`, `indoor-humidity`로 고정 매핑
  - stale 여부 반환

- `GetOutdoorWeatherTool`
  - 기존 `WeatherAPITool.get_current_weather_2_5()` 파싱 규칙 재사용
  - 기존 `WeatherAgent.get_current_weather()`의 응답 shape 유지

- `GoogleHomeStateTool`
  - SYNC/QUERY schema 생성
  - legacy device id와 state key 보존

**Durable Memory Schema**
인메모리 `_state`는 폐기하고 아래 schema를 둡니다.

```text
sensor_readings
  id
  device_id
  topic
  value
  unit
  observed_at
  received_at
  source

device_state_snapshots
  device_id
  state_json
  online
  stale
  updated_at

agent_sessions
  session_id
  user_id
  app_name
  created_at
  updated_at

workflow_events
  event_id
  session_id
  node_name
  event_type
  payload_json
  created_at

hitl_requests
  request_id
  session_id
  proposed_action_json
  risk_level
  status
  requested_at
  resolved_at
  resolved_by
```

저장소 후보는 단계별로 나눕니다.

1. 개발: SQLite 또는 Redis
2. Docker compose: PostgreSQL 추가
3. 운영: Firestore Session Service 또는 Cloud SQL/PostgreSQL
4. ADK memory 연동: conversation memory와 sensor state store는 분리

**HITL 가드레일**
HITL은 “응답 문구”가 아니라 workflow node로 둡니다.

```text
SafetyPolicyNode
  - read-only: allow
  - recommendation-only: allow
  - control target change: pause_required
  - unsafe hardware action: reject or pause_required

HITLGateNode
  - create hitl_request
  - emit approval event / RequestInput
  - workflow dormant 상태 전환
  - 승인 이벤트가 들어오면 resume
```

하드웨어 명령은 둘로 분리합니다.

- `ControlProposalTool`: 실행하지 않고 제안만 생성
- `ControlExecutionTool`: HITL 승인 이후에만 실행

**`app.py` 전환 계획**
현재 `app.py`의 폐기 대상:

- `smart_home_agent.handle_message()` 먼저 호출
- 실패하면 `weather_agent.handle_message()` 호출
- 실패하면 `ollama_tool.query()` 호출
- 문자열 포함 여부로 intent 판단
- agent 객체가 직접 `_state` 보유

전환 후 `app.py` 역할:

- FastAPI endpoint 정의
- ADK Runner 호출
- session id/user id 생성 또는 전달
- legacy compatibility endpoint 제공
- durable repository dependency injection

**마이그레이션 순서**
1. 도메인 상수 고정  
   device id, MQTT topic, Google Home state key를 `domain/constants.py` 또는 tool 내부 상수로 분리합니다.

2. Durable store 추가  
   `_state` 대체 repository를 만들고 MQTT 수신값을 저장하도록 설계합니다.

3. Legacy weather adapter 작성  
   기존 weather parsing은 건드리지 않고 `GetOutdoorWeatherTool`이 호출하도록 감쌉니다.

4. ADK tool layer 작성  
   실내 telemetry, 외부 weather, Google Home state, control proposal을 tool/node로 분리합니다.

5. Workflow graph 작성  
   `SequentialAgent` 기반 root workflow와 sensor freshness용 `LoopAgent`를 설계합니다.

6. HITL gate 삽입  
   위험 제어 요청은 실행 전 `hitl_requests`에 저장하고 workflow를 pause합니다.

7. `app.py` 라우팅 제거  
   기존 try-except 라우팅을 ADK Runner 호출로 교체합니다.

8. 기존 endpoint 호환성 유지  
   `/get_indoor_status/`, `/get_outdoor_status/`, `/get_dashboard_data/`, Google Home fulfillment는 깨지지 않게 adapter에서 새 store/tool을 호출하게 합니다.

9. 테스트/평가 작성  
   legacy topic/device id 보존 테스트, weather parsing 보존 테스트, HITL pause 테스트, workflow DAG 경로 테스트를 작성합니다.

**승인 후 첫 구현 범위 제안**
한 번에 전체를 뒤집기보다 1차 PR/작업은 아래 범위가 좋습니다.

- 상수/도메인 schema 추가
- durable memory repository 초안 추가
- MQTT hub를 `_state` 대신 repository 저장 구조로 전환
- weather legacy adapter 추가
- `agent.py`에 root workflow skeleton 추가
- `app.py`는 아직 완전 교체하지 않고 compatibility 유지

그 다음 2차에서 `app.py`의 구형 라우팅을 완전히 제거하고 Runner 기반으로 전환하는 편이 안전합니다.

승인해주면, 다음 단계에서는 실제 코드 수정 전에 “1차 변경 파일 목록 + 각 파일별 변경 의도 + 테스트 항목”을 더 좁혀서 제출한 뒤 진행하겠습니다.