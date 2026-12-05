"""First test of the QEMU bridge inside Isaac Sim 6.1: headless, no vehicle model yet.

Run inside real Isaac Sim 6.1 (headless) against the real firmware in QEMU: works. It follows the standalone examples installed with Isaac Sim, mainly
/opt/isaacsim/standalone_examples/api/isaacsim.core.experimental.api/simulation_callbacks.py (SimulationApp first, Isaac
imports after it, a per-physics-step callback registered with SimulationManager).

What it does: each physics step it sends a scripted throttle and the "vehicle" speed to the relay, and reads back the motor
command the emulated firmware produced. The "vehicle" is just a number that eases toward that command (like mock_sim.py),
so this only proves the plumbing: code running inside Isaac Sim <-> relay <-> firmware in QEMU.

Run on the Isaac Sim machine (listens for the relay; the relay on the PC starts the conversation):
    /opt/isaacsim/python.sh isaac_sim_bridge_test.py --port 50061 --seconds 90
and on the PC, after QEMU is running:
    python can_relay.py 5001 150 --motor --quiet --sim-connect <the Isaac Sim machine's Tailscale IP>:50061
(emulation-tools\\demo.ps1 isaac does the PC side). qemu_bridge_client.py must be in the same folder as this file.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # find qemu_bridge_client.py next to this file

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, default=50061, help="UDP port to listen on (the relay sends to it)")
parser.add_argument("--seconds", type=float, default=60.0, help="how long to run")
parser.add_argument("--profile", default="50@0,100@10,20@22,0@34", help='scripted throttle "PERCENT@SECONDS,..."')
args, _ = parser.parse_known_args()

from isaacsim import SimulationApp  # must be created before any other Isaac Sim import

simulation_app = SimulationApp({"headless": True})

import isaacsim.core.experimental.utils.app as app_utils
import isaacsim.core.experimental.utils.stage as stage_utils
from isaacsim.core.simulation_manager import IsaacEvents, SimulationManager

from qemu_bridge_client import QemuBridgeListener, rpm_to_mps  # after SimulationApp is fine: plain Python

PHYSICS_DT = 1.0 / 60.0
VEHICLE_TIME_CONSTANT_S = 1.5  # how quickly the stand-in vehicle follows the motor command

profile = sorted((float(t), int(p)) for p, t in (item.split("@") for item in args.profile.split(",")))
bridge = QemuBridgeListener(port=args.port)
run = {"speed_rpm": 0.0, "start": None, "next_print": 0.0, "packets": 0}


def on_physics_step(dt: float, context: object) -> None:
    """After every physics step: send throttle and speed to the relay, read the firmware's motor command."""
    try:
        now = time.time()
        if run["start"] is None:
            run["start"] = now
        t = now - run["start"]
        throttle = profile[0][1]
        for at, percent in profile:
            if t >= at:
                throttle = percent
        state = bridge.exchange(pedal_pct=throttle, speed_rpm=run["speed_rpm"])
        command = state.get("reference_rpm", 0.0) if state else 0.0
        if state:
            run["packets"] += 1
            run["speed_rpm"] += (command - run["speed_rpm"]) * min(1.0, dt / VEHICLE_TIME_CONSTANT_S)
        if t >= run["next_print"]:
            run["next_print"] = t + 2.0
            if state:
                print(f"t={t:5.1f}s throttle={throttle:3d}%  MCU command={command:6.1f} RPM  "
                      f"vehicle={run['speed_rpm']:6.1f} RPM ({rpm_to_mps(run['speed_rpm']):4.2f} m/s)  "
                      f"MCU sees={state.get('motor_speed_rpm', 0.0):6.1f} RPM", flush=True)
            else:
                print(f"t={t:5.1f}s waiting for the relay on UDP {args.port} ...", flush=True)
    except Exception as error:  # noqa: BLE001 - a physics callback must not raise
        print(f"bridge callback error: {error!r}", flush=True)


# a minimal stage: just a physics scene, so the simulation has something to step
stage_utils.create_new_stage()
stage_utils.define_prim("/World/PhysicsScene", "PhysicsScene")
SimulationManager.set_physics_dt(PHYSICS_DT)

app_utils.play()
SimulationManager.register_callback(on_physics_step, IsaacEvents.POST_PHYSICS_STEP)

print(f"listening on UDP {args.port} for {args.seconds:.0f} s ...", flush=True)
end = time.time() + args.seconds
while time.time() < end:
    SimulationManager.step()  # physics only, no rendering
    time.sleep(PHYSICS_DT)  # keep to real time, because the relay streams state in real time

print(f"done: {run['packets']} state packets received from the relay", flush=True)
simulation_app.close()
