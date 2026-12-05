"""Emulated Elaphe emH300 inverter / motor controller for the CAN relay.

Speaks the protocol the MCU firmware expects (src/mcu/motor_h300/h300.h, h300.c, motor_send.c), SLAVE_ID = 1, as defined by
the EDrive user manual (059_Edrive_UserManual_v2.0.0, chapter 5):

  MCU -> motor  id 10   reference   [0] bit 0 = PWM command (1 = on), bits 1..2 = reference selection
                                    (0 neutral, 1 speed, 2 current), [1,2] reference (i16 LE; 0.125 RPM in speed mode,
                                    0.125 Arms in current mode), [3] discharge limit %, [4] regeneration limit %
  MCU -> motor  id 103  reset       [0]=1
  motor -> MCU  id 100  high freq   i16 LE: [0,1] quadrature current (0.125 A), [2,3] direct current, [4,5] speed RPM
                                    (sent in answer to every reference message)
  motor -> MCU  id 101  medium      [0,1] DC voltage (0.125 V), [2,3] DC current (0.125 A, i16), [4,5] current limit (u16)
                                    every 10 ms
  motor -> MCU  id 102  low         [0] protection, [1] safety error, [2] motor temp, [3] inverter temp, [4] bus cap
                                    temp (bytes = deg C + 60), [5] pwm status; every 100 ms
  motor -> MCU  id 150  protections 1 (1 Hz),  id 151  protections 2 (1 Hz)

Not emulated: the diagnostic message (id 105), the calibration messages (ids 11 and 104), the error message, the CAN timeout
protection, and the 20 ms high frequency message when no reference arrives.

The firmware sends byte 0 = 0b100, which the manual defines as "current reference" with the PWM command bit OFF. Whether the
real inverter then drives the motor is not known, so by default the emulator drives anyway (strict_pwm=False) and counts how
often it saw a reference with the PWM bit off (pwm_off_with_reference). strict_pwm=True follows the manual literally.

The physics is a simple model, not the real inverter:
  speed mode:   the speed follows the reference with a first-order lag.
  current mode: the current is the reference (limited), and without a simulator the speed comes from a point-mass car:
                wheel torque = TORQUE_PER_ARMS * current, minus rolling and air resistance. Its constants are ASSUMPTIONS
                (mass and wheel radius from the team's Mila car model; the torque per amp is a guess).
"""
import math
import struct
import time

REFERENCE_ID = 10
RESET_ID = 103
HIGH_ID = 100
MED_ID = 101
LOW_ID = 102
PROT1_ID = 150
PROT2_ID = 151

SPEED_TIME_CONSTANT_S = 0.5
DC_VOLTAGE_V = 320.0
CURRENT_LIMIT_ARMS = 400.0
MIN_HIGH_PERIOD_S = 0.005  # cap the high frequency replies at 200 Hz of wall-clock time

# point-mass car for current mode without a simulator
VEHICLE_MASS_KG = 907.2          # /Mila/Mila_Root in mila_vehicle.usd
WHEEL_RADIUS_M = 0.35025         # physxVehicleWheel:radius in mila_vehicle.usd
TORQUE_PER_ARMS = 2.5            # ASSUMPTION: N*m of wheel torque per Arms (1000 N*m peak at CURRENT_LIMIT_ARMS = 400)
ROLLING_RESISTANCE_N = 0.015 * VEHICLE_MASS_KG * 9.81
AIR_RESISTANCE_N_PER_MPS2 = 0.36  # 0.5 * 1.2 kg/m^3 * Cd*A of 0.6 m^2: an estimate
RPM_PER_MPS = 60.0 / (2.0 * math.pi * WHEEL_RADIUS_M)

MODES = {0: "neutral", 1: "speed", 2: "current"}


def _i16(value):
    return max(-32768, min(32767, int(value)))


class H300Emulator:
    def __init__(self, strict_pwm=False):
        self.strict_pwm = strict_pwm
        self.speed_rpm = 0.0
        self.mode = "neutral"          # what the last reference message selected
        self.pwm_on = False            # bit 0 of the last reference message
        self.active = False            # does the emulated motor act on the reference
        self.reference_raw = 0         # last reference, signed, in 0.125 units (RPM or Arms depending on the mode)
        self.discharge_limit_pct = 0
        self.regen_limit_pct = 0
        self.target_rpm = 0.0          # speed mode
        self.current_cmd_arms = 0.0    # current mode
        self.quadrature_arms = 0.0
        self.external_speed_rpm = None  # when set, the speed comes from a simulator instead of the built-in models
        self.resets = 0
        self.references = 0
        self.pwm_off_with_reference = 0
        self._last_update = None
        self._last_high = float("-inf")
        self._next_med = 0.0
        self._next_low = 0.0
        self._next_prot = 0.0

    # --- model -------------------------------------------------------------------------------------------------
    def _advance(self, now):
        if self._last_update is None or now <= self._last_update:
            self._last_update = now if self._last_update is None else self._last_update
            return
        dt = now - self._last_update
        self._last_update = now
        prev = self.speed_rpm
        if self.external_speed_rpm is not None:
            self.speed_rpm = self.external_speed_rpm  # a simulator owns the speed (see set_external_speed)
        elif self.mode == "speed":
            self.speed_rpm += (self.target_rpm - self.speed_rpm) * min(1.0, dt / SPEED_TIME_CONSTANT_S)
        else:
            self.speed_rpm = self._coast_or_push(dt)
        if self.mode == "current":
            self.quadrature_arms = max(-CURRENT_LIMIT_ARMS, min(CURRENT_LIMIT_ARMS, self.current_cmd_arms))
        elif self.active:
            accel = (self.speed_rpm - prev) / dt
            # torque current: a little to hold speed plus whatever is needed to accelerate
            self.quadrature_arms = 0.02 * self.speed_rpm + 0.05 * accel
        else:
            self.quadrature_arms = 0.0

    def _coast_or_push(self, dt):
        """Point-mass car: the current's torque pushes, rolling and air resistance push back. Returns the new speed in RPM."""
        v = self.speed_rpm / RPM_PER_MPS
        push = TORQUE_PER_ARMS * (self.current_cmd_arms if self.mode == "current" else 0.0) / WHEEL_RADIUS_M
        drag = ROLLING_RESISTANCE_N + AIR_RESISTANCE_N_PER_MPS2 * v * v
        if v == 0.0 and abs(push) <= ROLLING_RESISTANCE_N:
            return 0.0  # not enough force to start moving
        new_v = v + (push - math.copysign(drag, v if v != 0.0 else push)) / VEHICLE_MASS_KG * dt
        if v != 0.0 and (new_v > 0.0) != (v > 0.0) and abs(push) <= ROLLING_RESISTANCE_N:
            new_v = 0.0  # drag stops the car, it does not reverse it
        return new_v * RPM_PER_MPS

    # --- frames ------------------------------------------------------------------------------------------------
    def _high(self):
        return HIGH_ID, struct.pack("<hhh", _i16(self.quadrature_arms * 8), 0, _i16(self.speed_rpm))

    @property
    def dc_current_a(self):
        """Battery current the inverter reports (a rough model, not the real calculation)."""
        return abs(self.quadrature_arms) * 0.5 + 1.0

    def _medium(self):
        return MED_ID, struct.pack("<hhH", _i16(DC_VOLTAGE_V * 8), _i16(self.dc_current_a * 8), int(CURRENT_LIMIT_ARMS * 8))

    def _low(self):
        motor_c = 40 + self.speed_rpm / 100.0
        return LOW_ID, bytes([0, 0, int(motor_c) + 60, 35 + 60, 30 + 60, 1 if self.active else 0])

    @staticmethod
    def _prot1():
        # can timeout 1000 ms, regen 50 (-2A units), traction 100 (3A), stall type 1, stall time 50 (4 ms), stall current
        # 50 (2A), overspeed 200 (10 RPM)
        return PROT1_ID, struct.pack("<HBBBBBB", 1000, 50, 100, 1, 50, 50, 200)

    @staticmethod
    def _prot2():
        # max motor temp 110 C, gain 10, max inverter temp 70 C, gain 5, id overcurrent 150 (2A), overvoltage 200 (2V),
        # shutdown 100 (2V)
        return PROT2_ID, bytes([110, 10, 70, 5, 150, 200, 100])

    def set_external_speed(self, rpm):
        """Let a simulator (for example Isaac Sim) own the motor speed. The motor then reports this speed."""
        self.external_speed_rpm = float(rpm)

    # --- interface used by the relay ---------------------------------------------------------------------------
    def reference_summary(self):
        """The last reference message in plain terms, for the simulator bridge."""
        value = self.reference_raw * 0.125  # RPM in speed mode, Arms in current mode
        return {
            "reference_mode": self.mode,
            "reference_value": value if self.active else 0.0,
            "reference_current_a": value if self.mode == "current" and self.active else 0.0,
            "reference_speed_rpm": value if self.mode == "speed" and self.active else 0.0,
            "pwm_on": self.pwm_on,
            "pwm_off_with_reference": self.pwm_off_with_reference,
        }

    def on_frame(self, can_id, data, now=None):
        """Handle a frame seen on the bus. Returns a list of (id, data) frames the motor sends in reply."""
        now = time.monotonic() if now is None else now
        replies = []
        if can_id == RESET_ID:
            self.resets += 1
            self.speed_rpm = self.target_rpm = self.current_cmd_arms = 0.0
            self.mode, self.active = "neutral", False
        elif can_id == REFERENCE_ID and len(data) >= 5:
            self.references += 1
            self._advance(now)  # up to now the previous reference was in effect
            byte0 = data[0]
            self.pwm_on = bool(byte0 & 0b001)
            self.mode = MODES.get((byte0 >> 1) & 0b11, "neutral")  # selection 3 is not defined in the manual
            self.reference_raw = struct.unpack("<h", data[1:3])[0]
            self.discharge_limit_pct, self.regen_limit_pct = data[3], data[4]
            if self.mode != "neutral" and not self.pwm_on:
                self.pwm_off_with_reference += 1
            self.active = self.mode != "neutral" and (self.pwm_on or not self.strict_pwm)
            self.target_rpm = self.reference_raw * 0.125 if self.active and self.mode == "speed" else 0.0
            self.current_cmd_arms = self.reference_raw * 0.125 if self.active and self.mode == "current" else 0.0
            if now - self._last_high >= MIN_HIGH_PERIOD_S:
                self._last_high = now
                replies.append(self._high())
        return replies

    def tick(self, now=None):
        """Periodic frames. Call often (every few ms). Returns a list of (id, data)."""
        now = time.monotonic() if now is None else now
        self._advance(now)
        out = []
        if now >= self._next_med:
            self._next_med = now + 0.010
            out.append(self._medium())
        if now >= self._next_low:
            self._next_low = now + 0.100
            out.append(self._low())
        if now >= self._next_prot:
            self._next_prot = now + 1.0
            out.append(self._prot1())
            out.append(self._prot2())
        return out


def _run(emu, seconds, byte0, reference, t):
    for _ in range(int(seconds * 100)):
        t += 0.01
        emu.on_frame(REFERENCE_ID, struct.pack("<BhBB", byte0, reference, 50, 50), now=t)
    return t


if __name__ == "__main__":
    # Self-test of the model.
    emu = H300Emulator()
    t = 0.0
    emu.on_frame(RESET_ID, bytes([1]), now=t)

    # speed mode (selection 1, PWM on = 0b011): a reference of 4000 (= 500 RPM) ramps the speed up, neutral brings it back
    t = _run(emu, 3, 0b011, 4000, t)
    print(f"speed mode, 3 s at reference 4000: speed={emu.speed_rpm:.0f} RPM (target 500), mode={emu.mode}")
    assert emu.mode == "speed" and 480 < emu.speed_rpm <= 500
    t = _run(emu, 3, 0, 0, t)
    print(f"neutral, 3 s:                      speed={emu.speed_rpm:.0f} RPM (coasts down from 500, not a lag to 0)")
    assert emu.mode == "neutral" and emu.quadrature_arms == 0.0

    # current mode (selection 2, PWM on = 0b101): 600 raw = 75 Arms is torque, the speed comes from the car model
    emu = H300Emulator()
    t = _run(emu, 5, 0b101, 600, 0.0)
    print(f"current mode, 5 s at 75 Arms:      speed={emu.speed_rpm:.0f} RPM, quadrature={emu.quadrature_arms:.1f} A, mode={emu.mode}")
    assert emu.mode == "current" and emu.quadrature_arms == 75.0 and 30 < emu.speed_rpm < 120
    assert emu.reference_summary()["reference_current_a"] == 75.0 and emu.reference_summary()["reference_speed_rpm"] == 0.0
    t = _run(emu, 3, 0b101, -200, t)  # negative current brakes (the reference is signed)
    print(f"negative current, 3 s at -25 Arms: speed={emu.speed_rpm:.0f} RPM")
    assert emu.quadrature_arms == -25.0

    # what the firmware really sends: 0b100 = current reference, PWM bit off
    lenient, strict = H300Emulator(), H300Emulator(strict_pwm=True)
    _run(lenient, 3, 0b100, 600, 0.0)
    _run(strict, 3, 0b100, 600, 0.0)
    print(f"firmware byte 0b100: lenient speed={lenient.speed_rpm:.0f} RPM, strict speed={strict.speed_rpm:.0f} RPM, "
          f"PWM-off references seen={lenient.pwm_off_with_reference}")
    assert lenient.speed_rpm > 20 and strict.speed_rpm == 0.0 and lenient.pwm_off_with_reference == 300

    frames = emu.tick(now=t + 1)
    print("tick frames:", [(i, d.hex(" ")) for i, d in frames])
    print("self-test OK")
