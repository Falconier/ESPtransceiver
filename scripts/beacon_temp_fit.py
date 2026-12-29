"""Fits the beacon's temperature correction to recordings of scripts/beacon_temp.py and prints the settings for beacon.c.

  python scripts/beacon_temp_fit.py REC.csv [REC.csv ...] [--score REC.csv ...]

The model is the firmware's: the crystal starts at the chip's first reading and then follows (chip temperature - ABOVE) in two parts with
the time constants LAG1 and LAG2; its error is a cubic in its temperature. Carriers heard in the first seconds are left out: they
are not the beacon's own (after a reset over USB the chip keeps sending the last one until the radio is set up again). --score: recordings that are only scored, not fitted.
Readings taken in the gap between usable LOs, or while the LO changed (REC.csv.lo), are left out too: the carrier is then not where the
correction asks for, so it does not show the crystal's error. Firmware from before those changes stayed off longer, to the end of its
30 s period: do not fit such a start (captures/beacon_temp_cold_20261228.csv).
"""
import csv
import os
import sys

import numpy as np
from scipy.optimize import least_squares

TARGET = 2304.3507e6
GAP_PPB = (-11900, -9000)                                        # corrections that put the beacon's carrier in the gap of usable LOs
CHANGE_S = 2.0                                                   # readings this near a change of the LO are not used
RADIO_ON_S = 7.0                                                 # carriers heard before this (hold-off, radio set-up) are not used


def load(path):
    rows = np.array([[float(x) for x in r] for r in list(csv.reader(open(path)))[1:]])
    temps = np.array([[float(x) for x in r] for r in list(csv.reader(open(path + ".temps")))[1:]])
    rows = rows[(rows[:, 0] > RADIO_ON_S) & ((rows[:, 5] < GAP_PPB[0]) | (rows[:, 5] > GAP_PPB[1]))]
    if os.path.exists(path + ".lo"):                             # recordings from before the beacon reported its changes have none
        for change in list(csv.reader(open(path + ".lo")))[1:]:
            rows = rows[np.abs(rows[:, 0] - float(change[0])) > CHANGE_S]
    error_ppb = rows[:, 1] / TARGET * 1e9 + rows[:, 5]
    # what a reading's neighbours say, to leave out the ones taken while the ID was being keyed
    med = np.array([np.median(error_ppb[max(0, i - 3):i + 4]) for i in range(len(rows))])
    keep = np.zeros(len(rows), bool)
    if len(rows) > 1:                                            # the drift from one reading to the next, by time: some rows are left out above
        drift = np.gradient(med, rows[:, 0]) * np.median(np.diff(rows[:, 0]))
        keep = np.abs(error_ppb - med) < 60 + 0.5 * np.abs(drift)
    if keep.sum() < 3:
        print(f"{path}: skipped, only {keep.sum()} usable readings", flush=True)
        return None
    return dict(path=path, t=rows[keep, 0], e=error_ppb[keep], tt=temps[:, 0], chip=temps[:, 1], crystal=temps[:, 2], dropped=int((~keep).sum()))


def crystal(rec, above, lag1, lag2, share):
    """The crystal's temperature at every report."""
    a = b = rec["crystal"][0]   # the firmware's first reading, taken before the first report
    out = [a]
    for i in range(1, len(rec["tt"])):
        dt = rec["tt"][i] - rec["tt"][i - 1]
        to = rec["chip"][i] - above
        a += (to - a) * min(1, dt / lag1)
        b += (to - b) * min(1, dt / lag2)
        out.append(share * a + (1 - share) * b)
    return np.array(out)


def at_readings(rec, p):
    return np.interp(rec["t"], rec["tt"], crystal(rec, *p))


def design(x):
    x = (x - 40) / 10
    return np.stack([np.ones_like(x), x, x ** 2, x ** 3], 1)


def solve(recs, p):
    """The best curve for these lags, every recording weighing the same; a weak pull keeps the cubic term small."""
    A, y = [], []
    for r in recs:
        w = 1 / np.sqrt(len(r["t"]))
        A.append(design(at_readings(r, p)) * w)
        y.append(r["e"] * w)
    A.append(np.diag([0, 0, 0.01, 0.05]))
    y.append(np.zeros(4))
    A, y = np.concatenate(A), np.concatenate(y)
    c = np.linalg.lstsq(A, y, rcond=None)[0]
    return c, A @ c - y


def main():
    args = sys.argv[1:]
    k = args.index("--score") if "--score" in args else len(args)
    recs, held = ([r for r in map(load, paths) if r] for paths in (args[:k], args[k + 1:]))
    if not recs:
        sys.exit("nothing to fit")
    lo, hi = [0, 5, 60, 0.0], [20, 60, 900, 1.0]
    best = min((least_squares(lambda p: solve(recs, p)[1], p0, bounds=(lo, hi), x_scale=[5, 20, 200, 0.5])
                for p0 in ([3, 10, 120, .3], [8, 30, 200, .5], [2, 50, 400, .7], [10, 15, 600, .5])), key=lambda r: r.cost)
    p = best.x
    c, _ = solve(recs, p)
    print("above %.2f C, lags %.0f s and %.0f s, share %.2f" % tuple(p))
    for r in recs + held:
        x = at_readings(r, p)
        off = (r["e"] - design(x) @ c) * TARGET / 1e9
        print(f"{r['path']}{' (only scored)' if r in held else ''}: crystal {x.min():.1f}-{x.max():.1f} C, {len(x)} readings, "
              f"{r['dropped']} left out; error left: median {np.median(np.abs(off)):.0f} Hz, worst {np.abs(off).max():.0f} Hz")
        for a, b in ((0, 15), (15, 30), (30, 60), (60, 120), (120, 240), (240, 1e9)):
            m = (r["t"] >= a) & (r["t"] < b)
            if m.any():
                print(f"   {a:3.0f} s on: {np.median(r['e'][m]) * TARGET / 1e12:+7.2f} kHz raw, {np.median(off[m]):+5.0f} Hz left")
    every = np.concatenate([crystal(r, *p) for r in recs])
    print("\n#define BEACON_TEMP_C0 (%d)\n#define BEACON_TEMP_C1 (%d)\n#define BEACON_TEMP_C2 (%d)\n#define BEACON_TEMP_C3 (%d)"
          % (round(c[0]), round(c[1] / 10), round(c[2] / 100 * 1e3), round(c[3] / 1000 * 1e6)))
    print(f"#define BEACON_TEMP_MIN_C {int(np.floor(every.min()))}\n#define BEACON_TEMP_MAX_C {int(np.ceil(every.max()))}")
    print("#define BEACON_CHIP_ABOVE_MC %d\n#define BEACON_LAG1_S %d\n#define BEACON_LAG2_S %d\n#define BEACON_LAG_SHARE %d"
          % (round(p[0] * 1000), round(p[1]), round(p[2]), round(p[3] * 100)))


if __name__ == "__main__":
    main()
