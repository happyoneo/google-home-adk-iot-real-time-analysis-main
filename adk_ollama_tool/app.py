# adk_ollama_tool/app.py 
import os
import json
import asyncio
import logging
import paho.mqtt.client as mqtt
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv
from fastapi.middleware.cors import CORSMiddleware

# Import your agents and tools
from agents.smart_home_agent import SmartHomeAgent
from agents.weather_agent import WeatherAgent # Make sure this WeatherAgent is updated from previous step!
from tools.ollama_tool import OllamaTool
from infra.sensor_hub_lifecycle import get_sensor_hub, shutdown_sensor_hub


# Load environment variables
load_dotenv()

app = FastAPI(title="ADK Ollama Application")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # or specify: ["http://localhost:3000"] etc.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Configuration for MQTT, MCP, Ollama, OpenWeatherMap ---
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL")
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL")
OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY")

# --- Initialize Agents and Tools ---
smart_home_agent = SmartHomeAgent(agent_id="HomeSensorAgent", initial_state={"temperature": "N/A", "humidity": "N/A", "light": "off"})

ollama_tool = None
weather_agent = None

try:
    ollama_tool = OllamaTool(base_url=OLLAMA_BASE_URL, model="gemma3:1b")
except Exception as e:
    print(f"OllamaTool init failed: {e}")

try:
    weather_agent = WeatherAgent(agent_id="WeatherGuru", mcp_server_url=MCP_SERVER_URL, api_key=OPENWEATHER_API_KEY)
except Exception as e:
    print(f"WeatherAgent init failed: {e}")


# --- FastAPI Application Lifecycle Events ---
@app.on_event("startup")
async def startup_event():
    print("Starting up ADK App...")
    get_sensor_hub()
    
    # Register the main running event loop to sensor_hub_lifecycle
    from infra.sensor_hub_lifecycle import set_main_event_loop
    set_main_event_loop(asyncio.get_running_loop())
    
    print("ADK App startup complete.")

@app.on_event("shutdown")
async def shutdown_event():
    print("Shutting down ADK App...")
    shutdown_sensor_hub()
    print("ADK App shutdown complete.")

# --- API Endpoints ---

class ChatRequest(BaseModel):
    message: str
    city: str = "Bengaluru"

@app.post("/chat/")
async def chat_with_adk(request: ChatRequest):
    try:
        response_content = await smart_home_agent.handle_message(request.message)
        if response_content and response_content.parts and response_content.parts[0].text:
            return {"response": response_content.parts[0].text}

        response_content = await weather_agent.handle_message(request.message, request.city)
        if response_content and response_content.parts and response_content.parts[0].text:
            return {"response": response_content.parts[0].text}

        llm_response = await ollama_tool.query(request.message)
        return {"response": llm_response}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/get_indoor_status/")
async def get_indoor_status():
    return get_sensor_hub().get_indoor_status_compat()

@app.get("/get_outdoor_status/")
async def get_outdoor_status(city: str = "Bengaluru"):
    try:
        current_weather = await weather_agent.get_current_weather(city)
        return current_weather
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get outdoor weather: {e}")

@app.get("/get_dashboard_data/")
async def get_dashboard_data(city: str = "Bengaluru"):
    try:
        indoor_data = get_sensor_hub().get_indoor_status_compat()
        outdoor_data = await weather_agent.get_current_weather(city)

        indoor_temp = indoor_data.get("temperature", "N/A")
        indoor_humidity = indoor_data.get("humidity", "N/A")
        outdoor_temp = outdoor_data.get("temperature", "N/A")
        outdoor_humidity = outdoor_data.get("humidity", "N/A")
        outdoor_conditions = outdoor_data.get("description", "N/A")

        briefing_prompt = (
            f"The current indoor temperature is {indoor_temp}°C and humidity is {indoor_humidity}%. "
            f"Outside, it's {outdoor_temp}°C with {outdoor_conditions} and {outdoor_humidity}% humidity. "
            "Provide a concise, friendly weather briefing and a recommendation for indoor comfort, "
            "considering opening windows or using a fan/AC. Keep it under 50 words."
        )
        llm_briefing = await ollama_tool.query(briefing_prompt)

        activity_prompt = (
            f"Given the current outdoor weather is {outdoor_temp}°C and {outdoor_conditions}, "
            "suggest 2-3 suitable activities, including both indoor and outdoor options. Keep it concise."
        )
        llm_activity_suggestion = await ollama_tool.query(activity_prompt)

        clothing_prompt = (
            f"The current outdoor temperature is {outdoor_temp}°C with {outdoor_conditions}. "
            "What kind of clothing would you recommend for going outside today? Keep it brief."
        )
        llm_clothing_suggestion = await ollama_tool.query(clothing_prompt)

        return {
            "indoor_temp": indoor_temp,
            "indoor_humidity": indoor_humidity,
            "outdoor_temp": outdoor_temp,
            "outdoor_humidity": outdoor_humidity,
            "outdoor_conditions": outdoor_conditions,
            "llm_briefing": llm_briefing,
            "llm_activity_suggestion": llm_activity_suggestion,
            "llm_clothing_suggestion": llm_clothing_suggestion,
        }
    except Exception as e:
        print(f"Error in get_dashboard_data: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate dashboard data: {e}")

@app.get("/health/")
async def health_check():
    return {"status": "ok"}


# ── Phase 3: Resume Endpoint ──

class ResumeRequest(BaseModel):
    approved: bool

@app.post("/workflow/resume/{session_id}")
async def resume_workflow(session_id: str, request: ResumeRequest):
    """일시정지된 워크플로우를 승인 여부 플래그에 따라 재개합니다."""
    from infra.sensor_hub_lifecycle import get_workflow_runner, mark_session_completed
    from google.adk.workflow.utils._workflow_hitl_utils import create_request_input_response, get_request_input_interrupt_ids
    from google.genai import types

    logger = logging.getLogger(__name__)
    runner = get_workflow_runner()
    if runner is None:
        raise HTTPException(status_code=500, detail="Workflow runner not initialized.")
    
    session_service = runner.session_service
    session = await session_service.get_session(app_name="smart_farm_ambient", user_id="ambient_system", session_id=session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found.")
        
    interrupt_id = None
    for ev in reversed(session.events):
        ids = get_request_input_interrupt_ids(ev)
        if ids:
            interrupt_id = ids[0]
            break
            
    if not interrupt_id:
        raise HTTPException(status_code=400, detail="No pending RequestInput interrupt found for this session.")
        
    # bool 응답 생성 (response_schema=bool이므로 bool 형태 값 제공)
    response_part = create_request_input_response(interrupt_id=interrupt_id, response={"result": request.approved})
    new_message = types.Content(role="user", parts=[response_part])
    
    logger.warning(f"Resuming workflow for session {session_id} with approved={request.approved} (interrupt_id: {interrupt_id})")
    
    events = []
    try:
        async for ev in runner.run_async(
            user_id="ambient_system",
            session_id=session_id,
            new_message=new_message
        ):
            events.append(ev)
            
        # 재개 성공 완료 마크 및 플래핑 락 해제
        mark_session_completed(session_id)
    except Exception as e:
        logger.error(f"Error resuming workflow {session_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Error resuming workflow: {str(e)}")
        
    # 최종 결과 리포트 추출
    analysis_result = "No result generated."
    for ev in events:
        if ev.content and ev.content.parts:
            for part in ev.content.parts:
                if part.text:
                    analysis_result = part.text
                    
    return {
        "status": "success",
        "session_id": session_id,
        "analysis_result": analysis_result
    }

@app.get("/workflow/session/{session_id}")
async def get_workflow_session(session_id: str):
    """지정된 세션의 전체 상태와 이벤트 상세 내역을 반환합니다."""
    from infra.sensor_hub_lifecycle import get_workflow_runner
    runner = get_workflow_runner()
    if runner is None:
        raise HTTPException(status_code=500, detail="Workflow runner not initialized.")
    session = await runner.session_service.get_session(app_name="smart_farm_ambient", user_id="ambient_system", session_id=session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found.")
    
    events_list = []
    for ev in session.events:
        event_dict = {
            "type": type(ev).__name__,
            "content": None,
            "long_running_tool_ids": getattr(ev, "long_running_tool_ids", None)
        }
        if ev.content:
            parts = []
            for part in ev.content.parts:
                part_dict = {}
                if part.text:
                    part_dict["text"] = part.text
                if part.function_call:
                    part_dict["function_call"] = {
                        "name": part.function_call.name,
                        "args": part.function_call.args,
                        "id": part.function_call.id
                    }
                if part.function_response:
                    part_dict["function_response"] = {
                        "name": part.function_response.name,
                        "response": part.function_response.response,
                        "id": part.function_response.id
                    }
                parts.append(part_dict)
            event_dict["content"] = {"parts": parts, "role": ev.content.role}
        events_list.append(event_dict)
        
    return {
        "session_id": session_id,
        "state": session.state,
        "events": events_list
    }