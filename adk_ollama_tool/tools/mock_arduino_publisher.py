"""
tools/mock_arduino_publisher.py — 가상 아두이노 MQTT 센서 시뮬레이터 및 하드웨어 인터락

사용법:
  python -m tools.mock_arduino_publisher                    # 기본 (5초 간격, 정상 범위)
  python -m tools.mock_arduino_publisher --anomaly=heat     # 폭염 시뮬레이션
  python -m tools.mock_arduino_publisher --motor_temp=85.0  # 모터 과열 시뮬레이션 (인터락 차단 테스트)
  python -m tools.mock_arduino_publisher --wind_speed=12.0  # 외기 강풍 시뮬레이션 (인터락 차단 테스트)
"""
import time
import math
import random
import argparse
import sys
import os
import json

try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except AttributeError:
    pass

# ── sys.path 추가로 모듈 임포트 가능하도록 설정 ──
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import paho.mqtt.client as mqtt

# ── 도메인 상수 임포트 ──
from domain.constants import MqttTopic

# ── 가상 하드웨어 모의 상태 ──
hardware_state = {
    "fan_on": False,
    "irrigation_on": False,
    "wind_speed": 4.5,        # m/s (기본값: 잔잔함)
    "motor_temp": 45.0,       # °C (기본값: 정상)
    "base_temp": 25.0,        # 온실 기준 온도
    "base_hum": 55.0,         # 온실 기준 습도
}

class SensorSimulator:
    """현실적 센서 값 생성기 — Perlin-like smooth noise + 물리 피드백 반영."""

    def __init__(self, base: float, amplitude: float, max_delta: float, device_type: str):
        self._value = base
        self._base = base
        self._amplitude = amplitude
        self._max_delta = max_delta
        self._device_type = device_type

    def next(self) -> float:
        # 물리 피드백 반영 (팬이 켜져있으면 온도가 내려감)
        if self._device_type == "temp" and hardware_state["fan_on"]:
            # 팬이 켜져 있으면 기준 온도를 점진적으로 낮춤 (22도 하한선)
            if self._base > 22.0:
                self._base -= 0.8
                print(f"🔧 [물리 피드백] 환기 팬 가동 중 -> 기준 온도 하강: {self._base:.1f}°C")
        
        # 부드러운 랜덤 워크
        delta = random.uniform(-self._max_delta, self._max_delta)
        self._value += delta
        # 중심 회귀
        self._value += (self._base - self._value) * 0.05
        # 범위 클램핑
        self._value = max(self._base - self._amplitude,
                          min(self._base + self._amplitude, self._value))
        return round(self._value, 1)


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        print(" Connected to MQTT Broker for Control Subscriptions.")
        client.subscribe(str(MqttTopic.CONTROL_REQUEST))
        print(f" Subscribed to control request topic: {MqttTopic.CONTROL_REQUEST}")
    else:
        print(f"❌ Connection failed: rc={rc}")

def on_message(client, userdata, msg):
    """대뇌의 제어 요청을 수집하여 가드레일을 태우고 영수증을 발행합니다."""
    if msg.topic != MqttTopic.CONTROL_REQUEST:
        return

    try:
        payload = json.loads(msg.payload.decode("utf-8").strip())
        proposal_id = payload.get("proposal_id")
        target_device = payload.get("target_device")
        action = payload.get("action")
        
        success = True
        err_msg = ""
        res_payload = ""

        print(f"\n📥 [제어 요청 수신] Device: {target_device}, Action: {action}")

        # 1. 외기 강풍 가드레일 검사
        if target_device in ["fan", "ventilator"] and hardware_state["wind_speed"] > 10.0:
            success = False
            err_msg = f"SAFETY_LOCK: 외기 강풍({hardware_state['wind_speed']} m/s) 감지로 강제 잠금."
            print(f"⚠️ [하드웨어 가드레일] {err_msg}")
        
        # 2. 모터 과열 가드레일 검사
        elif target_device == "fan" and hardware_state["motor_temp"] > 80.0:
            success = False
            err_msg = f"SAFETY_LOCK: 모터 과열({hardware_state['motor_temp']} °C) 감지로 화재 예방 차단."
            print(f"⚠️ [하드웨어 가드레일] {err_msg}")

        # 3. 제어 실제 적용 시뮬레이션
        if success:
            if target_device == "fan":
                hardware_state["fan_on"] = True
                hardware_state["motor_temp"] += 15.0  # 작동 시 모터 온도 상승 모사
                res_payload = f"Fan activated. Current motor temperature: {hardware_state['motor_temp']}°C"
                print(f"🔧 [하드웨어 구동] {res_payload}")
            elif target_device == "irrigation":
                hardware_state["irrigation_on"] = True
                res_payload = "Irrigation system activated."
                print(f"🔧 [하드웨어 구동] {res_payload}")
            else:
                res_payload = f"Device {target_device} control applied."
                print(f"🔧 [하드웨어 구동] {res_payload}")
        
        # 4. 결과 영수증 역발행
        response = {
            "proposal_id": proposal_id,
            "target_device": target_device,
            "action": action,
            "success": success,
            "error_message": err_msg,
            "response_payload": res_payload
        }
        
        # 액추에이터 물리 구동 시간 (500ms 지연) 모사
        time.sleep(0.5)
        client.publish(str(MqttTopic.CONTROL_RESPONSE), json.dumps(response))
        print(f"📤 [영수증 발행] Success: {success}, Topic: {MqttTopic.CONTROL_RESPONSE}")

    except Exception as e:
        print(f"❌ Error processing control message: {e}")


def main():
    parser = argparse.ArgumentParser(description="Mock Arduino MQTT Publisher & Interlock")
    parser.add_argument("--broker", default="localhost")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--interval", type=float, default=5.0,
                        help="Publication interval in seconds (min 2.0 unless --stress)")
    parser.add_argument("--anomaly", choices=["heat","frost","humid","dry","invalid"])
    parser.add_argument("--stress", action="store_true",
                        help="Allow sub-2s intervals (auto 60s timeout)")
    parser.add_argument("--duration", type=int, default=0,
                        help="Run duration in seconds (0=infinite)")
    # 하드웨어 인터락 테스트용 강제 설정 파라미터
    parser.add_argument("--motor_temp", type=float, default=45.0,
                        help="Initial motor temperature for lock testing")
    parser.add_argument("--wind_speed", type=float, default=4.5,
                        help="Initial wind speed for wind lock testing")
    args = parser.parse_args()

    # 가상 하드웨어 상태 초기화
    hardware_state["motor_temp"] = args.motor_temp
    hardware_state["wind_speed"] = args.wind_speed

    # 간격 가드레일
    if not args.stress and args.interval < 2.0:
        print(f"⚠️ 최소 간격 2초 강제 적용 (요청: {args.interval}s)")
        args.interval = 2.0
    if args.stress:
        print("⚠️ 스트레스 모드: 60초 타임아웃 자동 적용")
        args.duration = args.duration or 60

    # 센서 시뮬레이터 설정
    PROFILES = {
        None:      {"temp": (25.0, 7.0, 0.3), "hum": (55.0, 20.0, 1.0)},
        "heat":    {"temp": (38.6, 3.0, 0.5), "hum": (55.0, 15.0, 1.0)},
        "frost":   {"temp": (10.0, 5.0, 0.3), "hum": (60.0, 15.0, 1.0)},
        "humid":   {"temp": (25.0, 5.0, 0.3), "hum": (88.0, 7.0, 0.5)},
        "dry":     {"temp": (28.0, 5.0, 0.3), "hum": (25.0, 10.0, 0.5)},
        "invalid": {"temp": (-50.0, 0.0, 0.0), "hum": (150.0, 0.0, 0.0)},
    }
    profile = PROFILES[args.anomaly]
    
    # SensorSimulator에 device_type 전달
    temp_sim = SensorSimulator(profile["temp"][0], profile["temp"][1], profile["temp"][2], "temp")
    hum_sim = SensorSimulator(profile["hum"][0], profile["hum"][1], profile["hum"][2], "hum")

    # MQTT 연결
    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    try:
        client.connect(args.broker, args.port)
    except Exception as e:
        print(f"❌ Failed to connect to MQTT broker {args.broker}:{args.port} - {e}")
        sys.exit(1)
        
    client.loop_start()

    print(f"🚀 Mock Arduino Publisher active. (Anomaly: {args.anomaly}, Motor Temp: {args.motor_temp}°C, Wind Speed: {args.wind_speed}m/s)")
    start = time.time()
    count = 0
    try:
        while True:
            if args.duration and (time.time() - start) > args.duration:
                break

            # 온도 발행
            temp = temp_sim.next()
            client.publish(str(MqttTopic.TEMPERATURE), str(temp))

            # 500ms 오프셋 후 습도 발행 (동시 도착 방지)
            time.sleep(0.5)
            hum = hum_sim.next()
            client.publish(str(MqttTopic.HUMIDITY), str(hum))

            count += 1
            elapsed = time.time() - start
            print(f"[{elapsed:.0f}s] #{count} temp={temp}°C hum={hum}% (Fan={'ON' if hardware_state['fan_on'] else 'OFF'}, Motor={hardware_state['motor_temp']}°C)")

            # 남은 간격 대기
            remaining = args.interval - 0.5
            if remaining > 0:
                time.sleep(remaining)

    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
        print(f"\nTotal: {count} cycles in {time.time()-start:.0f}s")


if __name__ == "__main__":
    main()
