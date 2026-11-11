"""Per-board temperature correction of the transmitter, with espdr.thermal's model of the crystal.

Every transmission reads the chip's temperature sensor just before it starts. With a model file for the board, the predicted
thermal drift (from that start temperature and the time since key-on) is taken off the frequency field of every record, so the
carrier stays put while the chip heats up. Without a model file nothing changes; the start temperature is still logged.
The correction is taken against the board's typical idle temperature (the model's "idle"), not the crystal's turning point as
in espdr-tx: a board whose turning point lies far from where it runs would otherwise get a large fixed offset on every
transmission (that part belongs to --tx-ppm) and use up the records' reach.

Besides espdr.thermal's terms the model has a fast switch-on term, fast_hz * (1 - exp(-t / fast_tau)): these boards drop by a few
hundred Hz within seconds of key-on, faster than espdr.thermal's own switch-on term can follow along with the slower one.

A model of kind "exp3" is empirical instead: the crystal's offset from idle is s1*x + s2*x^2 at x degrees from the idle
temperature, and a transmission adds three warm-up terms (a_i + b_i*x0) * (1 - exp(-t / tau_i)) whose sizes depend on the start
temperature (x0 degrees from idle). It is easier to pin down from overs that all start within a few degrees than the physical one.

Model files: thermal-models/<chip MAC with dashes>.json (espdr.thermal.DEFAULT names plus fast_hz, fast_tau; or kind "exp3"),
made by scripts/thermal_fit.py from a scripts/thermal_series.py recording.
"""
import json
import os

import numpy as np
from espdr import thermal, txlink, txmodes

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thermal-models")
REACH_HZ = txmodes.MAX_Q4 * txmodes.Q4_HZ


def model_path(mac):
    return os.path.join(MODEL_DIR, mac.replace(":", "-").upper() + ".json")


EXTRA = dict(fast_hz=0.0, fast_tau=3.0)
EXP3 = ["s1", "s2"] + [f"{n}{i}" for i in (1, 2, 3) for n in ("a", "b", "tau")]


def load_model(mac):
    """The board's model parameters, or None when it has no model file."""
    path = model_path(mac) if mac else None
    if not path or not os.path.exists(path):
        return None
    with open(path) as f:
        saved = json.load(f)
    if saved.get("kind") == "exp3":
        return dict({k: float(saved[k]) for k in EXP3 + ["idle"]}, kind="exp3")
    p = dict(thermal.DEFAULT, **EXTRA)
    p.update({k: float(v) for k, v in saved.items() if k in p})
    return p


def static_hz(temp_c, p, carrier_hz):
    """The crystal's frequency error at a steady chip temperature (a board that is receiving)."""
    if p.get("kind") == "exp3":
        x = np.asarray(temp_c, float) - p["idle"]
        return (p["s1"] * x + p["s2"] * x ** 2) * carrier_hz / thermal.REF_HZ
    x = np.asarray(temp_c, float) - p["t0"]
    return (p["k"] * x ** 2 + p["k3"] * x ** 3) * carrier_hz / thermal.REF_HZ


def error_hz(t, start_c, p, carrier_hz):
    """The predicted frequency error at t seconds after key-on: espdr.thermal's, plus the fast switch-on term (or the exp3 model)."""
    if p.get("kind") == "exp3":
        t = np.asarray(t, float)
        x0 = start_c - p["idle"]
        warm = sum((p[f"a{i}"] + p[f"b{i}"] * x0) * (1.0 - np.exp(-t / p[f"tau{i}"])) for i in (1, 2, 3))
        return static_hz(start_c, p, carrier_hz) + warm * carrier_hz / thermal.REF_HZ
    e = thermal.error_hz(t, start_c, p, carrier_hz)
    if p.get("fast_hz"):
        e = e + p["fast_hz"] * (1.0 - np.exp(-np.asarray(t, float) / p["fast_tau"])) * carrier_hz / thermal.REF_HZ
    return e


class IdleThermal(thermal.Thermal):
    """espdr.thermal.Thermal, with the correction zero for a board that starts at its idle temperature and has not warmed yet."""
    def __init__(self, start_c, rate, carrier_hz, params):
        super().__init__(start_c, rate, carrier_hz, params if params.get("kind") != "exp3" else dict(thermal.DEFAULT))
        self.p = params
        self.ref_hz = error_hz(0.0, params["idle"], params, carrier_hz)

    def correction_hz(self, n):
        t = (self.n + np.arange(n)) / self.rate
        return self.ref_hz - error_hz(t, self.start_c, self.p, self.carrier_hz)


class CorrectedQueue:
    """What Session.stream reads records from: passes the items of `q` through, with the thermal correction applied in order."""
    def __init__(self, q, th, on_clip):
        self.q, self.th, self.on_clip = q, th, on_clip

    def get_nowait(self):
        item = self.q.get_nowait()
        if item is None or not len(item):
            return item
        out = self.th.apply(np.asarray(item, dtype=np.uint32))
        q4 = (out & 0xFFFF).astype(np.uint16).view(np.int16)
        if np.abs(q4).max() >= txmodes.MAX_Q4:
            self.on_clip()
        return out

    def __getattr__(self, name):                      # qsize, empty, ... as the original queue
        return getattr(self.q, name)


class ThermalSession(txlink.Session):
    """A txlink.Session that reads the chip temperature at configure() and corrects the records in stream()."""
    def __init__(self, link, params=None, log=None):
        super().__init__(link)
        self.params = params
        self.log = log or (lambda m: None)
        self.start_c = None
        self.th = None
        self.enabled = True

    def configure(self, lo_hz, rate, drift_hz=0, limit_s=600):
        try:
            self.start_c = self.chip_temperature()
        except Exception as e:                               # noqa: BLE001 - transmit without the correction
            self.start_c = None
            self.log(f"TX: no chip temperature ({e}); no thermal correction")
        self.th = None
        if self.params is not None and self.enabled and self.start_c is not None:
            self.th = IdleThermal(self.start_c, rate, lo_hz, self.params)
            self.log(f"TX: chip at {self.start_c:.1f} C, thermal correction on "
                     f"({error_hz(0.0, self.start_c, self.params, lo_hz) - error_hz(30.0, self.start_c, self.params, lo_hz):+.0f} Hz by 30 s)")
        elif self.start_c is not None:
            self.log(f"TX: chip at {self.start_c:.1f} C" + ("" if self.params is None else ", thermal correction off"))
        super().configure(lo_hz, rate, drift_hz, limit_s)

    def stream(self, records, *args, **kw):
        if self.th is None:
            return super().stream(records, *args, **kw)
        clipped = []

        def clip():
            if not clipped:
                clipped.append(1)
                self.log(f"TX: the thermal correction reached the records' limit (+-{REACH_HZ:.0f} Hz from the LO)")
        return super().stream(CorrectedQueue(records, self.th, clip), *args, **kw)


def save_model(mac, params):
    os.makedirs(MODEL_DIR, exist_ok=True)
    with open(model_path(mac), "w") as f:
        json.dump({k: v if isinstance(v, str) else round(float(v), 4) for k, v in params.items()}, f, indent=1)
