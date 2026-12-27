"""Calibration recording of one board with a tinySA only (no second board): python scripts/thermal_solo.py A|B PORT OUT.json [PLAN]

PLAN: carrier seconds/rest, comma-separated (default 180/20,120/5: a cold start). No thermal correction. The recording has the
format of scripts/thermal_series.py --sa, without a listener, for scripts/thermal_sa_fit.py. Every over ends with the call sign.
"""
import json
import sys
import threading
import time

name, port, out = sys.argv[1:4]
PLAN = [tuple(map(float, o.split("/"))) for o in (sys.argv[4] if len(sys.argv) > 4 else "180/20,120/5").split(",")]
sys.argv = ["x", "unused", "--sa"]
sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track as dt                                         # noqa: E402
import thermal_series as ts                                      # noqa: E402
import tinysa_beacon                                             # noqa: E402

sa = tinysa_beacon.TinySA()
sweep = sa.ask("sweep").split()
_ensure = dt.trx_board.board.ensure                              # use the firmware that runs already, if it answers
dt.trx_board.board.ensure = lambda *a, **k: _ensure(*a, **dict(k, load="auto"))
s = dt.station(port)
s.a.thermal = "off"
s.start()
if not s.ready:
    sys.exit("the board did not start: " + " / ".join(m[-300:] for m in s.log.queue))
t0 = time.monotonic()
rec = {"boards": {name: {"port": port, "mac": s.mac}}, "samples": [], "temps": [], "overs": [], "sa": []}


def now():
    return round(time.monotonic() - t0, 2)


on_air, stop = threading.Event(), threading.Event()
th = threading.Thread(target=ts.sa_loop, args=(sa, rec, now, on_air, stop), daemon=True)
th.start()
try:
    c = s.chip_temperature()
    rec["temps"].append([now(), name, round(c, 2)])
    print(f"{name} ({port}): {c:.1f} C", flush=True)
    for i, (on_s, rest) in enumerate(PLAN):
        s.tx_obj.session.start_c = None
        err = s.send("DE W4DQB/EXP", 20.0, on_s, False)
        if err:
            sys.exit(err)
        while s.tx_obj.session.start_c is None:
            time.sleep(0.01)
        t_on = now()
        on_air.set()
        while s.sending:
            time.sleep(0.1)
            if now() - t_on > on_s - 1:
                on_air.clear()
        start = round(s.tx_obj.session.start_c, 2)
        rec["overs"].append(dict(sender=name, t_on=t_on, t_off=round(t_on + on_s, 2), start_c=start, model=None))
        summary = s.tx_obj.session.summary
        print(f"[{now():6.1f} s] over {i + 1}/{len(PLAN)}: {on_s:g} s from {start:.1f} C, tinySA {sum(x[0] >= t_on for x in rec['sa'])}, "
              f"ended {summary['reason']}, slips {summary['slips']}", flush=True)
        end = time.monotonic() + rest
        while True:
            rec["temps"].append([now(), name, round(s.chip_temperature(), 2)])
            json.dump(rec, open(out, "w"))
            if time.monotonic() >= end:
                break
            time.sleep(min(5.0, max(0.0, end - time.monotonic())))
finally:
    stop.set()
    th.join(10)
    s.close()
    for cmd in ("rbw 3", f"sweep {sweep[0]} {sweep[1]} {sweep[2] if len(sweep) > 2 else ''}", "resume"):
        sa.ask(cmd)
