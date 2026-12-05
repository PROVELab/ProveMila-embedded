"""Emulated brake pressure sensor (analog voltage output).

What is known, from the team (there is no datasheet): powered with 5 V the sensor outputs about 0 V with the brake
released and about 0.5 V with the brake fully pressed, and it is "somewhat linear" in between.

So this model is an ASSUMPTION built on those two points: a straight line from 0 V to 0.5 V. If measured points are
available, pass them as `calibration` and the model follows them instead (piecewise linear).

This file only models the sensor's SIGNAL. It does not touch the firmware: there is no brake code in the repo yet, so
nothing reads this signal. To connect it, the firmware needs to know which node and ADC pin read the sensor and whether a
divider or amplifier sits in between (the pedal node reads each analog input through a resistor divider, for example).

Self-test: python brake_sensor_emulator.py
"""


def _clamp(value, low, high):
    return max(low, min(high, value))


class BrakePressureSensor:
    def __init__(self, v_released=0.0, v_full=0.5, supply_v=5.0, nominal_supply_v=5.0, ratiometric=False,
                 calibration=None):
        """
        v_released, v_full : output voltage at nominal supply with the brake released / fully pressed
        supply_v           : the supply voltage right now
        ratiometric        : if True the output scales with supply_v / nominal_supply_v (many analog sensors do this).
                             Unknown for this sensor, so the default is False.
        calibration        : optional measured points [(brake_fraction 0..1, volts), ...] replacing the straight line
        """
        self.v_released = v_released
        self.v_full = v_full
        self.supply_v = supply_v
        self.nominal_supply_v = nominal_supply_v
        self.ratiometric = ratiometric
        self.points = sorted(calibration) if calibration else [(0.0, v_released), (1.0, v_full)]

    def voltage(self, brake_percent):
        """Sensor output in volts for a brake pressed brake_percent (0..100) of the way."""
        x = _clamp(brake_percent / 100.0, 0.0, 1.0)
        pts = self.points
        volts = pts[-1][1]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if x <= x1:
                volts = y0 + (y1 - y0) * (x - x0) / (x1 - x0) if x1 > x0 else y1
                break
        if self.ratiometric:
            volts *= self.supply_v / self.nominal_supply_v
        return volts

    def millivolts(self, brake_percent):
        return int(round(self.voltage(brake_percent) * 1000))

    def percent_from_volts(self, volts):
        """Inverse: what brake percentage does this voltage mean? (what the firmware would compute)"""
        if self.ratiometric:
            volts /= self.supply_v / self.nominal_supply_v
        pts = self.points
        if volts <= pts[0][1]:
            return pts[0][0] * 100.0
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if volts <= y1:
                return (x0 + (x1 - x0) * (volts - y0) / (y1 - y0)) * 100.0 if y1 != y0 else x1 * 100.0
        return pts[-1][0] * 100.0


if __name__ == "__main__":
    sensor = BrakePressureSensor()
    print("brake %   output (mV)")
    for percent in (0, 25, 50, 75, 100):
        print(f"{percent:7d}   {sensor.millivolts(percent):8d}")

    assert sensor.millivolts(0) == 0 and sensor.millivolts(50) == 250 and sensor.millivolts(100) == 500
    assert sensor.millivolts(-10) == 0 and sensor.millivolts(150) == 500          # out of range is clamped
    for percent in (0, 10, 33, 50, 80, 100):                                       # the inverse gets the percent back
        assert abs(sensor.percent_from_volts(sensor.voltage(percent)) - percent) < 1e-9

    # measured points that bend the line: 50 % pressed gives 0.20 V instead of 0.25 V
    bent = BrakePressureSensor(calibration=[(0.0, 0.0), (0.5, 0.20), (1.0, 0.5)])
    assert bent.millivolts(50) == 200 and bent.millivolts(100) == 500
    assert abs(bent.percent_from_volts(0.20) - 50.0) < 1e-9

    # ratiometric option: output follows the supply (4.5 V supply gives 90 % of the voltage)
    ratio = BrakePressureSensor(ratiometric=True, supply_v=4.5)
    assert ratio.millivolts(100) == 450

    print("self-test OK")
