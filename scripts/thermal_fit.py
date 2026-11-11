"""Fit both boards' thermal models (espdr.thermal) from scripts/thermal_series.py recordings, jointly.

  python scripts/thermal_fit.py SERIES.json [SERIES2.json ...] [--save]     (--save writes thermal-models/<MAC>.json for both)

The receiving board is no fixed reference: its crystal moves with its own temperature, which the recording reads every few
seconds. So every reading is modelled as
    offset(t) = +-d + E_sender(t since key-on, start temperature) - e_receiver(its chip temperature at t)
where E is espdr.thermal's model of a transmission (the chip heating towards t_inf, the crystal's curve around its turning point
t0, the fast rise at key-on), e the same crystal curve at a measured temperature, and d the boards' fixed crystal difference
(B minus A). Each model's "idle" is the board's median temperature while receiving: thermal_tx corrects against it.
Prints both models, the fit residual per over, and how far each over's carrier would still move with the correction.
"""
import json
import os
import sys

import numpy as np
from scipy.optimize import least_squares

sys.path.insert(0, ".")
import thermal_tx                                                # noqa: E402
from espdr import thermal                                        # noqa: E402

CARRIER = 2394.25e6
NAMES = ["k", "k3", "t0", "t_inf", "tau_chip", "early_hz", "early_tau"]
BOUNDS = dict(k=(-150, 150), k3=(-5, 5), t0=(0, 90), t_inf=(35, 80), tau_chip=(5, 400), early_hz=(-8000, 8000), early_tau=(1, 200))
STARTS = [dict(k=20, t0=45, early_hz=0, early_tau=20), dict(k=-20, t0=45, early_hz=0, early_tau=20),
          dict(k=20, t0=70, early_hz=-2000, early_tau=10), dict(k=-20, t0=25, early_hz=2000, early_tau=10),
          dict(k=10, t0=60, early_hz=-1000, early_tau=60)]
FIXED = dict(k3=0.0, t_inf=58.0, tau_chip=137.0, tau_xtal=0.5, idle=42.0, early_cold_c=0.0)

files = [a for a in sys.argv[1:] if not a.startswith("--")]
save = "--save" in sys.argv

overs, macs = [], {}
for fi, path in enumerate(files):
    rec = json.load(open(path))
    macs.update({n: b["mac"] for n, b in rec["boards"].items()})
    S = np.array([(s[0], s[2]) for s in rec["samples"]]) if rec["samples"] else np.zeros((0, 2))
    snd = np.array([s[1] for s in rec["samples"]])
    temps = {n: np.array([(t, c) for t, b, c in rec["temps"] if b == n]) for n in "AB"}
    for o in rec["overs"]:
        tx = o["sender"]
        rx = "B" if tx == "A" else "A"
        m = (snd == tx) & (S[:, 0] >= o["t_on"]) & (S[:, 0] <= o["t_off"])
        t, f = S[m, 0] - o["t_on"], S[m, 1]
        if len(t) < 8:
            continue
        sec = np.arange(0.0, np.floor(t[-1]))                   # one-second medians: every second weighs the same
        tm, fm = [], []
        for s in sec:
            w = (t >= s) & (t < s + 1)
            if w.sum() >= 2:
                tm.append(s + 0.5)
                fm.append(np.median(f[w]))
        tm, fm = np.array(tm), np.array(fm)
        T = temps[rx]
        trx = np.interp(tm + o["t_on"], T[:, 0], T[:, 1])
        overs.append(dict(name=f"{fi + 1}:{tx}->{rx} {o['t_off'] - o['t_on']:.0f} s from {o['start_c']:.1f} C", tx=tx, rx=rx,
                          Ts=o["start_c"], t=tm, f=fm, trx=trx))
print(f"{len(overs)} overs, {sum(len(o['t']) for o in overs)} one-second points")

free = [f"{b}_{n}" for b in "AB" for n in NAMES if n not in ("k3", "t_inf", "tau_chip")] + \
       [f"{b}_{n}" for b in "AB" for n in ("t_inf", "tau_chip")] + ["d"]


def board_params(x, b):
    p = dict(thermal.DEFAULT, **FIXED)
    p.update({n: x[free.index(f"{b}_{n}")] for n in NAMES if f"{b}_{n}" in free})
    return p


def static(T, p):
    x = T - p["t0"]
    return (p["k"] * x ** 2 + p["k3"] * x ** 3) * CARRIER / thermal.REF_HZ


def predict(x, o):
    ps, pr = board_params(x, o["tx"]), board_params(x, o["rx"])
    d = x[free.index("d")] * (1 if o["tx"] == "B" else -1)
    return d + thermal.error_hz(o["t"], o["Ts"], ps, CARRIER) - static(o["trx"], pr)


def resid(x):
    return np.concatenate([o["f"] - predict(x, o) for o in overs])


lo = [BOUNDS.get(n.split("_", 1)[-1], (-30000, 30000))[0] if n != "d" else -30000 for n in free]
hi = [BOUNDS.get(n.split("_", 1)[-1], (-30000, 30000))[1] if n != "d" else 30000 for n in free]
best = None
for sa in STARTS:
    for sb in STARTS:
        x0 = []
        for n in free:
            if n == "d":
                x0.append(float(np.median(np.concatenate([o["f"] * (1 if o["tx"] == "B" else -1) for o in overs]))))
            else:
                b, name = n.split("_", 1)
                x0.append((sa if b == "A" else sb).get(name, FIXED.get(name, thermal.DEFAULT[name])))
        sol = least_squares(resid, np.clip(x0, lo, hi), bounds=(lo, hi), x_scale="jac")
        if best is None or sol.cost < best.cost:
            best = sol
x = best.x
print(f"crystal difference B - A: {x[free.index('d')]:+.0f} Hz")
models = {}
for b in "AB":
    p = board_params(x, b)
    p["idle"] = float(np.median(np.concatenate([o["trx"] for o in overs if o["rx"] == b])))   # where it sits while receiving
    models[b] = p
    print(f"board {b} ({macs.get(b, '?')}): " + ", ".join(f"{n} {p[n]:.3g}" for n in NAMES + ["tau_xtal"]))
print(f"\n{'over':34s} {'moved':>7s} {'fit rms':>8s} {'still moves':>12s}")
allr = []
for o in overs:
    r = o["f"] - predict(x, o)
    allr.append(r)
    # the sender alone (the receiver's modelled share taken out), and what the correction would leave of it
    sender = o["f"] + static(o["trx"], models[o["rx"]])
    corrected = sender - thermal.error_hz(o["t"], o["Ts"], models[o["tx"]], CARRIER)
    print(f"{o['name']:34s} {np.ptp(sender):7.0f} {np.sqrt(np.mean(r ** 2)):8.0f} {np.ptp(corrected):12.0f}")
allr = np.concatenate(allr)
print(f"\nall: residual {np.sqrt(np.mean(allr ** 2)):.0f} Hz rms")
if save:
    for b, p in models.items():
        thermal_tx.save_model(macs[b], {k: p[k] for k in list(thermal.DEFAULT)})
        print("->", os.path.relpath(thermal_tx.model_path(macs[b])))
