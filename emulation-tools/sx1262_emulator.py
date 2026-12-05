"""Emulated Semtech SX1262 LoRa radio (the chip on the Ebyte E22P module) and a shared radio medium between radios.

Built from the SX1261/2 datasheet (DS.SX1261-2 V1.1): chapter 11 (command list and opcodes), 13 (command formats, status byte,
IRQ bits, LoRa modulation and packet parameters), 12 (registers). The car's telemetry (LoraCommon driver: 915 MHz, 500 kHz,
SF8, bursts of up to 255 bytes) drives the chip from an ESP32 over SPI with BUSY, DIO1 and NRST pins.

What is modelled (LoRa packet type only; GFSK is not):
  * the SPI command interface: transfer(mosi_bytes) -> miso_bytes, with the datasheet's byte layouts (first byte back is RFU,
    then the status byte, then data) for SetStandby / SetSleep / SetFs / SetTx / SetRx, SetPacketType, SetRfFrequency,
    SetModulationParams, SetPacketParams, SetBufferBaseAddress, SetDioIrqParams, Get/ClearIrqStatus, Write/ReadBuffer,
    Write/ReadRegister, GetStatus, GetRxBufferStatus, GetPacketStatus, GetRssiInst, GetDeviceErrors, ClearDeviceErrors and the
    configuration commands that only store their value (PA, TX power, regulator, calibration, DIO2/DIO3, fallback mode, ...);
  * chip modes and the status byte, the 256-byte data buffer, IRQ flags with the IRQ mask and the DIO1 pin, BUSY (briefly high
    after mode commands), RX timeouts in 15.625 us steps, single and continuous receive, return to STDBY_RC after TX/RX;
  * time on air from the LoRa formula (SF7-SF12), so a 255-byte packet at SF8 / 500 kHz takes about 0.18 s;
  * the medium: a transmission reaches every radio that was already listening on the same frequency, spreading factor,
    bandwidth, sync word and IQ setting, with RSSI and SNR; optional packet loss and CRC errors; overlapping transmissions
    collide.

NOT modelled: GFSK, CAD, duty-cycle receive, SF5/SF6 timing, real RF behaviour (range is just the RSSI you set), the exact
BUSY timing (0.2 ms after mode commands is an assumption), and the firmware side: nothing here is connected to a driver yet,
because the telemetry firmware (LoraCommon, telemTX, telemRX) is not in ProveMila-embedded.

Time is passed in by the caller (seconds, any clock), so tests are deterministic and a relay can use time.monotonic().
"""
import math
import random

# --- opcodes (datasheet table 11-1 .. 11-5) -------------------------------------------------------------------------------------
SET_SLEEP, SET_STANDBY, SET_FS, SET_TX, SET_RX = 0x84, 0x80, 0xC1, 0x83, 0x82
STOP_TIMER_ON_PREAMBLE, SET_RX_DUTY_CYCLE, SET_CAD = 0x9F, 0x94, 0xC5
SET_TX_CONTINUOUS_WAVE, SET_TX_INFINITE_PREAMBLE = 0xD1, 0xD2
SET_REGULATOR_MODE, CALIBRATE, CALIBRATE_IMAGE, SET_PA_CONFIG, SET_RXTX_FALLBACK_MODE = 0x96, 0x89, 0x98, 0x95, 0x93
WRITE_REGISTER, READ_REGISTER, WRITE_BUFFER, READ_BUFFER = 0x0D, 0x1D, 0x0E, 0x1E
SET_DIO_IRQ_PARAMS, GET_IRQ_STATUS, CLEAR_IRQ_STATUS, SET_DIO2_AS_RF_SWITCH, SET_DIO3_AS_TCXO = 0x08, 0x12, 0x02, 0x9D, 0x97
SET_RF_FREQUENCY, SET_PACKET_TYPE, GET_PACKET_TYPE, SET_TX_PARAMS = 0x86, 0x8A, 0x11, 0x8E
SET_MODULATION_PARAMS, SET_PACKET_PARAMS, SET_CAD_PARAMS, SET_BUFFER_BASE_ADDRESS, SET_LORA_SYMB_NUM_TIMEOUT = 0x8B, 0x8C, 0x88, 0x8F, 0xA0
GET_STATUS, GET_RSSI_INST, GET_RX_BUFFER_STATUS, GET_PACKET_STATUS = 0xC0, 0x15, 0x13, 0x14
GET_DEVICE_ERRORS, CLEAR_DEVICE_ERRORS, GET_STATS, RESET_STATS = 0x17, 0x07, 0x10, 0x00

# chip modes (status byte bits 6:4) and command status (bits 3:1), table 13-77
MODE_SLEEP, MODE_STDBY_RC, MODE_STDBY_XOSC, MODE_FS, MODE_RX, MODE_TX = -1, 2, 3, 4, 5, 6
CMD_DATA_AVAILABLE, CMD_PROCESSING_ERROR, CMD_TX_DONE = 2, 4, 6

# IRQ bits, table 13-29
IRQ_TX_DONE, IRQ_RX_DONE, IRQ_PREAMBLE, IRQ_SYNC_WORD, IRQ_HEADER_VALID, IRQ_HEADER_ERR = 1 << 0, 1 << 1, 1 << 2, 1 << 3, 1 << 4, 1 << 5
IRQ_CRC_ERR, IRQ_CAD_DONE, IRQ_CAD_DETECTED, IRQ_TIMEOUT = 1 << 6, 1 << 7, 1 << 8, 1 << 9

PACKET_TYPE_GFSK, PACKET_TYPE_LORA = 0, 1
BW_KHZ = {0x00: 7.81, 0x08: 10.42, 0x01: 15.63, 0x09: 20.83, 0x02: 31.25, 0x0A: 41.67, 0x03: 62.5, 0x04: 125.0, 0x05: 250.0, 0x06: 500.0}
FXTAL_HZ = 32_000_000
PLL_STEP_HZ = FXTAL_HZ / (1 << 25)
REG_SYNC_WORD_MSB, REG_SYNC_WORD_LSB = 0x0740, 0x0741
REG_VERSION_STRING = 0x0320          # RadioLib SX126X_REG_VERSION_STRING
# RadioLib's SX1262 class checks for the text "SX1261" here (RADIOLIB_SX1262_CHIP_TYPE in SX1262.h); the suffix is made up
VERSION_STRING = "SX1261 EMU"
BUSY_AFTER_MODE_COMMAND_S = 0.0002  # assumption; set an instance's busy_time_s to 0 to keep BUSY always low


def time_on_air_s(sf, bw_khz, cr, payload_len, preamble_symbols, explicit_header=True, crc_on=True):
    """LoRa time on air in seconds: Semtech's formula (SX127x/SX126x, SF7-SF12). cr is 1..4 for coding rate 4/5..4/8."""
    if not 7 <= sf <= 12:
        raise ValueError("time on air is only modelled for SF7-SF12")
    t_sym = (1 << sf) / (bw_khz * 1000.0)
    low_data_rate_optimize = 1 if t_sym > 0.016 else 0
    ih = 0 if explicit_header else 1
    numerator = 8 * payload_len - 4 * sf + 28 + (16 if crc_on else 0) - 20 * ih
    payload_symbols = 8 + max(math.ceil(numerator / (4 * (sf - 2 * low_data_rate_optimize))) * (cr + 4), 0)
    return (preamble_symbols + 4.25 + payload_symbols) * t_sym


class Sx1262:
    def __init__(self, name="radio", busy_time_s=BUSY_AFTER_MODE_COMMAND_S):
        self.name = name
        self.busy_time_s = busy_time_s
        self.medium = None
        self.reset(0.0)

    # --- power-on / NRST -----------------------------------------------------------------------------------------------
    def reset(self, now):
        """NRST pulse: everything back to the defaults, chip in STDBY_RC."""
        self.mode = MODE_STDBY_RC
        self.cmd_status = 0
        self.packet_type = PACKET_TYPE_GFSK     # datasheet default
        self.rf_freq_raw = 0
        self.sf, self.bw_code, self.cr, self.ldro = 7, 0x04, 1, 0
        self.preamble, self.header_type, self.payload_len, self.crc_on, self.invert_iq = 12, 0, 255, 0, 0
        self.tx_base, self.rx_base = 0, 0
        self.buffer = bytearray(256)
        self.registers = {REG_SYNC_WORD_MSB: 0x14, REG_SYNC_WORD_LSB: 0x24}  # private network, 0x1424
        for i, ch in enumerate(VERSION_STRING.ljust(16, "\0")):                # RadioLib's findChip() compares the first 6 characters
            self.registers[REG_VERSION_STRING + i] = ord(ch)
        self.irq_mask = self.dio1_mask = self.dio2_mask = self.dio3_mask = 0
        self.irq_status = 0
        self.device_errors = 0
        self.fallback_mode = MODE_STDBY_RC
        self.rx_len, self.rx_ptr, self.rssi_pkt, self.snr_pkt = 0, 0, 0, 0
        self.rx_timeout_at = None      # time the running receive gives up
        self.rx_since = None           # time the radio started listening
        self.rx_continuous = False
        self.rx_lock = None            # (lock_time, end_time, packet) of a reception in progress
        self.tx_end = None
        self.tx_start = None
        self._busy_until = 0.0
        self.packets_received = self.packets_sent = self.crc_errors = 0

    # --- pins ----------------------------------------------------------------------------------------------------------
    def busy(self, now):
        return now < self._busy_until

    @property
    def dio1(self):
        return bool(self.irq_status & self.dio1_mask)

    @property
    def dio2(self):
        return bool(self.irq_status & self.dio2_mask)

    @property
    def dio3(self):
        return bool(self.irq_status & self.dio3_mask)

    # --- helpers -------------------------------------------------------------------------------------------------------
    @property
    def rf_freq_hz(self):
        return self.rf_freq_raw * PLL_STEP_HZ

    @property
    def bw_khz(self):
        return BW_KHZ.get(self.bw_code, 125.0)

    @property
    def sync_word(self):
        return (self.registers.get(REG_SYNC_WORD_MSB, 0) << 8) | self.registers.get(REG_SYNC_WORD_LSB, 0)

    def _status(self):
        mode = MODE_STDBY_RC if self.mode == MODE_SLEEP else self.mode
        return ((mode & 0x7) << 4) | ((self.cmd_status & 0x7) << 1)

    def _raise_irq(self, bits):
        self.irq_status |= bits & self.irq_mask   # only the IRQs enabled by SetDioIrqParams are flagged

    def _enter(self, mode, now, busy=True):
        self.mode = mode
        if busy:
            self._busy_until = max(self._busy_until, now + self.busy_time_s)

    # --- the SPI interface ---------------------------------------------------------------------------------------------
    def transfer(self, mosi, now):
        """One SPI transaction (NSS low .. high). Returns as many bytes as were sent."""
        mosi = bytes(mosi)
        self.tick(now)
        if self.mode == MODE_SLEEP:
            self.mode = MODE_STDBY_RC  # NSS wakes the chip
        if not mosi:
            return b""
        op, args = mosi[0], mosi[1:]
        st = self._status()
        # byte 0 is RFU (0). The chip answers with its status byte from then on until data starts; RadioLib reads the status
        # from byte 1 of every response and takes 0x00 as "chip not found".
        out = bytearray([0] + [st] * (len(mosi) - 1))
        self.cmd_status = 0

        def reply(*data, first=1):
            for i, b in enumerate(data):
                if first + i < len(out):
                    out[first + i] = b

        if op == GET_STATUS:
            reply(st)
        elif op == SET_STANDBY:
            self._enter(MODE_STDBY_XOSC if (args[:1] == b"\x01") else MODE_STDBY_RC, now)
            self._stop_rf()
            reply(*([st] * len(args)))
        elif op == SET_SLEEP:
            self._stop_rf()
            self.mode = MODE_SLEEP
            self._busy_until = now + self.busy_time_s
        elif op == SET_FS:
            self._stop_rf()
            self._enter(MODE_FS, now)
        elif op == SET_TX:
            self._start_tx(now, int.from_bytes(args[:3], "big"))
        elif op == SET_RX:
            self._start_rx(now, int.from_bytes(args[:3], "big"))
        elif op == SET_PACKET_TYPE:
            self.packet_type = args[0]
        elif op == GET_PACKET_TYPE:
            reply(st, self.packet_type)
        elif op == SET_RF_FREQUENCY:
            self.rf_freq_raw = int.from_bytes(args[:4], "big")
        elif op == SET_MODULATION_PARAMS and self.packet_type == PACKET_TYPE_LORA:
            self.sf, self.bw_code, self.cr, self.ldro = args[0], args[1], args[2], args[3]
        elif op == SET_PACKET_PARAMS and self.packet_type == PACKET_TYPE_LORA:
            self.preamble = (args[0] << 8) | args[1]
            self.header_type, self.payload_len, self.crc_on, self.invert_iq = args[2], args[3], args[4], args[5]
        elif op == SET_BUFFER_BASE_ADDRESS:
            self.tx_base, self.rx_base = args[0], args[1]
        elif op == SET_DIO_IRQ_PARAMS:
            self.irq_mask, self.dio1_mask, self.dio2_mask, self.dio3_mask = (int.from_bytes(args[i:i + 2], "big") for i in (0, 2, 4, 6))
            self.irq_status &= self.irq_mask
        elif op == GET_IRQ_STATUS:
            reply(st, self.irq_status >> 8, self.irq_status & 0xFF)
        elif op == CLEAR_IRQ_STATUS:
            self.irq_status &= ~int.from_bytes(args[:2], "big") & 0xFFFF
        elif op == WRITE_BUFFER:
            offset = args[0]
            for i, b in enumerate(args[1:]):
                self.buffer[(offset + i) & 0xFF] = b
        elif op == READ_BUFFER:
            offset = args[0]
            reply(st, first=2)
            for i in range(3, len(mosi)):
                out[i] = self.buffer[(offset + i - 3) & 0xFF]
        elif op == WRITE_REGISTER:
            address = int.from_bytes(args[:2], "big")
            for i, b in enumerate(args[2:]):
                self.registers[address + i] = b
        elif op == READ_REGISTER:
            address = int.from_bytes(args[:2], "big")
            reply(st, first=3)
            for i in range(4, len(mosi)):
                out[i] = self.registers.get(address + i - 4, 0)
        elif op == GET_RX_BUFFER_STATUS:
            reply(st, self.rx_len, self.rx_ptr)
        elif op == GET_PACKET_STATUS:
            reply(st, self.rssi_pkt, self.snr_pkt & 0xFF, self.rssi_pkt)  # RssiPkt, SnrPkt, SignalRssiPkt
        elif op == GET_RSSI_INST:
            reply(st, 0xA0)  # -80 dBm: the model has no noise floor to speak of
        elif op == GET_DEVICE_ERRORS:
            reply(st, self.device_errors >> 8, self.device_errors & 0xFF)
        elif op == CLEAR_DEVICE_ERRORS:
            self.device_errors = 0
        elif op == SET_RXTX_FALLBACK_MODE:
            self.fallback_mode = {0x40: MODE_FS, 0x30: MODE_STDBY_XOSC}.get(args[0], MODE_STDBY_RC)
        elif op in (SET_TX_PARAMS, SET_PA_CONFIG, SET_REGULATOR_MODE, CALIBRATE, CALIBRATE_IMAGE, SET_DIO2_AS_RF_SWITCH,
                    SET_DIO3_AS_TCXO, SET_LORA_SYMB_NUM_TIMEOUT, SET_CAD_PARAMS, STOP_TIMER_ON_PREAMBLE, RESET_STATS,
                    SET_MODULATION_PARAMS, SET_PACKET_PARAMS):
            if op == CALIBRATE:
                self._busy_until = max(self._busy_until, now + (0.0035 if self.busy_time_s else 0.0))  # a few ms in the datasheet, assumed
        elif op in (GET_STATS,):
            reply(st, 0, 0, 0, 0, 0, 0, 0, 0)
        elif op in (SET_CAD, SET_RX_DUTY_CYCLE, SET_TX_CONTINUOUS_WAVE, SET_TX_INFINITE_PREAMBLE):
            self.cmd_status = CMD_PROCESSING_ERROR  # not modelled
        else:
            self.cmd_status = CMD_PROCESSING_ERROR  # invalid opcode
            self.device_errors |= 1 << 8
        # write commands answer with the status byte after the RFU byte
        if op in (SET_STANDBY, SET_FS, SET_TX, SET_RX, SET_PACKET_TYPE, SET_RF_FREQUENCY, SET_MODULATION_PARAMS, SET_PACKET_PARAMS,
                  SET_BUFFER_BASE_ADDRESS, SET_DIO_IRQ_PARAMS, CLEAR_IRQ_STATUS, WRITE_BUFFER, WRITE_REGISTER, SET_TX_PARAMS,
                  SET_PA_CONFIG, SET_REGULATOR_MODE, CALIBRATE, CALIBRATE_IMAGE, SET_DIO2_AS_RF_SWITCH, SET_DIO3_AS_TCXO,
                  SET_RXTX_FALLBACK_MODE, SET_LORA_SYMB_NUM_TIMEOUT, SET_CAD_PARAMS, STOP_TIMER_ON_PREAMBLE, CLEAR_DEVICE_ERRORS):
            for i in range(1, len(mosi)):
                out[i] = st
        return bytes(out)

    # --- radio state machine -------------------------------------------------------------------------------------------
    def _stop_rf(self):
        self.rx_timeout_at = self.rx_lock = self.tx_end = self.rx_since = None
        self.rx_continuous = False

    def _start_tx(self, now, timeout_raw):
        self._stop_rf()
        if self.packet_type != PACKET_TYPE_LORA or self.medium is None:
            self.cmd_status = CMD_PROCESSING_ERROR
            self.device_errors |= 1 << 9
            return
        payload = bytes(self.buffer[(self.tx_base + i) & 0xFF] for i in range(self.payload_len))
        toa = time_on_air_s(self.sf, self.bw_khz, self.cr, len(payload), self.preamble, self.header_type == 0, bool(self.crc_on))
        self._enter(MODE_TX, now)
        self.tx_start, self.tx_end = now, now + toa
        if timeout_raw and timeout_raw * 15.625e-6 < toa:
            self.tx_end = now + timeout_raw * 15.625e-6
            self._pending_timeout = True
        else:
            self._pending_timeout = False
            self.medium.transmit(self, now, toa, payload)

    def _start_rx(self, now, timeout_raw):
        self._stop_rf()
        if self.packet_type != PACKET_TYPE_LORA:
            self.cmd_status = CMD_PROCESSING_ERROR
            return
        self._enter(MODE_RX, now)
        self.rx_since = now
        self.rx_continuous = timeout_raw == 0xFFFFFF
        self.rx_timeout_at = None if timeout_raw in (0, 0xFFFFFF) else now + timeout_raw * 15.625e-6

    def deliver(self, packet, lock_time, end_time):
        """Called by the medium: a packet is on the air for this radio. Only radios already listening lock on."""
        if self.mode == MODE_RX and self.rx_lock is None and self.rx_since is not None and self.rx_since <= packet["start"]:
            self.rx_lock = (lock_time, end_time, packet)
            self.rx_timeout_at = None if self.rx_timeout_at is None else max(self.rx_timeout_at, lock_time)

    def tick(self, now):
        """Advance the chip's timers to `now`: end of TX, preamble/header lock, end of RX, RX timeout."""
        if self.mode == MODE_TX and self.tx_end is not None and now >= self.tx_end:
            self.packets_sent += 1
            self._raise_irq(IRQ_TIMEOUT if getattr(self, "_pending_timeout", False) else IRQ_TX_DONE)
            self.cmd_status = CMD_TX_DONE
            self.mode, self.tx_end = self.fallback_mode, None
        if self.mode == MODE_RX:
            if self.rx_lock is not None:
                lock_time, end_time, packet = self.rx_lock
                if lock_time is not None and now >= lock_time:
                    self._raise_irq(IRQ_PREAMBLE | (IRQ_HEADER_VALID if packet["explicit"] else 0))
                    self.rx_lock = (None, end_time, packet)
                if now >= end_time:
                    self._finish_rx(packet)
            elif self.rx_timeout_at is not None and now >= self.rx_timeout_at:
                self._raise_irq(IRQ_TIMEOUT)
                self.mode, self.rx_timeout_at, self.rx_since = self.fallback_mode, None, None

    def _finish_rx(self, packet):
        payload = packet["payload"]
        crc_bad = packet["crc_error"]
        for i, b in enumerate(payload):
            self.buffer[(self.rx_base + i) & 0xFF] = b
        self.rx_len, self.rx_ptr = len(payload), self.rx_base
        self.rssi_pkt = int(round(-packet["rssi_dbm"] * 2)) & 0xFF
        self.snr_pkt = int(round(packet["snr_db"] * 4))
        self.packets_received += 1
        self.crc_errors += 1 if crc_bad else 0
        self._raise_irq(IRQ_RX_DONE | (IRQ_CRC_ERR if crc_bad else 0))
        self.cmd_status = CMD_DATA_AVAILABLE
        self.rx_lock = None
        if self.rx_continuous:
            self.rx_since = packet["end"]   # keeps listening for the next packet
        else:
            self.mode, self.rx_since, self.rx_timeout_at = self.fallback_mode, None, None


class LoraMedium:
    """The air between radios. Every radio attached hears every transmission that matches its settings."""

    def __init__(self, rssi_dbm=-80.0, snr_db=7.5, drop_rate=0.0, crc_error_rate=0.0, seed=1):
        self.radios = []
        self.rssi_dbm, self.snr_db = rssi_dbm, snr_db
        self.drop_rate, self.crc_error_rate = drop_rate, crc_error_rate
        self.rng = random.Random(seed)
        self.on_air = []      # (start, end, freq, sf, bw) of transmissions, to detect collisions
        self.transmissions = 0
        self.collisions = 0

    def attach(self, radio):
        radio.medium = self
        self.radios.append(radio)
        return radio

    def transmit(self, sender, now, toa, payload):
        self.transmissions += 1
        end = now + toa
        t_sym = (1 << sender.sf) / (sender.bw_khz * 1000.0)
        lock_time = now + (sender.preamble + 4.25) * t_sym
        self.on_air = [t for t in self.on_air if t["end"] > now - 1.0]
        overlapping = [t for t in self.on_air if t["start"] < end and now < t["end"] and t["freq"] == sender.rf_freq_raw
                       and t["sf"] == sender.sf and t["bw"] == sender.bw_code]
        collided = bool(overlapping)
        mine = {"start": now, "end": end, "freq": sender.rf_freq_raw, "sf": sender.sf, "bw": sender.bw_code, "packets": []}
        self.on_air.append(mine)
        if collided:
            self.collisions += 1
            for t in overlapping:                  # packets already on the air are spoilt too
                for earlier in t["packets"]:
                    earlier["crc_error"] = earlier["crc_error"] or bool(sender.crc_on)
        for rx in self.radios:
            if rx is sender or rx.packet_type != PACKET_TYPE_LORA:
                continue
            if (abs(rx.rf_freq_raw - sender.rf_freq_raw) * PLL_STEP_HZ > sender.bw_khz * 250.0 or rx.sf != sender.sf
                    or rx.bw_code != sender.bw_code or rx.sync_word != sender.sync_word or rx.invert_iq != sender.invert_iq):
                continue
            if self.rng.random() < self.drop_rate:
                continue
            body = bytearray(payload)
            crc_error = collided or (self.rng.random() < self.crc_error_rate)
            if crc_error and body:
                body[self.rng.randrange(len(body))] ^= 0x01
            packet = {"start": now, "end": end, "payload": bytes(body), "crc_error": crc_error and bool(sender.crc_on),
                      "rssi_dbm": self.rssi_dbm, "snr_db": self.snr_db, "explicit": sender.header_type == 0}
            mine["packets"].append(packet)
            rx.deliver(packet, lock_time, end)


# --- a small helper that speaks to the chip the way a driver does (used by the self-test) ------------------------------------------
class Driver:
    def __init__(self, radio):
        self.radio, self.now = radio, 0.0

    def cmd(self, *mosi):
        while self.radio.busy(self.now):
            self.now += 0.00005   # a real driver waits for BUSY to go low
        return self.radio.transfer(bytes(mosi), self.now)

    def configure_lora(self, freq_hz=915_000_000, sf=8, bw_code=0x06, cr=1, preamble=12, explicit=True, crc=True, sync=0x3444):
        self.cmd(SET_STANDBY, 0)
        self.cmd(SET_PACKET_TYPE, PACKET_TYPE_LORA)
        self.cmd(SET_RF_FREQUENCY, *round(freq_hz / PLL_STEP_HZ).to_bytes(4, "big"))
        self.cmd(SET_MODULATION_PARAMS, sf, bw_code, cr, 0)
        self.cmd(SET_PACKET_PARAMS, preamble >> 8, preamble & 0xFF, 0 if explicit else 1, 255, 1 if crc else 0, 0)
        self.cmd(SET_BUFFER_BASE_ADDRESS, 0, 0)
        self.cmd(WRITE_REGISTER, REG_SYNC_WORD_MSB >> 8, REG_SYNC_WORD_MSB & 0xFF, sync >> 8, sync & 0xFF)
        self.cmd(SET_DIO_IRQ_PARAMS, 0x03, 0xFF, 0x00, 0x43, 0, 0, 0, 0)   # TxDone, RxDone, CrcErr, Timeout etc. on DIO1: mask 0x0243
        self.radio.dio1_mask = 0x0243

    def send(self, payload):
        self.cmd(SET_PACKET_PARAMS, 0, 12, 0, len(payload), 1, 0)
        self.cmd(WRITE_BUFFER, 0, *payload)
        self.cmd(SET_TX, 0, 0, 0)

    def listen(self, timeout_raw=0xFFFFFF):
        self.cmd(SET_RX, *timeout_raw.to_bytes(3, "big"))

    def irq(self):
        r = self.cmd(GET_IRQ_STATUS, 0, 0, 0)
        return (r[2] << 8) | r[3]

    def clear_irq(self, bits=0xFFFF):
        self.cmd(CLEAR_IRQ_STATUS, bits >> 8, bits & 0xFF)

    def read_packet(self):
        r = self.cmd(GET_RX_BUFFER_STATUS, 0, 0, 0)
        length, ptr = r[2], r[3]
        data = self.cmd(READ_BUFFER, ptr, 0, *([0] * length))
        stat = self.cmd(GET_PACKET_STATUS, 0, 0, 0, 0)
        return bytes(data[3:]), -stat[2] / 2.0, (stat[3] if stat[3] < 128 else stat[3] - 256) / 4.0

    def advance_to(self, t):
        self.now = max(self.now, t)
        self.radio.tick(self.now)


if __name__ == "__main__":
    # ---- self-test -------------------------------------------------------------------------------------------------------
    # time on air against values worked out by hand from the formula: SF8, BW 500 kHz, CR 4/5, 12-symbol preamble, explicit
    # header, CRC, 255 bytes -> 8 + ceil((2040 - 32 + 28 + 16) / 32) * 5 = 8 + 65 * 5 = 333 payload symbols; (12 + 4.25 + 333) * 0.512 ms
    toa = time_on_air_s(8, 500.0, 1, 255, 12, True, True)
    print(f"time on air, 255 bytes, SF8 / 500 kHz / CR4/5: {toa * 1000:.1f} ms  (-> {255 / toa:.0f} bytes/s raw)")
    assert abs(toa - (12 + 4.25 + 333) * 0.000512) < 1e-9

    # status byte, frequency step
    air = LoraMedium()
    tx, rx = Sx1262("car"), Sx1262("base")
    air.attach(tx), air.attach(rx)
    a, b = Driver(tx), Driver(rx)
    assert a.cmd(GET_STATUS, 0)[1] == (MODE_STDBY_RC << 4)
    a.configure_lora(), b.configure_lora()
    assert abs(tx.rf_freq_hz - 915_000_000) < PLL_STEP_HZ and tx.sync_word == 0x3444 and tx.bw_khz == 500.0 and tx.sf == 8

    # one packet car -> base
    payload = bytes(range(200))
    b.listen()
    a.now = b.now = 0.01
    a.send(payload)
    assert a.cmd(GET_STATUS, 0)[1] >> 4 & 7 == MODE_TX
    end = a.now + time_on_air_s(8, 500.0, 1, len(payload), 12)
    b.advance_to(end - 0.02)
    assert not rx.dio1 and b.irq() & IRQ_RX_DONE == 0       # still in the air
    a.advance_to(end + 0.001), b.advance_to(end + 0.001)
    assert tx.dio1 and a.irq() & IRQ_TX_DONE and rx.dio1 and b.irq() & IRQ_RX_DONE
    data, rssi, snr = b.read_packet()
    print(f"base received {len(data)} bytes, RSSI {rssi:.1f} dBm, SNR {snr:.2f} dB, IRQ={b.irq():#06x}")
    assert data == payload and rssi == -80.0 and snr == 7.5
    b.clear_irq()
    assert not rx.dio1 and b.irq() == 0
    assert tx.mode == MODE_STDBY_RC and rx.mode == MODE_RX  # TX falls back to STDBY_RC, continuous RX keeps listening

    # a receiver that was not yet listening misses the packet; a different sync word or spreading factor never hears it
    late, other = air.attach(Sx1262("late")), air.attach(Sx1262("other"))
    dl, do = Driver(late), Driver(other)
    dl.configure_lora(), do.configure_lora(sf=9)
    do.listen()
    a.now = 5.0
    a.send(b"hello")
    dl.now = a.now + 0.001
    dl.listen()
    for d in (a, b, dl, do):
        d.advance_to(6.0)
    assert dl.irq() == 0 and do.irq() == 0 and b.irq() & IRQ_RX_DONE

    # ack going back: half duplex, the base answers after receiving (single receive falls back to STDBY_RC)
    b.clear_irq(), a.clear_irq()
    a.listen(0x000100)                                        # the car waits for the answer, 256 * 15.625 us = 4 ms
    b.send(bytes([0x93, 0x54, 0xFF]))                         # base sends an ack-like frame (0x9354 is the telemetry protocol id)
    b.advance_to(b.now + 0.1), a.advance_to(b.now)
    ack, _, _ = a.read_packet()
    assert ack == bytes([0x93, 0x54, 0xFF])

    # RX timeout: nobody sends, the chip raises Timeout and goes back to STDBY_RC
    a.clear_irq()
    a.now = 10.0
    a.listen(0x000100)
    a.advance_to(10.01)
    assert a.irq() & IRQ_TIMEOUT and tx.mode == MODE_STDBY_RC

    # lossy link: about half of the packets are dropped, some get CRC errors; the numbers are reproducible (seeded)
    lossy = LoraMedium(drop_rate=0.3, crc_error_rate=0.2, seed=7)
    s, r = lossy.attach(Sx1262("s")), lossy.attach(Sx1262("r"))
    ds, dr = Driver(s), Driver(r)
    ds.configure_lora(), dr.configure_lora()
    dr.listen()
    got = bad = 0
    t = 20.0
    for i in range(200):
        t += 0.5
        ds.now = dr.now = t
        ds.send(bytes([i]) * 20)
        ds.advance_to(t + 0.2), dr.advance_to(t + 0.2)
        flags = dr.irq()
        if flags & IRQ_RX_DONE:
            got += 1
            bad += 1 if flags & IRQ_CRC_ERR else 0
            dr.clear_irq()
        ds.clear_irq()
    print(f"lossy link: {got}/200 packets arrived, {bad} of them with CRC errors")
    assert 100 < got < 160 and 0 < bad < 60

    # collision: two senders on the same channel at the same time -> receiver sees a CRC error
    air2 = LoraMedium()
    x, y, z = (air2.attach(Sx1262(n)) for n in "xyz")
    dx, dy, dz = Driver(x), Driver(y), Driver(z)
    for d in (dx, dy, dz):
        d.configure_lora()
    dz.listen()
    dx.now = dy.now = dz.now = 1.0
    dx.send(b"A" * 50), dy.send(b"B" * 50)
    for d in (dx, dy, dz):
        d.advance_to(2.0)
    assert dz.irq() & IRQ_CRC_ERR and air2.collisions == 1

    # what RadioLib does first: the version string must start with "SX1261" (what its SX1262 class expects), and byte 1 of every answer must be a non-zero status
    probe = Sx1262("probe")
    version = probe.transfer(bytes([READ_REGISTER, 0x03, 0x20, 0] + [0] * 16), 0.0)
    assert version[4:10] == b"SX1261" and version[1] not in (0x00, 0xFF)
    for op_bytes in ([GET_STATUS, 0], [SET_STANDBY, 0], [GET_IRQ_STATUS, 0, 0, 0], [READ_BUFFER, 0, 0, 0, 0], [GET_RX_BUFFER_STATUS, 0, 0, 0]):
        assert probe.transfer(bytes(op_bytes), 0.0)[1] not in (0x00, 0xFF), op_bytes
    quiet = Sx1262("quiet", busy_time_s=0.0)
    quiet.transfer(bytes([SET_STANDBY, 0]), 0.0)
    assert not quiet.busy(0.0) and Sx1262("slow").busy(0.0) is False

    # an unknown opcode is reported in the status byte
    dd = Driver(Sx1262("bad"))
    dd.cmd(0xEE, 0)
    assert dd.radio._status() >> 1 & 7 == CMD_PROCESSING_ERROR
    # after NRST everything is back to the defaults
    tx.reset(30.0)
    assert tx.packet_type == PACKET_TYPE_GFSK and tx.sync_word == 0x1424
    print("self-test OK")
