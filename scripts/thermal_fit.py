"""Fit both boards' thermal models (espdr.thermal) from scripts/thermal_series.py recordings, jointly.

  python scripts/thermal_fit.py SERIES.json [SERIES2.json ...] [--save]     (--save writes thermal-models/<MAC>.json for both)
  python scripts/thermal_fit.py --eval SERIES.json ...    (no fit: how the saved models do on these overs)
  --free fast_hz,fast_tau,k3   also fit these (default fast_hz,fast_tau: the fast switch-on term of thermal_tx)
  --holdout                    fit on every other over of each board only, and report the others apart (overfitting check)
  --model exp3                 the empirical model of thermal_tx instead of espdr.thermal's (--free does not apply)
  --bounds t0=35:70,early_hz=-4000:4000   narrower limits for these parameters (keeps the fit physical)
  --d-per-file                 one crystal difference per recording instead of one for all (ambient, day to day)

Overs sent with a correction (thermal_series.py ... on) have it added back first, so they count as calibration data too; for
them, "corrected" in the table is what was measured on the air.

The receiving board is no fixed reference: its crystal moves with its own temperature, which the recording reads every few
seconds. So every reading is modelled as
    offset(t) = +-d + E_sender(t since key-on, start temperature) - e_receiver(its chip temperature at t)
where E is espdr.thermal's model of a transmission (the chip heating towards t_inf, the crystal's curve around its turning point
t0, the fast rise at key-on), e the same crystal curve at a measured temperature, and d the boards' fixed crystal difference
(B minus A). Each model's "idle" is the board's median temperature while receiving: thermal_tx corrects against it.
Prints both models, the fit residual per over, and how far each over's carrier would still move with the correction.
"""
import glob
import json
import os
import sys

import numpy as np
from scipy.ndimage import median_filter
from scipy.optimize import least_squares

sys.path.insert(0, ".")
import thermal_tx                                                # noqa: E402
from thermal_tx import IdleThermal                               # noqa: E402
from espdr import thermal                                        # noqa: E402

CARRIER = 2394.25e6
BASE = ["k", "t0", "t_inf", "tau_chip", "early_hz", "early_tau"]
BOUNDS = dict(k=(-150, 150), k3=(-5, 5), t0=(0, 90), t_inf=(35, 80), tau_chip=(5, 400), early_hz=(-8000, 8000), early_tau=(1, 200),
              fast_hz=(-3000, 3000), fast_tau=(0.3, 15))
STARTS = [dict(k=20, t0=45, early_hz=0, early_tau=20), dict(k=-20, t0=45, early_hz=0, early_tau=20),
          dict(k=20, t0=70, early_hz=-2000, early_tau=10), dict(k=-20, t0=25, early_hz=2000, early_tau=10),
          dict(k=10, t0=60, early_hz=-1000, early_tau=60)]
FIXED = dict(k3=0.0, t_inf=58.0, tau_chip=137.0, tau_xtal=0.5, early_cold_c=0.0, fast_hz=0.0, fast_tau=3.0)

files = [f for i, a in enumerate(sys.argv[1:], 1) if not a.startswith("--") and sys.argv[i - 1] not in ("--free", "--model", "--bounds")
         for f in sorted(glob.glob(a)) or [a]]                   # wildcards too: PowerShell passes them on as they are
save = "--save" in sys.argv
evaluate = "--eval" in sys.argv
holdout = "--holdout" in sys.argv
extra = sys.argv[sys.argv.index("--free") + 1].split(",") if "--free" in sys.argv else ["fast_hz", "fast_tau"]
extra = [n for n in extra if n]
kind = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "physical"
d_per_file = "--d-per-file" in sys.argv
if "--bounds" in sys.argv:
    for item in sys.argv[sys.argv.index("--bounds") + 1].split(","):
        name, rng = item.split("=")
        BOUNDS[name] = tuple(float(v) for v in rng.split(":"))
NAMES = BASE + extra if kind != "exp3" else thermal_tx.EXP3
if kind == "exp3":
    BOUNDS.update(s1=(-1000, 1000), s2=(-50, 50), a1=(-6000, 6000), a2=(-6000, 6000), a3=(-6000, 6000), b1=(-1500, 1500),
                  b2=(-1500, 1500), b3=(-1500, 1500), tau1=(0.3, 12), tau2=(8, 80), tau3=(60, 900))
    STARTS = [dict(s1=s1, a1=-300, a2=-1000, a3=-2000, tau1=3, tau2=25, tau3=t3) for s1 in (-150, 150) for t3 in (150, 400)]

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
        # Drop seconds far from the 15 s running median: a stray line at key-on, and the carrier crossing the measurement's
        # blind spot at DC (+-150 Hz), where it reads another line for several seconds. Drift is smooth on that scale.
        # "reflect", not "nearest": padding with copies of the first second would let a bad first second outvote the rest.
        good = np.abs(fm - median_filter(fm, size=15, mode="reflect")) < 400
        tm, fm = tm[good], fm[good]
        on_air = fm.copy()
        if o.get("model"):                                      # add back what the sender's correction did
            th = IdleThermal(o["start_c"], 1.0, CARRIER, dict(thermal.DEFAULT, **dict(thermal_tx.EXTRA, **o["model"])))
            fm = fm + thermal_tx.error_hz(tm, o["start_c"], th.p, CARRIER) - th.ref_hz
        T = temps[rx]
        trx = np.interp(tm + o["t_on"], T[:, 0], T[:, 1])
        overs.append(dict(dname=f"d{fi + 1}" if d_per_file else "d", name=f"{fi + 1}:{tx}->{rx} {o['t_off'] - o['t_on']:.0f} s from {o['start_c']:.1f} C", tx=tx, rx=rx,
                          Ts=o["start_c"], t=tm, f=fm, trx=trx, on_air=on_air if o.get("model") else None))
print(f"{len(overs)} overs, {sum(len(o['t']) for o in overs)} one-second points")

DN = sorted({o["dname"] for o in overs}, key=lambda n: (len(n), n))
free = [f"{b}_{n}" for b in "AB" for n in NAMES] + DN
for b in "AB":                                                  # every other over of each board is held out with --holdout
    for i, o in enumerate([o for o in overs if o["tx"] == b]):
        o["held"] = holdout and i % 2 == 1
train = [o for o in overs if not o["held"]]
idle = {b: float(np.median(np.concatenate([o["trx"] for o in overs if o["rx"] == b]))) if any(o["rx"] == b for o in overs)
        else FIXED.get("idle", 42.0) for b in "AB"}               # where it sits receiving (a board that never received: 42 C)


def board_params(x, b):
    if kind == "exp3":
        return dict({n: x[free.index(f"{b}_{n}")] for n in NAMES}, kind="exp3", idle=idle[b])
    p = dict(thermal.DEFAULT, **dict(thermal_tx.EXTRA, **FIXED, idle=idle[b]))
    p.update({n: x[free.index(f"{b}_{n}")] for n in NAMES if f"{b}_{n}" in free})
    return p


def static(T, p):
    return thermal_tx.static_hz(T, p, CARRIER)


def predict(x, o):
    ps, pr = board_params(x, o["tx"]), board_params(x, o["rx"])
    d = x[free.index(o["dname"])] * (1 if o["tx"] == "B" else -1)
    return d + thermal_tx.error_hz(o["t"], o["Ts"], ps, CARRIER) - static(o["trx"], pr)


def resid(x):
    return np.concatenate([o["f"] - predict(x, o) for o in train])


lo = [BOUNDS.get(n.split("_", 1)[-1], (-30000, 30000))[0] if n not in DN else -30000 for n in free]
hi = [BOUNDS.get(n.split("_", 1)[-1], (-30000, 30000))[1] if n not in DN else 30000 for n in free]
best = None
if evaluate:                                                    # the saved models as they are; only d is fitted
    saved = {b: thermal_tx.load_model(macs[b]) for b in "AB"}
    kind = saved["A"].get("kind", "physical")
    if "sa" in (kind, saved["B"].get("kind")):
        sys.exit("the saved models were measured with a tinySA: score them with scripts/thermal_sa_check.py on a --sa recording")
    if kind == "exp3":
        NAMES = thermal_tx.EXP3
        free = [f"{b}_{n}" for b in "AB" for n in NAMES] + DN
    idle = {b: saved[b]["idle"] for b in "AB"}
    x0 = np.array([saved[n.split("_", 1)[0]][n.split("_", 1)[1]] if n not in DN else 0.0 for n in free])
    k = [free.index(n) for n in DN]

    def resid_d(v):
        x0[k] = v
        return resid(x0)
    least_squares(resid_d, [float(np.median(np.concatenate([o["f"] * (1 if o["tx"] == "B" else -1) for o in overs])))] * len(DN))
    best = type("Fit", (), {"x": x0})
for sa in STARTS if not evaluate else []:
    for sb in STARTS:
        x0 = []
        for n in free:
            if n in DN:
                x0.append(float(np.median(np.concatenate([o["f"] * (1 if o["tx"] == "B" else -1) for o in overs]))))
            else:
                b, name = n.split("_", 1)
                x0.append((sa if b == "A" else sb).get(name, dict(FIXED, fast_hz=-300.0).get(name, thermal.DEFAULT.get(name, 0.0))))
        sol = least_squares(resid, np.clip(x0, np.array(lo) + 1e-9, np.array(hi) - 1e-9), bounds=(lo, hi), x_scale="jac")
        if best is None or sol.cost < best.cost:
            best = sol
x = best.x
print("crystal difference B - A: " + ", ".join(f"{n} {x[free.index(n)]:+.0f} Hz" for n in DN))
models = {}
for b in "AB":
    p = board_params(x, b)
    if evaluate:
        p["idle"] = saved[b]["idle"]
    models[b] = p
    print(f"board {b} ({macs.get(b, '?')}): " + ", ".join(f"{n} {p[n]:.3g}" for n in NAMES))
print(f"\n{'over':34s} {'moved':>7s} {'fit rms':>8s} {'still moves':>12s} {'on the air':>11s}")
allr = []
for o in overs:
    r = o["f"] - predict(x, o)
    allr.append(r)
    # the sender alone (the receiver's modelled share taken out), and what the correction would leave of it
    sender = o["f"] + static(o["trx"], models[o["rx"]])
    corrected = sender - thermal_tx.error_hz(o["t"], o["Ts"], models[o["tx"]], CARRIER)
    air = "" if o["on_air"] is None else f"{np.ptp(o['on_air'] + static(o['trx'], models[o['rx']])):11.0f}"
    o["still"] = np.ptp(corrected)
    print(f"{o['name'] + (' (held out)' if o['held'] else ''):34s} {np.ptp(sender):7.0f} {np.sqrt(np.mean(r ** 2)):8.0f} {np.ptp(corrected):12.0f} {air}")
allr = np.concatenate(allr)
print(f"\nall: residual {np.sqrt(np.mean(allr ** 2)):.0f} Hz rms; still moves, median: "
      + ", ".join(f"{k} {np.median([o['still'] for o in overs if o['held'] == h]):.0f} Hz"
                  for k, h in (("fitted", False), ("held out", True)) if any(o["held"] == h for o in overs)))
if save and not evaluate:
    for b, p in models.items():
        keys = ["kind", "idle"] + thermal_tx.EXP3 if kind == "exp3" else list(thermal.DEFAULT) + list(thermal_tx.EXTRA)
        thermal_tx.save_model(macs[b], {k: p[k] for k in keys})
        print("->", os.path.relpath(thermal_tx.model_path(macs[b])))
