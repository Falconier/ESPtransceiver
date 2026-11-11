"""Per-board temperature correction of the transmitter, with espdr.thermal's model of the crystal.

Every transmission reads the chip's temperature sensor just before it starts. With a model file for the board, the predicted
thermal drift (from that start temperature and the time since key-on) is taken off the frequency field of every record, so the
carrier stays put while the chip heats up. Without a model file nothing changes; the start temperature is still logged.
The correction is taken against the board's typical idle temperature (the model's "idle"), not the crystal's turning point as
in espdr-tx: a board whose turning point lies far from where it runs would otherwise get a large fixed offset on every
transmission (that part belongs to --tx-ppm) and use up the records' reach.

Model files: thermal-models/<chip MAC with dashes>.json (espdr.thermal.DEFAULT names), made by scripts/thermal_fit.py from a
scripts/thermal_series.py recording.
"""
import json
import os

import numpy as np
from espdr import thermal, txlink, txmodes

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thermal-models")
REACH_HZ = txmodes.MAX_Q4 * txmodes.Q4_HZ


def model_path(mac):
    return os.path.join(MODEL_DIR, mac.replace(":", "-").upper() + ".json")


def load_model(mac):
    """The board's model parameters, or None when it has no model file."""
    path = model_path(mac) if mac else None
    if not path or not os.path.exists(path):
        return None
    return thermal.load_params(path)


class IdleThermal(thermal.Thermal):
    """espdr.thermal.Thermal, with the correction zero for a board that starts at its idle temperature and has not warmed yet."""
    def __init__(self, start_c, rate, carrier_hz, params):
        super().__init__(start_c, rate, carrier_hz, params)
        self.ref_hz = thermal.error_hz(0.0, params["idle"], params, carrier_hz)

    def correction_hz(self, n):
        return super().correction_hz(n) + self.ref_hz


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
                     f"({-thermal.error_hz(30.0, self.start_c, self.params, lo_hz) + thermal.error_hz(0.0, self.start_c, self.params, lo_hz):+.0f} Hz by 30 s)")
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
        json.dump({k: round(float(v), 4) for k, v in params.items()}, f, indent=1)
