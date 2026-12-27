"""Per-board power calibration: which gain code gives the --power asked for, in dB against the board's strongest setting.

espdr.txmodes has one curve of level against gain code; boards differ from it by up to 2.7 dB at the weak end. A board's own
curve, power-models/<chip MAC with dashes>.json, holds a and b of level = a*n + b*n^2 dB at n codes above 64 (the strongest), from
recordings of scripts/power_series.py:

  python power_tx.py RUN.json [RUN2.json ...]     (fits and saves the curve of the board in these runs)

It says nothing about the output power in dBm. A board without a curve keeps the built-in one.
"""
import json
import os
import sys

import numpy as np
from espdr import txmodes

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "power-models")
CODES = np.arange(txmodes.GAIN_STRONGEST, txmodes.GAIN_WEAKEST + 1)


def model_path(mac):
    return os.path.join(MODEL_DIR, mac.replace(":", "-").upper() + ".json")


def level_db(p, codes=CODES):
    n = np.asarray(codes, float) - txmodes.GAIN_STRONGEST
    return p["a"] * n + p["b"] * n ** 2


def setting(mac, power_db):
    """(power setting for espdr.txmodes that gives the gain code wanted, the level that code really has); both in dB."""
    path = model_path(mac) if mac else ""
    if not os.path.exists(path):
        return power_db, power_db
    with open(path) as f:
        db = level_db(json.load(f))
    code = int(CODES[np.argmin(np.abs(db - power_db))])
    want = float(txmodes.db_of_code(code) - txmodes.db_of_code(txmodes.GAIN_STRONGEST))
    return max(-txmodes.RANGE_DB, min(0.0, want)), float(db[code - CODES[0]])


def main():
    runs = [json.load(open(p)) for p in sys.argv[1:]]
    macs = {r["mac"] for r in runs}
    if len(macs) != 1:
        sys.exit(__doc__ if not runs else "the runs are of different boards")
    x, y = [], []
    for c in runs[0]["relative_db"]:                             # the median of all passes: a fade can spoil one
        v = [z for r in runs for z in r["relative_db"][c] if z is not None and np.isfinite(z)]
        if v:
            x.append(int(c) - txmodes.GAIN_STRONGEST)
            y.append(np.median(v))
    x, y = np.array(x, float), np.array(y)
    a, b = np.linalg.lstsq(np.c_[x, x ** 2], y, rcond=None)[0]
    p = dict(a=round(float(a), 5), b=round(float(b), 7))
    if (np.diff(level_db(p)) >= 0).any():
        sys.exit(f"the fitted curve is not monotonic: {p}")
    e = y - (a * x + b * x ** 2)
    os.makedirs(MODEL_DIR, exist_ok=True)
    mac = macs.pop()
    with open(model_path(mac), "w") as f:
        json.dump(p, f, indent=1)
    print(f"{mac}: weakest {level_db(p)[-1]:.1f} dB (built-in curve {-txmodes.RANGE_DB}), fit {e.std():.2f} dB rms, worst {abs(e).max():.1f} -> {os.path.relpath(model_path(mac))}")


if __name__ == "__main__":
    main()
