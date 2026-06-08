import asyncio
import logging
import sys
import os

# Reconfigure stdout/stderr to UTF-8 to support Korean and emojis on Windows
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')

# Add parent directory to sys.path so we can import domain/infra
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from google.adk.runners import InMemoryRunner
from agent import root_agent
from google.genai import types

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

async def main():
    runner = InMemoryRunner(node=root_agent, app_name="smart_farm_ambient")
    runner.auto_create_session = True
    
    session_id = "test_debug_ambient"
    query = "경보 발생: 폭염 경보: 39.3°C > 35.0°C. 현재 스마트팜 환경을 분석하고 권장사항을 작성해줘."
    new_message = types.Content(role="user", parts=[types.Part(text=query)])
    
    print("Running workflow...")
    async for ev in runner.run_async(
        user_id="ambient_system",
        session_id=session_id,
        new_message=new_message
    ):
        print(f"Event: {type(ev).__name__}")
        if ev.content:
            print(f"  Content: {ev.content}")
        if getattr(ev, "long_running_tool_ids", None):
            print(f"  Long Running Tool IDs: {ev.long_running_tool_ids}")
            
    session = await runner.session_service.get_session(
        app_name="smart_farm_ambient",
        user_id="ambient_system",
        session_id=session_id
    )
    print("\nFinal State:", session.state)

if __name__ == "__main__":
    asyncio.run(main())
