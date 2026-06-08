import asyncio
import logging
import sys
from agent import root_agent
from google.adk.runners import InMemoryRunner

# Set up logging to see workflow execution detail
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

async def main():
    print("Waiting 3 seconds for MQTT telemetry to arrive and populate the cache...")
    await asyncio.sleep(3.0)
    print("Starting smart_farm_workflow test execution...")
    try:
        runner = InMemoryRunner(node=root_agent, app_name="smart_farm_app")
        events = await runner.run_debug("현재 실내 온도와 외부 날씨를 분석하고 생육 가이드를 참고하여 권장사항을 작성해줘.")
        
        print("\n=== Workflow Run Completed successfully ===")
        print(f"Total events generated: {len(events)}")
        for i, ev in enumerate(events):
            print(f"[{i}] Event Type: {type(ev).__name__}")
            # Try to print some attributes of the event
            for attr in ['content', 'message', 'text', 'state', 'state_delta', 'result']:
                if hasattr(ev, attr):
                    val = getattr(ev, attr)
                    if val:
                        print(f"   {attr}: {val}")
        print("==========================================\n")
    except Exception as e:
        print(f"Error during workflow execution: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()

if __name__ == '__main__':
    asyncio.run(main())
