# emulation-tools

Host-side tools for running the firmware in QEMU (ESP32) on a PC, without hardware.

QEMU has no CAN controller, so in QEMU builds (`-D CMAKE_QEMU_BUILD=ON`) the firmware carries CAN frames over UART1
(see `src/pecan/espSpecific.c`). `can_relay.py` connects to each emulated chip, acts as the CAN bus, and hosts emulated
devices.

## Files

| File | What it is |
|---|---|
| `can_relay.py` | The CAN bus. Joins the UART1 of each QEMU instance; options `--motor`, `--pedal`, `--sim-port`, `--quiet` |
| `h300_emulator.py` | Emulated H300 inverter / motor controller (used by `can_relay.py --motor`). Decodes the reference message as the EDrive manual defines it (PWM bit, neutral / speed / current selection, signed reference). The firmware sends a *current* (torque) reference with the PWM bit off; the emulator drives anyway unless `strict_pwm=True` and counts those messages. In current mode the speed comes from the simulator, or from a point-mass car with assumed constants. Run it directly for a self-test |
| `bms_emulator.py` | Emulated REC Master 10M BMS (used by `can_relay.py --bms`): its CAN messages 0x041-0x045 every 150 ms, built from the 10M user manual's tables. The pack layout is the team's (three 2Q slaves with 15 + 15 + 10 = 40 cells); the 20 Ah capacity, cell resistance and limits are assumed. Nothing in `ProveMila-embedded` reads these messages yet, so the firmware only tolerates them. Run it directly for a self-test, or `demo.ps1 bms` |
| `sx1262_emulator.py` | Emulated Semtech SX1262 LoRa radio (the chip on the Ebyte E22P module) and a shared radio medium, built from the SX1261/2 datasheet: the SPI command interface, chip modes, status byte, IRQs and the DIO1 pin, BUSY, LoRa time on air, loss / CRC errors / collisions. LoRa only. Run it directly for a self-test |
| `lora_relay.py`, `lora_test/` | The emulated radios in QEMU. `lora_test/` is a small ESP-IDF project (not part of the car's firmware) that runs the real RadioLib 7.6.0, the version the car's telemetry code uses, with the car's radio settings, through `QemuLoraHal.h`: a RadioLib hardware layer that sends every SPI transfer and the NRST/BUSY/DIO1 pins over UART2 to `lora_relay.py`, which runs one emulated SX1262 per QEMU node on a shared radio medium. `demo.ps1 lora` builds a transmitter and a receiver and runs them. The car's own driver (`LoraCommon` in MilaMonorepo, not in this repo) has not been run on it yet, only RadioLib |
| `isaac_sim_bridge_test.py` | First test inside real Isaac Sim 6.1 (headless, no vehicle yet), using the current per-step callback pattern from the installed examples. Run in real Isaac Sim 6.1 (headless): works. Copy it and `qemu_bridge_client.py` to the Isaac Sim machine, run `/opt/isaacsim/python.sh isaac_sim_bridge_test.py --port 50061`, and run `demo.ps1 isaac` on the PC |
| `isaac_sim_vehicle_test.py` | Next step after `isaac_sim_bridge_test.py`: a Jetbot (placeholder for the car) driven by the firmware's motor command, with the robot's real speed from the physics engine fed back to the firmware. Run in real Isaac Sim 6.1 (headless) with the real firmware: the firmware sees distinct speeds for each throttle level. The Jetbot's wheel joints are limited to 12.56 rad/s (about 0.41 m/s), so the car's speed is scaled by `--speed-scale` (default 0.15). Needs Isaac Sim's asset library (downloaded from NVIDIA's servers) |
| `isaac_sim_car_test.py` | The team's Mila car model (`parking_lot.usda` + `mila_vehicle.usd`, PhysX Vehicle, not in this repo) driven by the firmware's motor command: the firmware's current (torque) request becomes the car's accelerator (`--full-current-a`), the brake is scripted (`--brake-profile`), and the car's real speed goes back to the firmware. An earlier speed-loop version ran in real Isaac Sim 6.1 (headless); this current-to-accelerator version has only been tested against fake Isaac modules. The scene's own start position runs into `Cone_33` after 7.5 m, so the script starts the car in a clear lane (`--start-x -27 --start-y -7`) |
| `brake_sensor_emulator.py` | Model of the brake pressure sensor's analog output (assumed straight line, 0 V released to 0.5 V fully pressed at 5 V; no datasheet). Signal model only: no firmware reads a brake sensor yet |
| `console_probe.py` | Reads the firmware's own status register through its console (`vsr_top`) |
| `qemu_bridge_client.py`, `mock_sim.py`, `isaac_sim_example.py` | Simulator side of the Isaac Sim bridge (UDP + JSON). `isaac_sim_example.py` is untested. Two directions: the simulator starts the conversation (`can_relay.py --sim-port`, client `QemuBridge`) or the relay does (`--sim-connect HOST:PORT`, client `QemuBridgeListener`, for a simulator on a machine that cannot reach the relay's PC) |
| `demo.ps1` | Builds what is needed and runs a demo: `hello`, `mcu`, `cantest`, `twonode`, `motor`, `pedal`, `sim` |
| `can_test.c` | Test showing the CAN driver does nothing in QEMU |
| `uart_test.c`, `uart_test_CMakeLists.txt`, `relay.py` | Test that two QEMU instances can exchange bytes over UART1 |

## Run a demo

Needs ESP-IDF 5.5.x (installed with the EIM installer, which also installs QEMU) and Python 3. From the repo root,
in PowerShell:

```powershell
.\emulation-tools\demo.ps1 mcu          # run with no name to list all demos
```

The first run of a demo builds the firmware (several minutes). The result is cached in `emulation-tools\demo_tmp`
(git-ignored). After changing `sdkconfig.mcu` or any firmware code, add `-Rebuild`.

## Notes

- The QEMU emulation is for functional tests. QEMU does not run in real time.
- In QEMU, with `CONFIG_FREERTOS_HZ=100` (the value committed in `sdkconfig.mcu`) the firmware asserts in
  `xTaskDelayUntil` right after `Resetting motor` and reboots in a loop: the motor task waits 5 ms between commands,
  which is 0 ticks at 100 Hz. With 1000 it runs stably. It is not known whether the car's own build is affected.
