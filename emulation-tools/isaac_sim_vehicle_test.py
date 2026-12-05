"""Isaac Sim 6.1: a Jetbot driven by the firmware's motor command, with the robot's real speed fed back to the firmware.

Run inside real Isaac Sim 6.1 (headless) against the real firmware in QEMU: works. Built from calls seen in the examples
installed with Isaac Sim:
  standalone_examples/api/isaacsim.robot.wheeled_robots.examples/jetbot_differential_move.py   (robot, controller, setup)
  standalone_examples/api/isaacsim.core.experimental.api/simulation_callbacks.py               (per-step callback)
  Articulation.get_velocities() -> (linear (N,3), angular (N,3)) wp.arrays, from the physics tensor API.

Each physics step:
  1. read the robot's REAL forward speed from the physics engine,
  2. send the scripted throttle and that speed to the relay (the firmware sees it as the motor's speed),
  3. take the firmware's motor command (RPM), convert to m/s, clamp it, and drive both wheels with it.
So the speed the firmware sees is whatever the physics engine produced, not our own arithmetic.

The Jetbot is a tiny placeholder for the car, and it is much slower: its wheel joints are limited to 12.56 rad/s, which
showed up as a top speed near 0.41 m/s.
So the loop is scaled: the car's speed is multiplied by --speed-scale (default 0.15) to get the robot's target, and the robot's
real speed is divided by it before it is reported to the firmware. A car model would replace this.

Run on the Isaac Sim machine (the relay on the PC starts the conversation, see demo.ps1 isaac):
    /opt/isaacsim/python.sh isaac_sim_vehicle_test.py --port 50061 --seconds 90
qemu_bridge_client.py must be in the same folder as this file.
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
parser.add_argument("--speed-scale", type=float, default=0.15,
                    help="robot speed per car speed. The first real run showed the Jetbot tops out near 0.41 m/s, so the "
                         "car's 2.75 m/s top speed is scaled down to fit (0.15 -> 0.41 m/s)")
parser.add_argument("--max-mps", type=float, default=1.0, help="safety clamp for the robot's commanded speed")
args, _ = parser.parse_known_args()

from isaacsim import SimulationApp  # must be created before any other Isaac Sim import

simulation_app = SimulationApp({"headless": True})

import isaacsim.core.experimental.utils.app as app_utils
import numpy as np
from isaacsim.core.experimental.utils import stage as stage_utils
from isaacsim.core.simulation_manager import IsaacEvents, SimulationManager
from isaacsim.robot.experimental.wheeled_robots.controllers import DifferentialController
from isaacsim.robot.experimental.wheeled_robots.robots import WheeledRobot
from isaacsim.storage.native import get_assets_root_path

from qemu_bridge_client import QemuBridgeListener, mps_to_rpm, rpm_to_mps

PHYSICS_DT = 1.0 / 60.0

assets_root_path = get_assets_root_path()
print(f"assets root path: {assets_root_path}", flush=True)
if assets_root_path is None:
    print("ERROR: Isaac Sim assets folder not found, so the Jetbot cannot be loaded. Ask who set up this install.", flush=True)
    simulation_app.close()
    sys.exit(1)

profile = sorted((float(t), int(p)) for p, t in (item.split("@") for item in args.profile.split(",")))
bridge = QemuBridgeListener(port=args.port)
run = {"start": None, "next_print": 0.0, "packets": 0, "distance_m": 0.0, "errors": 0}


def _numpy(x):
    return x.numpy() if hasattr(x, "numpy") else np.asarray(x)


def on_physics_step(dt: float, context: object) -> None:
    """After every physics step: report the real speed to the firmware, drive the robot with its command."""
    try:
        if not robot.is_physics_tensor_entity_valid():
            return  # physics has not created the robot's tensor view yet
        now = time.time()
        if run["start"] is None:
            run["start"] = now
        t = now - run["start"]
        throttle = profile[0][1]
        for at, percent in profile:
            if t >= at:
                throttle = percent

        linear, _angular = robot.get_velocities()
        v = _numpy(linear)[0]
        speed_mps = float(np.hypot(v[0], v[1]))  # ground speed, we only drive forward
        run["distance_m"] += speed_mps * dt

        # the Jetbot stands in for the car at --speed-scale size: report its speed scaled back up to car size
        state = bridge.exchange(pedal_pct=throttle, speed_rpm=mps_to_rpm(speed_mps / args.speed_scale))
        command_rpm = state.get("reference_rpm", 0.0) if state else 0.0
        target_mps = min(rpm_to_mps(command_rpm) * args.speed_scale, args.max_mps)
        robot.apply_wheel_actions(controller.forward([target_mps, 0.0]))  # (forward speed, turn rate)
        if state:
            run["packets"] += 1

        if t >= run["next_print"]:
            run["next_print"] = t + 2.0
            if state:
                print(f"t={t:5.1f}s throttle={throttle:3d}%  MCU command={command_rpm:6.1f} RPM -> target {target_mps:4.2f} m/s  "
                      f"robot speed={speed_mps:4.2f} m/s  distance={run['distance_m']:5.2f} m  "
                      f"MCU sees={state.get('motor_speed_rpm', 0.0):6.1f} RPM", flush=True)
            else:
                print(f"t={t:5.1f}s waiting for the relay on UDP {args.port} ...", flush=True)
    except Exception as error:  # noqa: BLE001 - a physics callback must not raise
        run["errors"] += 1
        if run["errors"] <= 5:
            print(f"vehicle callback error: {error!r}", flush=True)


# scene, as in the Jetbot example
stage_utils.set_stage_up_axis("Z")
stage_utils.set_stage_units(meters_per_unit=1.0)
stage_utils.add_reference_to_stage(
    usd_path=assets_root_path + "/Isaac/Environments/Grid/default_environment.usd",
    path="/World/ground",
)
robot = WheeledRobot(
    paths="/World/Jetbot",
    wheel_dof_names=["left_wheel_joint", "right_wheel_joint"],
    usd_path=assets_root_path + "/Isaac/Robots_Multiphysics/NVIDIA/Jetbot/jetbot.usda",
    positions=[0.0, 0.0, 0.05],
)
controller = DifferentialController(wheel_radius=0.03, wheel_base=0.1125)

SimulationManager.setup_simulation(dt=PHYSICS_DT, device="cpu")
SimulationManager.get_physics_scenes()[0].set_enabled_gpu_dynamics(False)
app_utils.play()
app_utils.update_app(steps=10)
try:  # to confirm why the first run plateaued near 0.41 m/s: are the wheel joints speed-limited?
    print(f"wheel joint max velocities (rad/s, all joints): {_numpy(robot.get_dof_max_velocities())}", flush=True)
except Exception as error:  # noqa: BLE001 - diagnostic only
    print(f"(could not read the joints' max velocities: {error!r})", flush=True)
SimulationManager.register_callback(on_physics_step, IsaacEvents.POST_PHYSICS_STEP)

print(f"listening on UDP {args.port} for {args.seconds:.0f} s ...", flush=True)
end = time.time() + args.seconds
while time.time() < end:
    SimulationManager.step()  # physics only, no rendering
    time.sleep(PHYSICS_DT)  # keep to real time, because the relay streams state in real time

print(f"done: {run['packets']} state packets, robot travelled {run['distance_m']:.2f} m, {run['errors']} callback errors",
      flush=True)
app_utils.stop()
simulation_app.close()
