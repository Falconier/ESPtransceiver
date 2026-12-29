"""Records the beacon's temperature report and its frequency on the tinySA, for the beacon's temperature correction.

  python scripts/beacon_temp.py BEACON_PORT OUT.csv SECONDS [--load IMAGE]

The beacon reports, once a second over USB: chip temperature, crystal temperature (its own estimate) and the crystal error it
corrects for. Every tinySA reading (about 3 s) becomes one row; the crystal's real error is the reading's offset plus the error corrected
for, whatever the beacon was correcting at the time. --load first loads an image into the beacon's RAM (the flash is not
touched), so that the recording holds its start. Readings of the ID's spaces (12 kHz off and weak) are left out.
A file OUT.csv.temps holds every report, OUT.csv.lo every change of the LO within a period (seconds, new LO in kHz, carrier off in us). scripts/beacon_temp_fit.py turns the recordings into the settings of beacon.c.
"""
import argparse
import csv
import sys
import threading
import time

import serial

sys.path.insert(0, "scripts")
import tinysa_beacon as tb                                       # noqa: E402

TARGET = 2304.3507e6
STRONG_DBM = -60.0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port")
    ap.add_argument("out")
    ap.add_argument("seconds", type=float)
    ap.add_argument("--load")
    a = ap.parse_args()
    sa = tb.TinySA()
    sweep = sa.ask("sweep").split()
    if a.load:
        from espdr import board
        board.load_ram(board.TX, native=True, image=a.load, port=a.port, log=lambda m: None)
    t0 = time.monotonic()
    temps, changes, stop = [], [], threading.Event()

    def reports():
        ser = None
        while not stop.is_set():
            try:
                if ser is None:
                    ser = serial.Serial()
                    ser.port, ser.baudrate, ser.timeout = a.port, 115200, 0.5
                    ser.dtr = ser.rts = False                    # neither line may change: that would reset the chip
                    ser.open()
                line = ser.readline().decode("ascii", "replace").split()
                if len(line) == 4 and line[0] == "T":
                    temps.append((time.monotonic() - t0, int(line[1]) / 1000, int(line[2]) / 1000, int(line[3])))
                elif len(line) == 3 and line[0] == "L":
                    changes.append((round(time.monotonic() - t0, 1), int(line[1]), int(line[2])))
                    print("%.1f s: new LO %d kHz, carrier off for %d us" % changes[-1], flush=True)
            except (serial.SerialException, ValueError):
                ser = None
                time.sleep(0.2)
        if ser:
            ser.close()

    th = threading.Thread(target=reports, daemon=True)
    th.start()
    f = open(a.out, "w", newline="", encoding="utf-8")
    w = csv.writer(f)
    w.writerow(["seconds", "off_hz", "dbm", "chip_c", "crystal_c", "corrected_ppb"])
    n = 0
    try:
        while time.monotonic() - t0 < a.seconds:
            try:
                near = tb.peak(*sa.scan(TARGET, 50e3, 51, 3))[0]
                s = time.monotonic()
                hz, dbm = tb.peak(*sa.scan(near, tb.NARROW_HZ, 41, 0.2))
                t = (s + time.monotonic()) / 2 - t0
            except Exception as e:                               # noqa: BLE001 - a lost reading must not end the run
                print(f"tinySA: {e}", flush=True)
                continue
            if dbm < STRONG_DBM or not temps or abs(temps[-1][0] - t) > 4:
                continue
            _, chip, crystal, ppb = min(temps, key=lambda x: abs(x[0] - t))
            row = [round(t, 1), round(hz - TARGET), round(dbm, 1), chip, crystal, ppb]
            w.writerow(row)
            f.flush()
            if n % 10 == 0 or a.seconds <= 60:
                print(*row, flush=True)
            n += 1
    finally:
        stop.set()
        th.join(3)
        with open(a.out + ".temps", "w", newline="", encoding="utf-8") as g:
            csv.writer(g).writerows([["seconds", "chip_c", "crystal_c", "corrected_ppb"]] + [[round(x[0], 1), *x[1:]] for x in temps])
        with open(a.out + ".lo", "w", newline="", encoding="utf-8") as g:
            csv.writer(g).writerows([["seconds", "lo_khz", "off_us"]] + changes)
        for cmd in ("rbw auto", f"sweep {sweep[0]} {sweep[1]} {sweep[2] if len(sweep) > 2 else ''}", "resume"):
            sa.ask(cmd)
    print(f"{n} readings, {len(temps)} reports")


if __name__ == "__main__":
    main()
