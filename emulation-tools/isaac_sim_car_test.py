"""Isaac Sim 6.1: the team's Mila car model (parking_lot.usda + mila_vehicle.usd) driven by the firmware's motor command, with the
car's real speed fed back to the firmware.

Written from the contents of the two USD files, not from an installed example. Version 1 (a speed loop) ran in real Isaac Sim 6.1;
this version (current -> accelerator) has not been run there yet.
  /Mila/Mila_Root carries the PhysX Vehicle inputs  physxVehicleController:accelerator (0..1), :brake0, :brake1 (0..1), :steer.
  The firmware's reference message is a CURRENT (torque) request (EDrive manual: byte 0 selection 2), so it maps straight onto the
  car's accelerator: accelerator = current / --full-current-a. No speed target and no speed loop; the speed is whatever the car's
  physics makes of the torque. The brake is scripted (--brake-profile), standing in for the autonomy stack / driver.
  Wheel radius in the model is 0.35025 m, the same wheel as qemu_bridge_client.WHEEL_CIRCUMFERENCE_M (86.64 in).

Each physics step:
  1. read the car's REAL speed from the physics engine,
  2. send the scripted throttle and that speed to the relay (the firmware sees it as the motor's speed),
  3. take the firmware's current request (Arms), turn it into the accelerator, apply the scripted brake.
Only forward driving is handled (no reverse, no steering, no regeneration): speed is the ground speed magnitude.

Run on the Isaac Sim machine with parking_lot.usda and mila_vehicle.usd in the SAME folder (the scene loads the car by relative
path), and qemu_bridge_client.py next to this file:
    /opt/isaacsim/python.sh isaac_sim_car_test.py --scene ~/parking_lot.usda --port 50061 --seconds 90
and run  demo.ps1 isaac  on the PC (the relay starts the conversation).
The scene also holds a ROS 2 lidar graph; without the ROS 2 bridge extension it only produces warnings, our bridge does not use ROS 2.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # find qemu_bridge_client.py next to this file

parser = argparse.ArgumentParser()
parser.add_argument("--scene", default=os.path.expanduser("~/parking_lot.usda"), help="path to parking_lot.usda")
parser.add_argument("--car", default="/Mila/Mila_Root", help="prim that carries the physxVehicleController inputs")
parser.add_argument("--port", type=int, default=50061, help="UDP port to listen on (the relay sends to it)")
parser.add_argument("--seconds", type=float, default=60.0, help="how long to run")
parser.add_argument("--settle", type=float, default=3.0, help="seconds to let the car drop onto the ground before the profile starts")
parser.add_argument("--profile", default="40@0,80@6,0@12", help='scripted throttle (the pedal) "PERCENT@SECONDS,..."')
parser.add_argument("--brake-profile", default="0@0,0.1@12", help='scripted brake, 0..1 on brake0 and brake1 "LEVEL@SECONDS,..."')
parser.add_argument("--full-current-a", type=float, default=400.0,
                    help="motor current (Arms) that means full accelerator. 400 A is the emulated H300's current limit "
                         "(h300_emulator.CURRENT_LIMIT_ARMS); the car's peak torque is 1000 N*m. The pedal's 100% is only 75 A")
parser.add_argument("--start-x", type=float, default=-27.0,
                    help="where the car starts along the lot (m). The lot is about 60 m long, so keep the run under about 55 m")
parser.add_argument("--start-y", type=float, default=-7.0,
                    help="which lane (m). The scene's own start position runs into Cone_33 after 7.5 m; y between -8 and -6 is "
                         "clear of cones for the whole length")
parser.add_argument("--max-accel", type=float, default=1.0, help="safety clamp for the accelerator input (0..1)")
args, _ = parser.parse_known_args()

from isaacsim import SimulationApp  # must be created before any other Isaac Sim import

simulation_app = SimulationApp({"headless": True})

import isaacsim.core.experimental.utils.app as app_utils
import numpy as np
import omni.usd
from isaacsim.core.simulation_manager import IsaacEvents, SimulationManager
from pxr import Gf, Usd, UsdGeom

from qemu_bridge_client import QemuBridgeListener, mps_to_rpm

PHYSICS_DT = 1.0 / 60.0

if not os.path.isfile(args.scene):
    print(f"ERROR: scene file not found: {args.scene}", flush=True)
    simulation_app.close()
    sys.exit(1)

ctx = omni.usd.get_context()
opened = ctx.open_stage(args.scene)
if isinstance(opened, tuple) and not opened[0]:
    print(f"ERROR: could not open {args.scene}: {opened[1]}", flush=True)
    simulation_app.close()
    sys.exit(1)
app_utils.update_app(steps=20)  # let the scene (and the lidar asset it downloads) load
stage = ctx.get_stage()
car = stage.GetPrimAtPath(args.car)
if not car or not car.IsValid():
    print(f"ERROR: no prim {args.car} in the scene", flush=True)
    simulation_app.close()
    sys.exit(1)
attr = {name: car.GetAttribute(f"physxVehicleController:{name}") for name in ("accelerator", "brake0", "brake1", "steer")}
missing = [name for name, a in attr.items() if not a or not a.IsValid()]
if missing:
    print(f"ERROR: {args.car} has no physxVehicleController:{missing}", flush=True)
    simulation_app.close()
    sys.exit(1)
print(f"scene loaded: {args.scene}", flush=True)
car_root = car.GetParent()  # /Mila, the prim the scene positions
start = car_root.GetAttribute("xformOp:translate")
if start and start.IsValid():
    z = start.Get()[2]  # keep the scene's drop height
    start.Set(Gf.Vec3d(args.start_x, args.start_y, z))
    print(f"car start: x={args.start_x:.1f} m, y={args.start_y:.1f} m", flush=True)
else:
    print(f"(no xformOp:translate on {car_root.GetPath()}, the car starts where the scene puts it)", flush=True)

profile = sorted((float(t), int(p)) for p, t in (item.split("@") for item in args.profile.split(",")))
brake_profile = sorted((float(t), float(level)) for level, t in (item.split("@") for item in args.brake_profile.split(",")))
bridge = QemuBridgeListener(port=args.port)
run = {"start": None, "next_print": 0.0, "packets": 0, "distance_m": 0.0, "errors": 0, "prev_pos": None}
speed_source = {"rigid": None}


def _numpy(x):
    return x.numpy() if hasattr(x, "numpy") else np.asarray(x)


def world_position():
    """Fallback speed source: the car's world position from the USD transform."""
    return np.array(UsdGeom.Xformable(car).ComputeLocalToWorldTransform(Usd.TimeCode.Default()).ExtractTranslation())


def car_speed_mps(dt):
    """Ground speed from the physics engine's body velocity, or (fallback) from how far the car moved since the last step."""
    if speed_source["rigid"] is not None:
        linear, _angular = speed_source["rigid"].get_velocities()
        v = _numpy(linear)[0]
        return float(np.hypot(v[0], v[1]))
    pos = world_position()
    prev, run["prev_pos"] = run["prev_pos"], pos
    return 0.0 if prev is None else float(np.hypot(*(pos - prev)[:2]) / dt)


def drive(current_a, brake):
    """The firmware's motor current request becomes the accelerator (torque); the scripted brake goes to both brake circuits.
    A negative current (regeneration) is not modelled and gives no accelerator."""
    accelerator = float(np.clip(current_a / args.full_current_a, 0.0, args.max_accel))
    attr["accelerator"].Set(accelerator)
    attr["brake0"].Set(brake)
    attr["brake1"].Set(brake)
    return accelerator


def on_physics_step(dt: float, context: object) -> None:
    """After every physics step: report the real speed to the firmware, drive the car with its command."""
    try:
        now = time.time()
        if run["start"] is None:
            run["start"] = now
        t = now - run["start"] - args.settle
        speed_mps = car_speed_mps(dt)
        if t < 0.0:
            return  # the car is still dropping onto the ground
        throttle = profile[0][1]
        for at, percent in profile:
            if t >= at:
                throttle = percent
        run["distance_m"] += speed_mps * dt

        brake = brake_profile[0][1]
        for at, level in brake_profile:
            if t >= at:
                brake = level

        state = bridge.exchange(pedal_pct=throttle, speed_rpm=mps_to_rpm(speed_mps))
        current_a = state.get("reference_current_a", 0.0) if state else 0.0
        accelerator = drive(current_a, brake)
        if state:
            run["packets"] += 1
        blocked = accelerator > 0.05 and brake == 0.0 and speed_mps < 0.05  # torque requested, hardly moving
        run["blocked_since"] = (run.get("blocked_since") or t) if blocked else None
        if run["blocked_since"] is not None and t - run["blocked_since"] > 3.0 and not run.get("warned"):
            run["warned"] = True
            print(f"t={t:5.1f}s WARNING: torque requested for 3 s but the car is not moving: probably blocked by something in the "
                  f"scene (distance so far {run['distance_m']:.1f} m)", flush=True)

        if t >= run["next_print"]:
            run["next_print"] = t + 2.0
            if state:
                print(f"t={t:5.1f}s pedal={throttle:3d}%  MCU request={current_a:6.1f} A ({state.get('reference_mode')}) "
                      f"-> accel={accelerator:4.2f} brake={brake:4.2f}  car speed={speed_mps:4.2f} m/s  distance={run['distance_m']:6.2f} m  "
                      f"MCU sees={state.get('motor_speed_rpm', 0.0):6.1f} RPM", flush=True)
            else:
                print(f"t={t:5.1f}s waiting for the relay on UDP {args.port} ...", flush=True)
    except Exception as error:  # noqa: BLE001 - a physics callback must not raise
        run["errors"] += 1
        if run["errors"] <= 5:
            print(f"car callback error: {error!r}", flush=True)


try:  # the PhysX Vehicle only exists in the physics engine after play
    SimulationManager.setup_simulation(dt=PHYSICS_DT, device="cpu")
except Exception as error:  # noqa: BLE001 - the scene already holds a physics scene, keep its settings if this fails
    print(f"(setup_simulation failed, using the scene's own physics settings: {error!r})", flush=True)
app_utils.play()
app_utils.update_app(steps=10)
try:
    from isaacsim.core.experimental.prims import RigidPrim

    speed_source["rigid"] = RigidPrim(args.car)
    speed_source["rigid"].get_velocities()  # fails here, not inside the callback, if the physics view is not usable
    print("speed source: physics body velocity (RigidPrim)", flush=True)
except Exception as error:  # noqa: BLE001
    speed_source["rigid"] = None
    print(f"speed source: change of USD position per step (RigidPrim not usable: {error!r})", flush=True)
SimulationManager.register_callback(on_physics_step, IsaacEvents.POST_PHYSICS_STEP)

print(f"listening on UDP {args.port} for {args.seconds:.0f} s (+{args.settle:.0f} s settle) ...", flush=True)
end = time.time() + args.seconds + args.settle
while time.time() < end:
    SimulationManager.step()  # physics only, no rendering
    time.sleep(PHYSICS_DT)  # keep to real time, because the relay streams state in real time

print(f"done: {run['packets']} state packets, car travelled {run['distance_m']:.2f} m, {run['errors']} callback errors", flush=True)
attr["accelerator"].Set(0.0)
app_utils.stop()
simulation_app.close()
