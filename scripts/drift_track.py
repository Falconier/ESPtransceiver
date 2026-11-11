"""Measure frequency drift between two boards: one sends a steady carrier, the other logs where it lands, 4 times a second.

  python scripts/drift_track.py OUT.csv [PORT_A] [PORT_B] [ON_S] [OFF_S] [ORDER] [SETTLE_S]
      (default COM4 COM5, 180 s on, 60 s off, order BBAA, no settling)

Schedule: ORDER names the sender of each over (BBAA: B->A twice, then A->B twice), ON_S carrier, OFF_S rest after the first
over of each sender. SETTLE_S: both boards receive this long first, so that the receiver has warmed before it measures. Every over is a 700 Hz tone (a carrier at
dial + 700 Hz) followed by "DE W4DQB/EXP" in CW, on 2394.250 MHz. The CSV holds, per measurement: seconds since start,
which board sends, the carrier's offset from where it should be (Hz: the sender's error minus the receiver's), and its
level over the band's median (dB). Rows with no carrier (between overs) have an empty offset.
"""
import argparse
import csv
import sys
import threading
import time

import numpy as np

sys.path.insert(0, ".")
import espdr_fldigi as br                                        # noqa: E402
import trx_board                                                 # noqa: E402

TONE = 700.0
N = 1 << 14                                                      # 0.26 s at 62.5 ksps: 3.8 Hz bins, interpolated
STEP_S = 0.25
MIN_DB = 15.0


def station(port):
    a = argparse.Namespace(port=port, image="release/esp32-sdr-trx-trx-decim16.bin", dial=2394.250, rx_gain=0, rx_ppm=0.0,
                           tx_ppm=0.0, power=0.0, tone=TONE, space_shift=12000.0, wpm=20.0, lead=2.0, call="W4DQB/EXP",
                           monitor_device=None)
    return trx_board.Transceiver(a)


class Tap:
    """Keeps the newest N baseband samples a station receives (after its fine-offset and DC correction, before the AFC)."""
    def __init__(self, trx):
        self.buf = np.zeros(N, np.complex64)
        self.fresh = 0
        self.lock = threading.Lock()
        orig = trx.afc.process

        def process(z):
            with self.lock:
                last = z[-N:]
                self.buf = np.concatenate([self.buf[len(last):], last.astype(np.complex64)])
                self.fresh += len(last)
            return orig(z)
        trx.afc.process = process

    def measure(self):
        """(offset_hz, level_db) of the strongest line away from DC, or (None, level) when nothing stands out."""
        with self.lock:
            if self.fresh < N // 2:
                return None, 0.0
            self.fresh = 0
            z = self.buf.copy()
        p = np.abs(np.fft.fftshift(np.fft.fft(z * np.hanning(N)))) ** 2
        f = np.fft.fftshift(np.fft.fftfreq(N, 1 / br.RTL_RATE))
        band = (np.abs(f) < 25_000) & (np.abs(f) > 150)           # the LO leakage sits at DC
        idx = np.flatnonzero(band)
        k = idx[np.argmax(p[idx])]
        level = 10 * np.log10(p[k] / (np.median(p[idx]) + 1e-12))
        if level < MIN_DB:
            return None, level
        a, b, c = np.log(p[k - 1] + 1e-12), np.log(p[k] + 1e-12), np.log(p[k + 1] + 1e-12)
        d = 0.5 * (a - c) / (a - 2 * b + c)                        # parabolic peak interpolation on the Hann window
        return f[k] + d * (f[1] - f[0]) - TONE, level


def main():
    out = sys.argv[1]
    port_a = sys.argv[2] if len(sys.argv) > 2 else "COM4"
    port_b = sys.argv[3] if len(sys.argv) > 3 else "COM5"
    on_s = float(sys.argv[4]) if len(sys.argv) > 4 else 180.0
    off_s = float(sys.argv[5]) if len(sys.argv) > 5 else 60.0
    order = sys.argv[6] if len(sys.argv) > 6 else "BBAA"
    settle_s = float(sys.argv[7]) if len(sys.argv) > 7 else 0.0
    st = {"A": station(port_a), "B": station(port_b)}
    threads = [threading.Thread(target=s.start) for s in st.values()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for name, s in st.items():
        while not s.log.empty():
            print(f"{name}: {s.log.get()}")
    if not all(s.ready for s in st.values()):
        sys.exit("a board did not start")
    taps = {name: Tap(s) for name, s in st.items()}

    if settle_s:
        print(f"settling: both boards receive for {settle_s:g} s")
        time.sleep(settle_s)
    t0 = time.monotonic()
    rows = []
    plan = [(tx, "B" if tx == "A" else "A", off_s if i + 1 < len(order) and order[i + 1] == tx else 0)
            for i, tx in enumerate(order)]
    for tx, rx, rest in plan:
        err = st[tx].send("DE W4DQB/EXP", 20.0, on_s, False)
        if err:
            sys.exit(f"{tx}: {err}")
        time.sleep(0.5)
        print(f"[{time.monotonic() - t0:6.1f} s] {tx}->{rx}: {on_s:g} s carrier, then the ID")
        while st[tx].sending or rest > 0:
            if not st[tx].sending:
                rest -= STEP_S
            time.sleep(STEP_S)
            off, level = taps[rx].measure()
            t = time.monotonic() - t0
            rows.append((round(t, 2), f"{tx}->{rx}" if st[tx].sending else "", "" if off is None else round(off, 1),
                         round(level, 1)))
            if len(rows) % 40 == 0:
                print(f"[{t:6.1f} s] {tx}->{rx} {'on ' if st[tx].sending else 'off'} offset "
                      f"{'-' if off is None else f'{off:+.0f} Hz'}  {level:.0f} dB")
        for name, s in st.items():
            while not s.log.empty():
                print(f"  {name}: {s.log.get()}")
    for s in st.values():
        s.close()
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["t_s", "link", "offset_hz", "level_db"])
        w.writerows(rows)
    print(f"{len(rows)} rows -> {out}")


if __name__ == "__main__":
    main()
