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

A model of kind "sa" was measured against a tinySA (scripts/thermal_sa_fit.py), which hears a carrier without warming up with the
boards. It holds the crystal's error as such, s0 + s1*x + s2*x^2 + s3*x^3 at x = chip temperature - 40 C, so it serves both directions:
the receiver's error is that curve at the chip's temperature, and a transmission follows the same curve while the crystal warms
from the start temperature towards t_inf. Its fixed part (at the idle temperature) goes into the LO of both directions
(base_ppm), only the rest into the records.

The session also guards the stream against bytes lost on USB: it marks every record (SYNC) so that the firmware can find the
alignment again (firmware/src/tx_stream.h), reports how often that happened, and warns when the board stops before the end.

Model files: thermal-models/<chip MAC with dashes>.json (espdr.thermal.DEFAULT names plus fast_hz, fast_tau; or kind "exp3"),
made by scripts/thermal_fit.py from a scripts/thermal_series.py recording.
"""
import json
import os
import time

import numpy as np
from espdr import thermal, txlink, txmodes

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thermal-models")
REACH_HZ = txmodes.MAX_Q4 * txmodes.Q4_HZ
SA_HZ = 2394.25e6                                     # the carrier that "sa" models' Hz refer to
SYNC = np.uint32(0x80 << 24)                          # TX_FLAG_SYNC of protocol/transmit.h; older firmware ignores it
ENDED_EARLY = 100                                     # summary["reason"] when the board ended a transmission by itself
txlink.END_REASONS[ENDED_EARLY] = "the board stopped by itself before the end"


def model_path(mac):
    return os.path.join(MODEL_DIR, mac.replace(":", "-").upper() + ".json")


EXTRA = dict(fast_hz=0.0, fast_tau=3.0)
SA = ["s0", "s1", "s2", "s3", "t_inf", "w", "tau1", "tau2", "fast_hz", "fast_tau"]
EXP3 = ["s1", "s2"] + [f"{n}{i}" for i in (1, 2, 3) for n in ("a", "b", "tau")]


def load_model(mac):
    """The board's model parameters, or None when it has no model file."""
    path = model_path(mac) if mac else None
    if not path or not os.path.exists(path):
        return None
    with open(path) as f:
        saved = json.load(f)
    if saved.get("kind") in ("exp3", "sa"):
        names = EXP3 if saved["kind"] == "exp3" else SA
        return dict({k: float(saved[k]) for k in names + ["idle"]}, kind=saved["kind"])
    p = dict(thermal.DEFAULT, **EXTRA)
    p.update({k: float(v) for k, v in saved.items() if k in p})
    return p


def static_hz(temp_c, p, carrier_hz):
    """The crystal's frequency error at a steady chip temperature (a board that is receiving)."""
    if p.get("kind") == "sa":
        x = np.asarray(temp_c, float) - 40.0
        return (p["s0"] + p["s1"] * x + p["s2"] * x ** 2 + p["s3"] * x ** 3) * carrier_hz / SA_HZ
    if p.get("kind") == "exp3":
        x = np.asarray(temp_c, float) - p["idle"]
        return (p["s1"] * x + p["s2"] * x ** 2) * carrier_hz / thermal.REF_HZ
    x = np.asarray(temp_c, float) - p["t0"]
    return (p["k"] * x ** 2 + p["k3"] * x ** 3) * carrier_hz / thermal.REF_HZ


def warm_c(t, start_c, p):
    """The crystal's temperature t seconds after key-on ("sa" models)."""
    t = np.asarray(t, float)
    done = p["w"] * (1.0 - np.exp(-t / p["tau1"])) + (1.0 - p["w"]) * (1.0 - np.exp(-t / p["tau2"]))
    return start_c + (p["t_inf"] - start_c) * done


def error_hz(t, start_c, p, carrier_hz):
    """The predicted frequency error at t seconds after key-on: espdr.thermal's, plus the fast switch-on term (or the exp3 model)."""
    if p.get("kind") == "sa":
        t = np.asarray(t, float)
        fast = p["fast_hz"] * (1.0 - np.exp(-t / p["fast_tau"])) * carrier_hz / SA_HZ
        return static_hz(warm_c(t, start_c, p), p, carrier_hz) + fast
    if p.get("kind") == "exp3":
        t = np.asarray(t, float)
        x0 = start_c - p["idle"]
        warm = sum((p[f"a{i}"] + p[f"b{i}"] * x0) * (1.0 - np.exp(-t / p[f"tau{i}"])) for i in (1, 2, 3))
        return static_hz(start_c, p, carrier_hz) + warm * carrier_hz / thermal.REF_HZ
    e = thermal.error_hz(t, start_c, p, carrier_hz)
    if p.get("fast_hz"):
        e = e + p["fast_hz"] * (1.0 - np.exp(-np.asarray(t, float) / p["fast_tau"])) * carrier_hz / thermal.REF_HZ
    return e


def base_ppm(p):
    """The crystal's error at the board's idle temperature, for the LO of both directions ("sa" models; the others don't know it)."""
    return float(static_hz(p["idle"], p, 1e6)) if p and p.get("kind") == "sa" else 0.0


def correction(p, start_c, t, carrier_hz):
    """What a station with model p adds to the carrier t seconds after key-on, in Hz ("sa": the LO's part included)."""
    ref = 0.0 if p.get("kind") == "sa" else error_hz(0.0, p["idle"], p, carrier_hz)
    return ref - error_hz(t, start_c, p, carrier_hz)


class CrystalTemp:
    """The crystal's temperature, for an "sa" model, from the chip's sensor and the transmissions sent.

    The two differ after a transmission: the chip heats by several degrees within seconds, the crystal follows over a minute or
    more. Taking the chip's reading right after a 17 s over put the receiver 1-2 kHz off. So a transmission moves the estimate by
    the model's own warm-up curve, and a reading pulls it towards the chip only as fast as the crystal follows (FOLLOW_S)."""
    FOLLOW_S = 60.0
    COOL_S = 400.0                                    # the slow fade towards idle between readings

    def __init__(self, params):
        self.p = params
        self.temp = None
        self.t = 0.0

    def at(self, t):
        idle = self.p["idle"]
        return self.temp if self.temp < idle else idle + (self.temp - idle) * float(np.exp(-(t - self.t) / self.COOL_S))

    def reading(self, chip_c, t):
        """The chip's sensor read chip_c at time t (the first reading is taken as it is)."""
        if self.temp is None:
            self.temp = float(chip_c)
        else:
            now = self.at(t)
            self.temp = now + (chip_c - now) * (1.0 - float(np.exp(-(t - self.t) / self.FOLLOW_S)))
        self.t = t
        return self.temp

    def sent(self, start_c, seconds, t):
        """A transmission of this length, from the crystal temperature start_c, ended at time t."""
        self.temp = float(warm_c(seconds, start_c, self.p))
        self.t = t

    def shift_hz(self, t, carrier_hz):
        """How far the receiver's LO is from where base_ppm puts it, at time t."""
        if self.temp is None:
            return 0.0
        return float(static_hz(self.at(t), self.p, carrier_hz) - static_hz(self.p["idle"], self.p, carrier_hz))


class IdleThermal(thermal.Thermal):
    """espdr.thermal.Thermal, with the correction zero for a board that starts at its idle temperature and has not warmed yet."""
    def __init__(self, start_c, rate, carrier_hz, params):
        super().__init__(start_c, rate, carrier_hz, params if params.get("kind") not in ("exp3", "sa") else dict(thermal.DEFAULT))
        self.p = params
        self.ref_hz = error_hz(0.0, params["idle"], params, carrier_hz)

    def correction_hz(self, n):
        t = (self.n + np.arange(n)) / self.rate
        return self.ref_hz - error_hz(t, self.start_c, self.p, self.carrier_hz)


class StreamQueue:
    """What Session.stream reads records from: passes the items of `q` through in order, with the thermal correction `th` (if any)
    applied and the sync flag set. `ended` tells whether the end of the transmission has been read."""
    def __init__(self, q, th, on_clip):
        self.q, self.th, self.on_clip = q, th, on_clip
        self.ended = False

    def get_nowait(self):
        item = self.q.get_nowait()
        if item is None:
            self.ended = True
            return None
        if not len(item):
            return item
        out = np.asarray(item, dtype=np.uint32)
        if self.th is not None:
            out = self.th.apply(out)
            q4 = (out & 0xFFFF).astype(np.uint16).view(np.int16)
            if np.abs(q4).max() >= txmodes.MAX_Q4:
                self.on_clip()
        return out | SYNC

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
        self.crystal = None                           # a CrystalTemp: start from the crystal's temperature, not the chip's

    def configure(self, lo_hz, rate, drift_hz=0, limit_s=600):
        try:
            self.start_c = self.chip_temperature()
            if self.crystal is not None:
                self.start_c = self.crystal.reading(self.start_c, time.monotonic())
        except Exception as e:                               # noqa: BLE001 - transmit without the correction
            self.start_c = None
            self.log(f"TX: no chip temperature ({e}); no thermal correction")
        self.th = None
        if self.params is not None and self.enabled and self.start_c is not None:
            self.th = IdleThermal(self.start_c, rate, lo_hz, self.params)
            self.log(f"TX: {'crystal' if self.crystal is not None else 'chip'} at {self.start_c:.1f} C, thermal correction on "
                     f"({error_hz(0.0, self.start_c, self.params, lo_hz) - error_hz(30.0, self.start_c, self.params, lo_hz):+.0f} Hz by 30 s)")
        elif self.start_c is not None:
            self.log(f"TX: chip at {self.start_c:.1f} C" + ("" if self.params is None else ", thermal correction off"))
        super().configure(lo_hz, rate, drift_hz, limit_s)

    def stream(self, records, target_fill=8000, on_status=None, stop=None, **kw):
        clipped = []

        def clip():
            if not clipped:
                clipped.append(1)
                self.log(f"TX: the thermal correction reached the records' limit (+-{REACH_HZ:.0f} Hz from the LO)")
        q = StreamQueue(records, self.th, clip)
        began = time.monotonic()
        try:
            summary = super().stream(q, target_fill, on_status, stop, **kw)
        finally:
            if self.crystal is not None and self.start_c is not None:
                self.crystal.sent(self.start_c, time.monotonic() - began, time.monotonic())
        summary["slips"], summary["late"] = summary["late"] >> 8, summary["late"] & 0xFF
        if summary["slips"]:
            self.log(f"TX: bytes went missing on USB {summary['slips']} time(s); the board recovered")
        if summary["reason"] == 0 and not q.ended and not (stop is not None and stop.is_set()):
            summary["reason"] = ENDED_EARLY
            self.log("TX: STOPPED EARLY: the board ended the transmission by itself. Your call sign may not have gone out; send it again.")
        return summary


def save_model(mac, params):
    os.makedirs(MODEL_DIR, exist_ok=True)
    with open(model_path(mac), "w") as f:
        json.dump({k: v if isinstance(v, str) else round(float(v), 4) for k, v in params.items()}, f, indent=1)
