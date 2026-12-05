"""Host side of the emulated LoRa radios for QEMU ESP32 nodes (see lora_test/QemuLoraHal.h for the wire format).

Each QEMU node's UART2 (a TCP server on the given port) is one emulated SX1262 (sx1262_emulator.py). All radios share one
LoraMedium, so what one node transmits is heard by the others that are listening with matching settings.

Usage:
  python lora_relay.py 5011,5012 60                   # two nodes, run 60 s
  python lora_relay.py 5011,5012 60 --drop 0.3        # lose 30 % of the packets
"""
import argparse
import socket
import threading
import time

from sx1262_emulator import LoraMedium, Sx1262

SYNC = 0xA7
REQ_SPI, REQ_NRST, REQ_PINS = 0x01, 0x02, 0x03
EVT_DIO1 = 0x90

parser = argparse.ArgumentParser()
parser.add_argument("ports", help="comma separated TCP ports (QEMU UART2 servers), one emulated radio each")
parser.add_argument("seconds", type=float, help="how long to run")
parser.add_argument("--drop", type=float, default=0.0, help="fraction of packets lost in the air")
parser.add_argument("--crc-error", type=float, default=0.0, help="fraction of packets that arrive with a CRC error")
parser.add_argument("--rssi", type=float, default=-80.0, help="RSSI the receivers report (dBm)")
parser.add_argument("--snr", type=float, default=7.5, help="SNR the receivers report (dB)")
parser.add_argument("--quiet", action="store_true", help="only print the summary")
args = parser.parse_args()

medium = LoraMedium(rssi_dbm=args.rssi, snr_db=args.snr, drop_rate=args.drop, crc_error_rate=args.crc_error)
lock = threading.Lock()   # the radios and the medium are not thread safe
nodes = []                # dicts: radio, sock, last_dio1, counts


def frame(kind, payload):
    body = bytes([kind, len(payload) >> 8, len(payload) & 0xFF]) + bytes(payload)
    check = 0
    for b in body:
        check ^= b
    return bytes([SYNC]) + body + bytes([check])


def pins(radio, now):
    return (1 if radio.busy(now) else 0) | (2 if radio.dio1 else 0)


def send(node, kind, payload):
    try:
        node["sock"].sendall(frame(kind, payload))
    except OSError:
        pass


def connect(port):
    for _ in range(150):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=2)
            s.settimeout(None)
            return s
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"could not connect to port {port}")


def handle(node, kind, payload):
    radio, now = node["radio"], time.monotonic()
    with lock:
        if kind == REQ_SPI:
            miso = radio.transfer(payload, now)
            node["spi"] += 1
            if not args.quiet and node["spi"] <= 3:
                print(f"[{node['name']}] SPI {payload[:6].hex(' ')}{' ...' if len(payload) > 6 else ''} -> {miso[:6].hex(' ')}", flush=True)
            send(node, 0x81, miso + bytes([pins(radio, now)]))
        elif kind == REQ_NRST:
            if payload[0] == 0:
                radio.reset(now)
                node["resets"] += 1
            send(node, 0x82, bytes([pins(radio, now)]))
        elif kind == REQ_PINS:
            send(node, 0x83, bytes([pins(radio, now)]))
        node["last_dio1"] = radio.dio1


def pump(node):
    buf = bytearray()
    while True:
        try:
            data = node["sock"].recv(4096)
        except OSError:
            return
        if not data:
            return
        buf += data
        while True:
            while buf and buf[0] != SYNC:
                del buf[0]
            if len(buf) < 4 or len(buf) < 5 + ((buf[2] << 8) | buf[3]):
                break
            kind, length = buf[1], (buf[2] << 8) | buf[3]
            payload, check = bytes(buf[4:4 + length]), buf[4 + length]
            expect = kind ^ buf[2] ^ buf[3]
            for b in payload:
                expect ^= b
            del buf[:5 + length]
            if check == expect:
                handle(node, kind, payload)


def ticker():
    """Advance the chips' timers and tell the firmware when DIO1 changes (the chip raising an interrupt on its own)."""
    while True:
        time.sleep(0.002)
        now = time.monotonic()
        with lock:
            for node in nodes:
                node["radio"].tick(now)
                level = node["radio"].dio1
                if level != node["last_dio1"]:
                    node["last_dio1"] = level
                    node["events"] += 1
                    send(node, EVT_DIO1, bytes([pins(node["radio"], now)]))
                    if not args.quiet:
                        print(f"[{node['name']}] DIO1 -> {int(level)}", flush=True)


for i, p in enumerate(int(x) for x in args.ports.split(",")):
    radio = medium.attach(Sx1262(f"node{i}", busy_time_s=0.0))   # BUSY stays low: QEMU is not real time
    nodes.append({"name": f"node{i}", "radio": radio, "sock": connect(p), "last_dio1": False, "spi": 0, "events": 0, "resets": 0})
print(f"lora relay: connected to ports {args.ports}", flush=True)
for node in nodes:
    threading.Thread(target=pump, args=(node,), daemon=True).start()
threading.Thread(target=ticker, daemon=True).start()
time.sleep(args.seconds)
for node in nodes:
    r = node["radio"]
    print(f"lora relay: {node['name']}: {node['spi']} SPI transfers, {node['resets']} reset(s), {node['events']} DIO1 changes, "
          f"sent {r.packets_sent}, received {r.packets_received} ({r.crc_errors} with CRC errors)", flush=True)
print(f"lora relay: {medium.transmissions} transmission(s) on the air, {medium.collisions} collision(s)", flush=True)
