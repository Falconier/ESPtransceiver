"""Reads the beacon's frequency and strength with a tinySA Ultra over USB. It only receives.

  python scripts/tinysa_beacon.py [PORT] [--freq 2304.3507] [--span 100] [--count N] [--csv FILE]

PORT is found by itself (USB ID 0483:5740, or 1781:0A44 with newer firmware) unless given. The tinySA has one serial connection: disconnect tinySA-App first.

Each reading takes two sweeps, about 3 s: a wide one (--span kHz around --freq MHz) finds the strongest signal, and a narrow one
(4 kHz, 200 Hz resolution bandwidth) around it gives the position, by a parabola through the top three points, and the level. A signal
less than 10 dB above the wide sweep's median counts as not heard. In CW the beacon's carrier jumps 12 kHz while the key is up
(BEACON_SPACE_HZ), so readings during the ID can land there; the steady carrier after the ID is the one to go by. A reading
whose carrier moved between the two sweeps (the narrow one finds it much weaker) is reported as such and not saved.

"off" is against --freq, by the tinySA's own reference, whose error is included. The level is at the tinySA's input.
Ctrl-C stops; the sweep range found at the start is put back, and the resolution bandwidth is set to automatic.
"""
import argparse
import sys
import time

import numpy as np
import serial
from serial.tools import list_ports

NARROW_HZ = 4e3
MOVED_DB = 6.0
MIN_SNR_DB = 10.0
USB_IDS = ((0x0483, 0x5740), (0x1781, 0x0A44))                     # before and since firmware v1.4-366 or so


class TinySA:
    def __init__(self, port=None):
        port = port or next((p.device for p in list_ports.comports() if (p.vid, p.pid) in USB_IDS), None)
        if not port:
            sys.exit("no tinySA found on USB")
        try:
            self.s = serial.Serial(port, 115200, timeout=0.2, write_timeout=2)
        except serial.SerialException as e:
            sys.exit(f"{port}: {e}\nIs tinySA-App connected? Only one program can use the tinySA at a time.")
        self.port = port
        self.ask("")

    def ask(self, cmd, timeout=5.0):
        """The reply to a shell command, without its echo and the prompt."""
        self.s.reset_input_buffer()
        self.s.write(cmd.encode() + b"\r")
        out, end = b"", time.time() + timeout
        while not out.endswith(b"ch> "):
            if time.time() > end:
                raise TimeoutError(f"tinySA: no answer to {cmd!r}")
            out += self.s.read(max(1, self.s.in_waiting))
        return out[:-4].decode("latin1").partition("\n")[2].strip()

    def scan(self, centre, span, points, rbw_khz):
        """(frequencies in Hz, levels in dBm) of one sweep."""
        self.ask(f"rbw {rbw_khz}")
        rows = [r.split() for r in self.ask(f"scan {centre - span / 2:.0f} {centre + span / 2:.0f} {points} 3", 60).splitlines()]
        a = np.array([(float(r[0]), float(r[1])) for r in rows if len(r) >= 2])
        if len(a) < 5:
            raise RuntimeError(f"tinySA: the sweep returned {len(a)} points")
        return a[:, 0], a[:, 1]


def peak(f, p):
    """Position (Hz) and level (dBm) of the strongest signal, by a parabola through its top three points."""
    i = int(np.clip(np.argmax(p), 1, len(p) - 2))
    a, b, c = p[i - 1:i + 2]
    bend = a - 2 * b + c
    d = float(np.clip(0.5 * (a - c) / bend, -0.5, 0.5)) if bend < 0 else 0.0
    return f[i] + d * (f[1] - f[0]), b - 0.25 * (a - c) * d


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", nargs="?")
    ap.add_argument("--freq", type=float, default=2304.3507, help="where the carrier belongs, MHz (dial + 700 Hz)")
    ap.add_argument("--span", type=float, default=150.0, help="width of the search, kHz")
    ap.add_argument("--count", type=int, default=0, help="stop after this many readings (0: until Ctrl-C)")
    ap.add_argument("--csv", help="also append the readings to this file")
    a = ap.parse_args()
    target, t = a.freq * 1e6, TinySA(a.port)
    before = t.ask("sweep").split()
    print(f"tinySA on {t.port}, firmware {t.ask('version').splitlines()[0]}")
    log = open(a.csv, "a", encoding="utf-8") if a.csv else None
    if log and log.tell() == 0:
        log.write("time,frequency_hz,off_hz,level_dbm,floor_dbm\n")
    n = 0
    try:
        while not a.count or n < a.count:
            n += 1
            f, p = t.scan(target, a.span * 1e3, max(51, round(a.span) + 1), 3)
            floor = float(np.median(p))
            now = time.strftime("%H:%M:%S")
            if p.max() - floor < MIN_SNR_DB:
                print(f"{now}  not heard (strongest {p.max():.1f} dBm, floor {floor:.1f} dBm)", flush=True)
                continue
            hz, dbm = peak(*t.scan(peak(f, p)[0], NARROW_HZ, 41, 0.2))
            if dbm < p.max() - MOVED_DB:
                print(f"{now}  carrier moved during the reading (the ID being keyed?)", flush=True)
                continue
            print(f"{now}  {hz / 1e6:.6f} MHz  {hz - target:+7.0f} Hz off  {dbm:6.1f} dBm  ({dbm - floor:.0f} dB over the wide sweep's floor)",
                  flush=True)
            if log:
                log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')},{hz:.0f},{hz - target:.0f},{dbm:.1f},{floor:.1f}\n")
                log.flush()
    except KeyboardInterrupt:
        pass
    finally:
        t.ask("rbw auto")
        if len(before) >= 2 and before[0].isdigit():
            t.ask(f"sweep {before[0]} {before[1]}")
        t.ask("resume")
        t.s.close()


if __name__ == "__main__":
    main()
