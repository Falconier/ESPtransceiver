"""On-air check of auto net with both boards (about 4 minutes): where each over lands at the other station, without and with net.

  python scripts/net_air.py [PORT_A] [PORT_B]        (default COM4 COM5)

Every over is an 8 s carrier at the dial + 700 Hz followed by "DE W4DQB/EXP" in CW, on 2394.250 MHz, with the thermal
correction on. The receiving station's own AFC reads where it heard the over (Transceiver.heard_hz: Hz off where it belongs).
For each direction ("X nets onto Y"):
  Y sends;  X sends, net off (control: lands the crystals' difference off);  Y sends;  X sends, auto net (should land ~0);
  Y sends, auto net on both now (Y should stay put: within 1 kHz);  X sends (both on auto net: no leapfrogging).
"""
import sys
import threading
import time

sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track                                               # noqa: E402

ports = sys.argv[1:3] or ["COM4", "COM5"]
st = {"A": drift_track.station(ports[0]), "B": drift_track.station(ports[1])}
ts = [threading.Thread(target=s.start) for s in st.values()]
[t.start() for t in ts]
[t.join() for t in ts]
for s in st.values():
    if not s.ready:
        sys.exit("a board did not start: " + " / ".join(m for m in iter(lambda: s.log.get() if not s.log.empty() else None, None)))
time.sleep(3)


def over(tx, auto):
    rx = "B" if tx == "A" else "A"
    s = st[tx]
    s.auto_net = auto
    s.log.queue.clear()
    err = s.send("DE W4DQB/EXP", 20.0, 8.0, False)
    if err:
        sys.exit(f"{tx}: {err}")
    time.sleep(1.0)
    while s.sending:
        time.sleep(0.1)
    notes = [m for m in list(s.log.queue) if m.startswith("net")]
    time.sleep(1.0)
    h = st[rx].heard_hz()
    print(f"  {tx}->{rx} auto net {'on ' if auto else 'off'}  {tx} net {s.net_hz:+6.0f} Hz   {rx} heard it "
          + (f"{h:+6.0f} Hz off" if h is not None else "  (not heard)") + (f"   [{'; '.join(notes)}]" if notes else ""), flush=True)
    time.sleep(3.0)
    return h


results = {}
for x, y in (("A", "B"), ("B", "A")):
    for s in st.values():
        s.clear_net()
        s.auto_net = False
    print(f"{x} nets onto {y}:")
    over(y, False)
    control = over(x, False)
    over(y, False)
    netted = over(x, True)
    stay = over(y, True)
    again = over(x, True)
    results[x] = (control, netted, stay, again)

print("\nwhere the netting station lands at the other one (Hz off):")
for x, (control, netted, stay, again) in results.items():
    f = lambda v: f"{v:+.0f}" if v is not None else "-"                       # noqa: E731
    print(f"  {x}: without net {f(control)}, with net {f(netted)}; then the other on auto net {f(stay)}, {x} again {f(again)}")
for s in st.values():
    s.close()
