"""Emulated REC Master 10M battery management system for the CAN relay.

The car uses the REC Master 10M as the BMS "commander". It talks to the 2Q BMS slave units over RS-485 and reports the pack to
the car over CAN; the car never talks to the 2Qs. So the only thing to emulate is the 10M's CAN output, defined in the REC
Master 10M user manual (UserManual_REC_Master_10M.pdf, "CAN Communication", tables 17-23, "REC BMS CAN protocol"):

  11-bit identifiers 0x041 .. 0x045, every 150 ms, multi-byte values big endian (high byte first):
  0x041  [0] state of charge (0.5 %/LSB)  [1] state of health (0.5 %/LSB)  [2,3] pack voltage (0.1 V/LSB, u16)
         [4,5] pack current (50 mA/LSB, i16, + = discharge)  [6] max pack temperature (deg C, i8)  [7] min pack temperature
  0x042  [0,1] lowest cell voltage (mV)  [2,3] highest cell voltage (mV)  [4] low cell slave position (1-16)
         [5] low cell slave number (1-12)  [6] high cell slave position  [7] high cell slave number
  0x043  [0] max temperature slave position  [1] its slave number  [2] min temperature slave position  [3] its slave number
         [4] max BMS temperature  [5] error number (0 = none)  [6] error unit address  [7] error unit position
  0x044  [0,1] charge voltage (0.1 V/LSB)  [2,3] max charging current (0.1 A/LSB, i16)  [4,5] max discharge current
         (0.1 A/LSB, i16)  [6,7] discharge voltage (0.1 V/LSB).  The manual's table names bytes 5-6 "Max charging current" a
         second time; reading it as the discharge current limit is an assumption.
  0x045  [0,1] discharged Ah (1 Ah/LSB)  [2] connection status (0 unconnected, 1 pre-charge, 2 connected, 3 shutting down)
         [3] relay status (bit 0 = relay 1 ... bit 3 = relay 4)  (4 data bytes)

Bit rate: the 10M defaults to 250 kbit/s (11-bit); the CANS setting selects others (CANS 3 = 500 kbit/s). The car's CAN driver runs
at 500 kbit/s, so a real 10M on the car's bus must be set to CANS 3. QEMU has no bit rate, so this emulator ignores it.

The pack itself is a simple model, not the real battery. The layout is what the team told us (three 2Q slave units: 15, 15 and 10
cells, 40 cells in series in total). The capacity, cell resistance and voltage limits are ASSUMPTIONS.
"""
import math
import struct

IDS = (0x041, 0x042, 0x043, 0x044, 0x045)
PERIOD_S = 0.150

# pack layout from the team: three 2Q slave units with 15, 15 and 10 cells. The rest is assumed.
SLAVE_CELLS = (15, 15, 10)
CELLS_SERIES = sum(SLAVE_CELLS)   # 40
CAPACITY_AH = 20.0                # ASSUMPTION
CELL_RESISTANCE_OHM = 0.002      # per cell, so the pack voltage sags under load
CELL_V_EMPTY, CELL_V_FULL = 3.3, 4.15
CHARGE_V_PER_CELL, DISCHARGE_V_PER_CELL = 4.15, 3.2
MAX_CHARGE_A, MAX_DISCHARGE_A = 40.0, 200.0
AMBIENT_C = 25.0
PACK_HEAT_CAPACITY_J_PER_K = 18000.0   # roughly 40 cells of about 0.45 kg
COOLING_PER_S = 0.002


def _u16(value):
    return max(0, min(65535, int(round(value))))


def _i16(value):
    return max(-32768, min(32767, int(round(value))))


def _i8(value):
    return max(-127, min(127, int(round(value))))


class BmsEmulator:
    def __init__(self, soc=0.8, soh=1.0):
        self.discharged_ah = (1.0 - soc) * CAPACITY_AH * soh
        self.soh = soh
        self.current_a = 0.0            # + = the pack discharges (the car draws power)
        self.temp_c = AMBIENT_C
        self.error = 0                  # error number (0 = none), see set_error
        self.connection = 1             # pre-charge until connect_after_s has passed
        self.connect_after_s = 2.0
        self.low_cell_offset_v = 0.012  # the weakest cell sits this far under the average
        self.high_cell_offset_v = 0.008
        self.frames_sent = 0
        self._started = None
        self._last_update = None
        self._next = 0.0

    # --- model -------------------------------------------------------------------------------------------------
    @property
    def soc(self):
        return max(0.0, min(1.0, 1.0 - self.discharged_ah / (CAPACITY_AH * self.soh)))

    def cell_voltage(self):
        """Average cell voltage: open circuit (linear in the charge) minus the drop across the cell resistance."""
        open_circuit = CELL_V_EMPTY + (CELL_V_FULL - CELL_V_EMPTY) * self.soc
        return open_circuit - self.current_a * CELL_RESISTANCE_OHM

    def pack_voltage(self):
        return self.cell_voltage() * CELLS_SERIES

    def set_current(self, current_a):
        """Tell the model how much current the car draws from the pack (+ = discharge, - = regeneration)."""
        self.current_a = float(current_a)

    def set_error(self, number, unit_address=0, unit_position=0):
        """Report an error number (0-16, 0 = none) in message 0x043, for testing the firmware's reaction."""
        self.error, self._error_unit = int(number), (int(unit_address), int(unit_position))

    _error_unit = (0, 0)

    def _advance(self, now):
        if self._started is None:
            self._started = self._last_update = now
        dt = now - self._last_update
        self._last_update = now
        if dt > 0.0:
            self.discharged_ah = max(0.0, min(CAPACITY_AH * self.soh, self.discharged_ah + self.current_a * dt / 3600.0))
            # the pack warms up with the I^2 R losses and cools towards the ambient temperature
            heating = (self.current_a ** 2) * CELLS_SERIES * CELL_RESISTANCE_OHM / PACK_HEAT_CAPACITY_J_PER_K
            self.temp_c += (heating - (self.temp_c - AMBIENT_C) * COOLING_PER_S) * dt
        if self.connection == 1 and now - self._started >= self.connect_after_s:
            self.connection = 2

    # --- frames ------------------------------------------------------------------------------------------------
    def frames(self):
        """The five messages, as (id, data) with the manual's scaling."""
        average = self.cell_voltage()
        pack_v = self.pack_voltage()
        t = self.temp_c
        msg41 = struct.pack(">BBHhbb", _u16(self.soc * 200), _u16(self.soh * 200), _u16(pack_v * 10),
                            _i16(self.current_a / 0.05), _i8(t + 1.0), _i8(t - 1.0))
        msg42 = struct.pack(">HHBBBB", _u16((average - self.low_cell_offset_v) * 1000),
                            _u16((average + self.high_cell_offset_v) * 1000), 7, 2, 12, 1)
        msg43 = struct.pack(">BBBBbBBB", 3, 1, 9, 2, _i8(t), self.error, *self._error_unit)
        msg44 = struct.pack(">HhhH", _u16(CHARGE_V_PER_CELL * CELLS_SERIES * 10), _i16(MAX_CHARGE_A * 10),
                            _i16(MAX_DISCHARGE_A * 10), _u16(DISCHARGE_V_PER_CELL * CELLS_SERIES * 10))
        relays = 0b0011 if self.connection == 2 else (0b0001 if self.connection == 1 else 0)
        msg45 = struct.pack(">HBB", _u16(self.discharged_ah), self.connection, relays)
        return list(zip(IDS, (msg41, msg42, msg43, msg44, msg45)))

    def tick(self, now):
        """Call often. Returns the five messages every 150 ms, otherwise an empty list."""
        self._advance(now)
        if now < self._next:
            return []
        self._next = now + PERIOD_S
        self.frames_sent += 5
        return self.frames()


def decode(can_id, data):
    """Plain-language reading of one of the messages, the way a receiver would use the manual's tables."""
    if can_id == 0x041:
        soc, soh, volts, amps, tmax, tmin = struct.unpack(">BBHhbb", data[:8])
        return {"soc_pct": soc * 0.5, "soh_pct": soh * 0.5, "pack_v": volts * 0.1, "pack_a": amps * 0.05,
                "max_temp_c": tmax, "min_temp_c": tmin}
    if can_id == 0x042:
        low, high, lp, ln, hp, hn = struct.unpack(">HHBBBB", data[:8])
        return {"low_cell_v": low / 1000.0, "high_cell_v": high / 1000.0, "low_cell_pos": (lp, ln), "high_cell_pos": (hp, hn)}
    if can_id == 0x043:
        tp, tn, mp, mn, bms_t, err, unit_addr, unit_pos = struct.unpack(">BBBBbBBB", data[:8])
        return {"max_temp_pos": (tp, tn), "min_temp_pos": (mp, mn), "bms_temp_c": bms_t, "error": err,
                "error_unit": (unit_addr, unit_pos)}
    if can_id == 0x044:
        cv, ci, di, dv = struct.unpack(">HhhH", data[:8])
        return {"charge_v": cv * 0.1, "max_charge_a": ci * 0.1, "max_discharge_a": di * 0.1, "discharge_v": dv * 0.1}
    if can_id == 0x045:
        ah, state, relays = struct.unpack(">HBB", data[:4])
        return {"discharged_ah": ah, "connection": ("unconnected", "pre-charge", "connected", "shutting down")[state & 3],
                "relays": [bool(relays >> i & 1) for i in range(4)]}
    raise ValueError(f"not a REC BMS message: {can_id:#x}")


if __name__ == "__main__":
    # Self-test: every message round-trips through the manual's scaling, the charge runs down under load, errors are reported.
    bms = BmsEmulator(soc=0.8)
    t = 0.0
    assert bms.tick(t) and not bms.tick(t + 0.05) and bms.tick(t + 0.15)  # five frames, every 150 ms
    sent = dict(bms.frames())
    assert set(sent) == set(IDS) and len(sent[0x045]) == 4 and all(len(sent[i]) == 8 for i in IDS[:4])
    rest = decode(0x041, sent[0x041])
    print("at rest:   ", rest)
    assert abs(rest["soc_pct"] - 80.0) < 0.5 and abs(rest["pack_v"] - bms.pack_voltage()) < 0.1 and rest["pack_a"] == 0.0
    assert decode(0x045, sent[0x045])["connection"] == "pre-charge"

    bms.set_current(150.0)  # a heavy load for an hour of simulated time in 20 s steps
    for _ in range(180):
        t += 20.0
        bms.tick(t)
    loaded = decode(0x041, dict(bms.frames())[0x041])
    print("under load:", loaded, "| discharged Ah:", decode(0x045, dict(bms.frames())[0x045])["discharged_ah"])
    assert loaded["soc_pct"] < rest["soc_pct"] and loaded["pack_v"] < rest["pack_v"] and loaded["max_temp_c"] > rest["max_temp_c"]
    assert abs(loaded["pack_a"] - 150.0) < 0.05
    assert decode(0x045, dict(bms.frames())[0x045])["connection"] == "connected"

    cells = decode(0x042, dict(bms.frames())[0x042])
    assert cells["low_cell_v"] < cells["high_cell_v"]
    bms.set_current(-30.0)  # regeneration: negative current, the signed field must survive
    assert abs(decode(0x041, dict(bms.frames())[0x041])["pack_a"] + 30.0) < 0.05
    bms.set_error(5, 2, 7)
    assert decode(0x043, dict(bms.frames())[0x043])["error"] == 5
    print("self-test OK")
