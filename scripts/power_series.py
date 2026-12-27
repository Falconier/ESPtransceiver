"""Measures a board's transmit level against its gain code with a tinySA Ultra (tinySA-App disconnected; about 100 s per run).

  python scripts/power_series.py PORT OUT.json

One over on 2394.250 MHz + 700 Hz: a carrier that alternates between code 64 (strongest) and each code 67 .. 127 in steps of
three, twice through (up, then down), STEP_S each, then "DE W4DQB/EXP" in CW. Between antennas the level fades by several dB, so
every code is taken against the code-64 steps just before and after it. The board's output power itself cannot be had this way
(printed antennas, unknown path): the result is each code's level against the strongest.
"""
import json
import queue
import sys
import threading
import time

import numpy as np

sys.path.insert(0, "scripts")
sys.path.insert(0, ".")
import drift_track as dt                                         # noqa: E402
import espdr_fldigi as br                                        # noqa: E402
import tinysa_beacon                                             # noqa: E402
from espdr import txlink, txmodes                                # noqa: E402

STEP_S = 0.9
CODES = list(range(64, 128, 3))
SEQ = [x for c in CODES[1:] + CODES[:0:-1] for x in (64, c)] + [64]
MARGIN_S = 0.06


def main():
    port, out = sys.argv[1:3]
    sa = tinysa_beacon.TinySA()
    sweep = sa.ask("sweep").split()
    sa.ask("attenuate 0")                                        # fixed: automatic attenuation would step with the level
    st = dt.station(port)
    st.start()
    if not st.ready:
        sys.exit("the board did not start: " + " / ".join(list(st.log.queue)))
    tx, s = st.tx_obj, st.tx_obj.session
    centre = 2394.2507e6
    try:
        q = queue.Queue()
        n = int(STEP_S * br.TX_RATE)
        for c in SEQ:
            q.put(txmodes.pack(np.full(n, (tx.offset_hz + dt.TONE) / txmodes.Q4_HZ), np.full(n, c)))
        keyer = br.CwKeyer(tx.offset_hz, 0.0, dt.TONE, tx.space_hz)
        audio = np.concatenate([np.zeros(4000), br.morse_audio("DE W4DQB/EXP", wpm=20, tone=dt.TONE)])
        for i in range(0, len(audio), 160):
            q.put(keyer.process(audio[i:i + 160]))
        q.put(None)
        st.sending = True
        st.hold.set()
        if not st.idle.wait(5):
            sys.exit("the receiver did not stop")
        s.configure(tx.lo_hz, br.TX_RATE, limit_s=600)
        s.begin(expect_word=txlink.lo_word(tx.lo_hz))
        on = []

        def status(ev):
            if ev["carrier"] and not on:
                on.append(time.monotonic())
        th = threading.Thread(target=lambda: s.stream(q, target_fill=br.TX_FILL, on_status=status))
        th.start()
        while not on:
            time.sleep(0.005)
        f, p = sa.scan(centre, 20e3, 41, 1)
        last = tinysa_beacon.peak(f, p)[0]
        reads = []
        while time.monotonic() - on[0] < STEP_S * len(SEQ):
            t_a = time.monotonic() - on[0]
            f, p = sa.scan(last, 3e3, 7, 3)                      # all inside the filter: quick, and the drift hardly matters
            t_b = time.monotonic() - on[0]
            dbm = float(np.sort(p)[-3:].mean())
            hz = float(f[np.argmax(p)])
            reads.append([t_a, t_b, hz - centre, dbm])
            last += 0.2 * np.clip(hz - last, -500, 500)
        th.join()
        summary = s.summary
    finally:
        st.sending = False
        st.hold.clear()
        st.close()
        for c in ("attenuate auto", "rbw auto", f"sweep {sweep[0]} {sweep[1]}", "resume"):
            sa.ask(c)
    level = []
    for i, c in enumerate(SEQ):
        r = [x[3] for x in reads if x[0] > i * STEP_S + MARGIN_S and x[1] < (i + 1) * STEP_S - 0.02]
        level.append(float(np.median(r)) if r else None)
    print(f"{st.mac} from {s.start_c:.1f} C: {len(reads)} readings, ended {summary}")
    L = np.array(level, float)
    rel = {c: [] for c in CODES[1:]}
    for i in range(1, len(SEQ) - 1, 2):
        rel[SEQ[i]].append(L[i] - np.nanmean([L[i - 1], L[i + 1]]))
    ref = L[::2]
    print(f"code 64 itself: {np.nanmin(ref):.1f} .. {np.nanmax(ref):.1f} dBm at the tinySA")
    print("code   up    down   mean   built-in curve   difference")
    for c, (a, b) in rel.items():
        k = float(txmodes.db_of_code(c) - txmodes.db_of_code(64))
        print(f"{c:4d} {a:6.1f} {b:6.1f} {(a + b) / 2:6.1f} {k:12.1f} {(a + b) / 2 - k:12.1f}")
    json.dump(dict(mac=st.mac, start_c=s.start_c, codes=SEQ, level_dbm=level, reads=reads, summary=summary,
                   relative_db={str(c): v for c, v in rel.items()}), open(out, "w"))

if __name__ == "__main__":
    main()
