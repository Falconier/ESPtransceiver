"""Calibration recording for the per-board thermal model: the two boards take turns sending a carrier, the other measures it,
and both chips' temperatures are read as often as the link allows. scripts/thermal_fit.py fits both boards' models from it.

  python scripts/thermal_series.py OUT.json [PORT_A] [PORT_B] [PLAN] [THERMAL] [--sa]
      (default COM4 COM5, the plan below (about 30 minutes), thermal off)

PLAN: overs as SENDER SECONDS/REST, comma-separated, e.g. "A180/30,A120/0" (a cold start of board A). THERMAL "on": the boards
send with their models' correction (thermal_tx), and every over records the model it used, so that thermal_fit.py can add the
correction back: one run both tests the models and calibrates them.

--sa: a tinySA Ultra on USB (tinySA-App disconnected) measures every carrier too, about twice a second, as a reference that does
not warm up with the boards. That separates the sender's drift from the receiver's: scripts/thermal_sa_fit.py fits both.

Every over is a 700 Hz tone on 2394.250 MHz (thermal correction off) and ends with "DE W4DQB/EXP" in CW. The overs vary in
length and rest so that they start at different temperatures. Start it with cold boards (unplugged or idle for an hour) to
cover the cold start.

The JSON holds: boards {A, B: {port, mac}}; samples [t, sender, offset Hz] (sender minus receiver, from where it should be);
temps [t, board, degrees C]; overs [{sender, t_on, t_off, start_c, model}] (t_off: end of the carrier, before the ID;
model: the thermal model the sender used, or null); with --sa also sa [t, offset Hz, dBm] (where the tinySA hears the carrier,
from dial + 700 Hz).
"""
import json
import sys
import threading
import time

import numpy as np

sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track as dt                                          # noqa: E402

SA = "--sa" in sys.argv
if SA:
    sys.argv.remove("--sa")
    import tinysa_beacon                                         # noqa: E402
out = sys.argv[1]
ports = {"A": sys.argv[2] if len(sys.argv) > 2 else "COM4", "B": sys.argv[3] if len(sys.argv) > 3 else "COM5"}
# (sender, carrier seconds, rest after it): short and long overs, short and long rests, so the start temperatures spread
PLAN = [("B", 120, 20), ("A", 120, 20), ("B", 30, 20), ("A", 30, 20), ("B", 180, 10), ("A", 180, 90),
        ("B", 60, 10), ("A", 60, 120), ("B", 45, 10), ("A", 45, 10), ("B", 240, 10), ("A", 240, 30)]
if len(sys.argv) > 4:
    PLAN = [(o[0], float(o[1:].split("/")[0]), float(o.split("/")[1])) for o in sys.argv[4].split(",")]
THERMAL = sys.argv[5] if len(sys.argv) > 5 else "off"
RX_TEMP_S = 15.0
REST_TEMP_S = 5.0


def sa_loop(sa, rec, now, on_air, stop):
    """Follows the carrier while a board sends: a wide sweep finds it, then 10 kHz sweeps around the last position."""
    centre = (dt_dial_hz() + dt.TONE)
    last = None
    while not stop.is_set():
        if not on_air.is_set():
            last = None
            time.sleep(0.05)
            continue
        try:
            if last is None:
                f, p = sa.scan(centre - 15e3, 80e3, 81, 3)
                if p.max() - np.median(p) > 15:
                    last = tinysa_beacon.peak(f, p)[0]
                continue
            t_a = now()
            f, p = sa.scan(last, 10e3, 41, 1)
            t_b = now()
            hz, dbm = tinysa_beacon.peak(f, p)
            if dbm - np.median(p) < 15:
                last = None
                continue
            last = hz
            frac = (hz - f[0]) / (f[-1] - f[0])                   # when the sweep passed the carrier
            rec["sa"].append([round(t_a + frac * (t_b - t_a), 2), round(hz - centre, 1), round(dbm, 1)])
        except Exception as e:                                   # noqa: BLE001 - keep measuring
            print(f"  tinySA: {e}")
            last = None


def dt_dial_hz():
    return 2394.250e6                                            # drift_track.station's dial


def main():
    st = {}
    for name, port in ports.items():
        s = dt.station(port)
        s.a.thermal = "auto" if THERMAL == "on" else "off"
        st[name] = s
    threads = [threading.Thread(target=s.start) for s in st.values()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if not all(s.ready for s in st.values()):
        sys.exit("a board did not start: " + " / ".join(s.log.get() for s in st.values() if not s.log.empty()))
    taps = {name: dt.Tap(s) for name, s in st.items()}
    t0 = time.monotonic()
    rec = {"boards": {n: {"port": s.a.port, "mac": s.mac} for n, s in st.items()}, "samples": [], "temps": [], "overs": []}

    def now():
        return round(time.monotonic() - t0, 2)

    on_air, sa_stop, sa_thread = threading.Event(), threading.Event(), None
    if SA:
        rec["sa"] = []
        sa = tinysa_beacon.TinySA()
        sa_sweep = sa.ask("sweep").split()
        sa_thread = threading.Thread(target=sa_loop, args=(sa, rec, now, on_air, sa_stop), daemon=True)
        sa_thread.start()

    def read_temp(name):
        try:
            c = st[name].chip_temperature()
            rec["temps"].append([now(), name, round(c, 2)])
            return c
        except Exception as e:                                   # noqa: BLE001 - a missed reading is no reason to stop
            print(f"  {name}: no temperature ({e})")
            return None

    for name in st:
        print(f"{name} ({ports[name]}, {st[name].mac}): {read_temp(name):.1f} C")
    for i, (tx, on_s, rest) in enumerate(PLAN):
        rx = "B" if tx == "A" else "A"
        err = st[tx].send("DE W4DQB/EXP", 20.0, on_s, False)
        if err:
            sys.exit(f"{tx}: {err}")
        while st[tx].tx_obj.session.start_c is None or not st[tx].hold.is_set():
            time.sleep(0.01)
        t_on = now()
        on_air.set()
        next_temp = t_on + 5.0
        while st[tx].sending:
            time.sleep(dt.STEP_S)
            off, level = taps[rx].measure()
            t = now()
            if t - t_on > on_s - 1:
                on_air.clear()                                   # the ID follows: keyed, with the carrier moved in between
            if off is not None and t - t_on <= on_s:
                rec["samples"].append([t, tx, round(off, 1)])
            if t >= next_temp and t - t_on < on_s - 2:
                read_temp(rx)
                next_temp = t + RX_TEMP_S
        session = st[tx].tx_obj.session
        over = {"sender": tx, "t_on": t_on, "t_off": round(t_on + on_s, 2), "start_c": round(session.start_c, 2),
                "model": session.params if session.th is not None else None}
        rec["overs"].append(over)
        st[tx].tx_obj.session.start_c = None
        n = sum(1 for s in rec["samples"] if s[1] == tx and t_on <= s[0] <= over["t_off"])
        print(f"[{now():7.1f} s] over {i + 1}/{len(PLAN)} {tx}->{rx}: {on_s:g} s from {over['start_c']:.1f} C, {n} readings"
              + (f", tinySA {sum(t_on <= s[0] <= over['t_off'] for s in rec['sa'])}" if SA else "")
              + (", corrected" if over["model"] else "") + ("" if not session.summary or not session.summary.get("slips") else ", bytes lost"))
        end = time.monotonic() + rest
        while True:
            for name in st:
                read_temp(name)
            if time.monotonic() >= end:
                break
            time.sleep(min(REST_TEMP_S, max(0.0, end - time.monotonic())))
        with open(out, "w") as f:
            json.dump(rec, f)
    for s in st.values():
        s.close()
    if SA:
        sa_stop.set()
        sa_thread.join(10)
        for cmd in ("rbw auto", f"sweep {sa_sweep[0]} {sa_sweep[1]}", "resume"):
            sa.ask(cmd)
        print(f"{len(rec['sa'])} tinySA readings")
    print(f"{len(rec['samples'])} readings, {len(rec['temps'])} temperatures -> {out}")


if __name__ == "__main__":
    main()
