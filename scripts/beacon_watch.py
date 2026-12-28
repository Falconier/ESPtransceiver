"""Logs the beacon's frequency on the tinySA and on listening boards side by side: does the beacon drift, or the tinySA?

  python scripts/beacon_watch.py OUT.csv SECONDS [PORT ...]       (ports default to COM4 COM5; the boards only receive)

Every 10 s, one row: time, the tinySA's reading and level, then for each board where it hears the carrier (corrected by its "sa"
thermal model), its chip's temperature and the carrier's level over the floor. All frequencies are Hz off 2304.3507 MHz. The models were
measured against the tinySA, so a board and the tinySA agree as long as neither reference has moved since. The boards listen
10 kHz below the beacon, which keeps the carrier clear of their LO leakage. An empty field: nothing usable (the ID being keyed).
"""
import csv
import sys
import time

import numpy as np

sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track as dt                                         # noqa: E402
import tinysa_beacon as tb                                       # noqa: E402

TARGET, BELOW = 2304.3507e6, 10e3
STEP_S, TEMP_S = 10.0, 30.0
NEAR_HZ = 6e3                                                    # readings further off are the ID's spaces (12 kHz up)


def listen(port):
    s = dt.station(port)
    s.a.dial = s.dial_mhz = (TARGET - dt.TONE - BELOW) / 1e6
    s._temperature_due = lambda: time.monotonic() - s.rx_thermal.t > TEMP_S
    s.start()
    if not s.ready or s.rx_thermal is None:
        s.close()
        print(f"{port}: not listening: " + " / ".join(m[-200:] for m in s.log.queue), flush=True)
        return None
    s.tap = dt.Tap(s)
    s.temps = []
    read = s.tx_obj.session.chip_temperature
    s.tx_obj.session.chip_temperature = lambda: s.temps.append(read()) or s.temps[-1]
    return s


def main():
    out, seconds, ports = sys.argv[1], float(sys.argv[2]), sys.argv[3:] or ["COM4", "COM5"]
    ensure = dt.trx_board.board.ensure                           # use the firmware that runs already, if it answers
    dt.trx_board.board.ensure = lambda *a, **k: ensure(*a, **dict(k, load="auto"))
    sa = tb.TinySA()
    sweep = sa.ask("sweep").split()
    boards = {p: s for p in ports if (s := listen(p))}
    f = open(out, "w", newline="", encoding="utf-8")
    w = csv.writer(f)
    w.writerow(["time", "sa_hz", "sa_dbm"] + [f"{p}_{x}" for p in boards for x in ("hz", "chip_c", "db")])
    end, n = time.monotonic() + seconds, 0
    try:
        while time.monotonic() < end:
            t0 = time.monotonic()
            heard = {p: [] for p in boards}
            hz = dbm = None
            try:
                hz, dbm = tb.peak(*sa.scan(TARGET, 16e3, 81, 1))
                hz, dbm = tb.peak(*sa.scan(hz, tb.NARROW_HZ, 41, 0.2))
                hz -= TARGET
                if dbm < -60 or abs(hz) > NEAR_HZ:
                    hz = None
            except Exception as e:                               # noqa: BLE001 - a lost reading must not end the run
                print(f"tinySA: {e}", flush=True)
                hz = None
            while time.monotonic() - t0 < STEP_S - 0.3:
                for p, s in boards.items():
                    off, level = s.tap.measure()
                    if off is not None and abs(off - BELOW) < NEAR_HZ:
                        heard[p].append((off - BELOW, level))
                time.sleep(0.3)
            row = [time.strftime("%Y-%m-%dT%H:%M:%S"), "" if hz is None else round(hz), "" if hz is None else round(dbm, 1)]
            for p, s in boards.items():
                m = np.median(heard[p], axis=0) if len(heard[p]) >= 3 else None
                row += ["" if m is None else round(m[0]), round(s.temps[-1], 1) if s.temps else "", "" if m is None else round(m[1])]
            w.writerow(row)
            f.flush()
            if n % 6 == 0 or seconds < 120:
                print(*row, flush=True)
            n += 1
    finally:
        for p, s in boards.items():
            for m in list(s.log.queue)[-3:]:
                print(f"{p}: {m[-200:]}", flush=True)
            s.close()
        for cmd in ("rbw auto", f"sweep {sweep[0]} {sweep[1]} {sweep[2] if len(sweep) > 2 else ''}", "resume"):
            sa.ask(cmd)


if __name__ == "__main__":
    main()
