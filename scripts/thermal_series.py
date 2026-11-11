"""Calibration recording for the per-board thermal model: the two boards take turns sending a carrier, the other measures it,
and both chips' temperatures are read as often as the link allows. scripts/thermal_fit.py fits both boards' models from it.

  python scripts/thermal_series.py OUT.json [PORT_A] [PORT_B] [PLAN] [THERMAL]
      (default COM4 COM5, the plan below (about 30 minutes), thermal off)

PLAN: overs as SENDER SECONDS/REST, comma-separated, e.g. "A180/30,A120/0" (a cold start of board A). THERMAL "on": the boards
send with their models' correction (thermal_tx), and every over records the model it used, so that thermal_fit.py can add the
correction back: one run both tests the models and calibrates them.

Every over is a 700 Hz tone on 2394.250 MHz (thermal correction off) and ends with "DE W4DQB/EXP" in CW. The overs vary in
length and rest so that they start at different temperatures. Start it with cold boards (unplugged or idle for an hour) to
cover the cold start.

The JSON holds: boards {A, B: {port, mac}}; samples [t, sender, offset Hz] (sender minus receiver, from where it should be);
temps [t, board, degrees C]; overs [{sender, t_on, t_off, start_c, model}] (t_off: end of the carrier, before the ID;
model: the thermal model the sender used, or null).
"""
import json
import sys
import threading
import time

sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track as dt                                          # noqa: E402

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
        next_temp = t_on + 5.0
        while st[tx].sending:
            time.sleep(dt.STEP_S)
            off, level = taps[rx].measure()
            t = now()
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
              + (", corrected" if over["model"] else ""))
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
    print(f"{len(rec['samples'])} readings, {len(rec['temps'])} temperatures -> {out}")


if __name__ == "__main__":
    main()
