"""Fit each board's crystal and warm-up from a recording with a tinySA as the reference (scripts/thermal_series.py ... --sa).

  python scripts/thermal_sa_fit.py SERIES.json [SERIES2.json ...] [--save]     (--save writes thermal-models/<MAC>.json)

A file of single readings ("spots": see captures/thermal/spots_sa_*.json) can be given too: cool starts, short.

The tinySA hears every carrier, so each board stands on its own; no difference between two warming boards has to be untangled:
    sending:    tinySA reading = S(crystal temperature t seconds after key-on)
    listening:  tinySA reading - the listener's reading = S(its chip temperature)
S is one curve per board, the crystal's error in Hz at 2394.25 MHz: s0 + s1*x + s2*x^2 + s3*x^3 at x degrees from 40 C. Sending, the
crystal goes from the start temperature towards t_inf in two steps (share w with tau1, the rest with tau2), plus a fast
switch-on term. (thermal_tx, kind "sa".) Everything is relative to the tinySA's own reference.

Prints, per over, how far the carrier moved, and how far it would move and lie off with the correction: fitted, and with that
over left out of the fit.
"""
import json
import os
import sys

import numpy as np
from scipy.ndimage import median_filter
from scipy.optimize import least_squares

sys.path.insert(0, ".")
import thermal_tx                                                # noqa: E402

CARRIER = 2394.25e6
NAMES = thermal_tx.SA
START = dict(s0=-30000, s1=-300, s2=0, s3=0, t_inf=54, w=0.4, tau1=15, tau2=120, fast_hz=-150, fast_tau=2)
LOW = dict(s0=-90000, s1=-2000, s2=-60, s3=-1.5, t_inf=40, w=0, tau1=4, tau2=50, fast_hz=-1500, fast_tau=0.3)
HIGH = dict(s0=90000, s1=2000, s2=60, s3=1.5, t_inf=75, w=1, tau1=120, tau2=900, fast_hz=1500, fast_tau=4)


def load(files):
    data = {}
    for path in files:
        r = json.load(open(path))
        for mac, spots in r.get("spots", {}).items():
            for o in spots:
                if o.get("skip"):
                    continue
                a = np.array(o["readings"], float)
                data.setdefault(mac, dict(name=mac, tx=[], rx=[]))["tx"].append(
                    dict(name=f"spot from {o['start_c']:.1f} C", Ts=o["start_c"], t=a[:, 0], f=a[:, 1], corrected=False))
        if "spots" in r:
            continue
        temps = {b: np.array([[t, c] for t, n, c in r["temps"] if n == b]) for b in "AB"}
        sa = np.array(r["sa"])
        for i, o in enumerate(r["overs"]):
            tx, rx = o["sender"], "B" if o["sender"] == "A" else "A"
            s = sa[(sa[:, 0] >= o["t_on"] + 0.5) & (sa[:, 0] <= o["t_off"])]
            s = s[np.abs(s[:, 1] - median_filter(s[:, 1], size=9, mode="reflect")) < 300]
            f = s[:, 1]
            if o.get("model"):                                   # sent with a correction: add it back
                f = f - thermal_tx.correction(o["model"], o["start_c"], s[:, 0] - o["t_on"], CARRIER)
            d = data.setdefault(r["boards"][tx]["mac"], dict(name=tx, tx=[], rx=[]))
            d["tx"].append(dict(name=f"{os.path.basename(path)[:-5]} {i + 1}: {o['t_off'] - o['t_on']:.0f} s from {o['start_c']:.1f} C",
                                Ts=o["start_c"], t=s[:, 0] - o["t_on"], f=f, air=s[:, 1], corrected=bool(o.get("model"))))
            if o.get("model") or rx not in r["boards"]:          # (thermal_solo.py: nobody listened)
                continue                                         # the listener was corrected as well: not a raw reading
            b = np.array([[x[0], x[2]] for x in r["samples"] if o["t_on"] + 1 <= x[0] <= o["t_off"]])
            lis = data.setdefault(r["boards"][rx]["mac"], dict(name=rx, tx=[], rx=[]))
            for t, c in temps[rx][(temps[rx][:, 0] > o["t_on"]) & (temps[rx][:, 0] < o["t_off"])]:
                m = np.abs(b[:, 0] - t) < 1.5
                if m.sum() >= 3 and abs(np.median(b[m, 1]) + 700) > 400:       # not where the listener's own LO leakage sits
                    lis["rx"].append((c, float(np.median(np.interp(b[m, 0], s[:, 0], s[:, 1]) - b[m, 1]))))
    return data


def fit(tx, rx):
    rx = np.array(rx)

    def res(v):
        p = dict(zip(NAMES, v), kind="sa")
        # every over weighs the same as 40 readings; a receive reading as two
        a = [(o["f"] - thermal_tx.error_hz(o["t"], o["Ts"], p, CARRIER)) * np.sqrt((40 if len(o["t"]) > 10 else 15) / len(o["t"])) for o in tx]
        # both boards fall with temperature wherever measured (by 200 Hz per C at least): no turning up beyond the data
        T = np.arange(10.0, 57.0, 5.0)
        slope = thermal_tx.static_hz(T + 0.5, p, CARRIER) - thermal_tx.static_hz(T - 0.5, p, CARRIER)
        return np.concatenate(a + [100.0 * np.maximum(0.0, slope + 150.0), 1.4 * (rx[:, 1] - thermal_tx.static_hz(rx[:, 0], p, CARRIER))])
    lo, hi = [LOW[n] for n in NAMES], [HIGH[n] for n in NAMES]
    best = min((least_squares(res, [dict(START, w=w, t_inf=ti)[n] for n in NAMES], bounds=(lo, hi), x_scale=[HIGH[n] - LOW[n] for n in NAMES],
                              loss="soft_l1", f_scale=150) for w in (0.2, 0.6) for ti in (50, 60)), key=lambda s: s.cost)
    return dict(zip(NAMES, map(float, best.x)), kind="sa")


def main():
    for mac, d in load([a for a in sys.argv[1:] if not a.startswith("--")]).items():
        p = fit(d["tx"], d["rx"])
        rx = np.array(d["rx"])
        p["idle"] = float(np.median(rx[:, 0]))
        print(f"\nboard {d['name']} ({mac}): " + ", ".join(f"{n} {p[n]:.4g}" for n in NAMES))
        e = rx[:, 1] - thermal_tx.static_hz(rx[:, 0], p, CARRIER)
        print(f"listening, {rx[:, 0].min():.0f} .. {rx[:, 0].max():.0f} C: moves {np.ptp(rx[:, 1]):.0f} Hz, left {e.std():.0f} Hz rms (worst {abs(e).max():.0f})")
        print(f"{'sending':38s} {'moved':>6s} {'left: moves':>12s} {'off':>6s}   {'held out: moves':>15s} {'off':>6s}")
        rows = []
        for i, o in enumerate(d["tx"]):
            q = fit(d["tx"][:i] + d["tx"][i + 1:], d["rx"])
            r, h = (o["f"] - thermal_tx.error_hz(o["t"], o["Ts"], m, CARRIER) for m in (p, q))
            rows.append((np.ptp(o["f"]), np.ptp(r), np.median(r), np.ptp(h), np.median(h)))
            print(f"{o['name']:38s} {rows[-1][0]:6.0f} {rows[-1][1]:12.0f} {rows[-1][2]:+6.0f}   {rows[-1][3]:15.0f} {rows[-1][4]:+6.0f}")
        a = np.abs(np.array([r for r, o in zip(rows, d["tx"]) if len(o["t"]) > 10]))
        print(f"{'median (without spots)':38s} {np.median(a[:, 0]):6.0f} {np.median(a[:, 1]):12.0f} {np.median(a[:, 2]):6.0f}   {np.median(a[:, 3]):15.0f} {np.median(a[:, 4]):6.0f}")
        if "--save" in sys.argv:
            thermal_tx.save_model(mac, p)
            print("->", os.path.relpath(thermal_tx.model_path(mac)))


if __name__ == "__main__":
    main()
