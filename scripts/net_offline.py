"""Offline check of auto net (no boards): a synthetic station is fed through Transceiver's DSP thread and AFC, then net() runs.

  python scripts/net_offline.py

A carrier OFF Hz from where it belongs (dial + tone) is generated as the board would deliver it (8-bit I/Q, LO minus RF). The
check: the station is heard OFF Hz off, net() moves receive and transmit by that much, and afterwards the same carrier is heard
about 0 Hz off. Also checks the clamp at the transmitter's reach, and that a frequency change clears the net.
"""
import argparse
import sys
import threading
import time

import numpy as np

sys.path.insert(0, ".")
import espdr_fldigi as br                                        # noqa: E402
import trx_board                                                 # noqa: E402

br.RTL_RATE = br.DECIM_RATES[trx_board.DECIM]
RATE = br.RTL_RATE


def station():
    a = argparse.Namespace(tone=700.0, wpm=12.0, dial=2394.250, space_shift=12000.0, power=0.0, tx_ppm=0.0, rx_ppm=0.0,
                           net="auto", monitor_device=None)
    r = trx_board.Transceiver(a)
    r.afc = br.RxAfc(a.tone, space_hz=a.space_shift)
    r.demod = br.UsbDemod()
    t = br.Transmitter.__new__(br.Transmitter)
    t.power_db, t.tone_hz, t.ppm, t.space_hz = a.power, a.tone, a.tx_ppm, 0.0
    t.set_dial(a.dial * 1e6, a.space_shift)
    r.tx_obj, r.space_hz = t, t.space_hz
    r.ready = True
    threading.Thread(target=r._dsp_loop, daemon=True).start()
    return r


def feed(r, rf_off_hz, seconds, fine_hz=37.0):
    """`rf_off_hz`: the carrier against the dial (Hz). The board's LO sits fine_hz above the dial; it delivers LO minus RF."""
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    rng = np.random.default_rng(1)
    z = 40 * np.exp(-2j * np.pi * (rf_off_hz - fine_hz) * t) + 3 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    iq = np.empty(2 * n, np.int8)
    iq[0::2], iq[1::2] = np.clip(np.round(z.real), -127, 127), np.clip(np.round(z.imag), -127, 127)
    step = 2048
    for i in range(0, 2 * n, step):
        r.packets.put((iq[i:i + step].tobytes(), 1, fine_hz))
        time.sleep(step / 2 / RATE / 4)                          # 4x real time
    while not r.packets.empty():
        time.sleep(0.05)
    time.sleep(0.3)


def drain(r):
    out = []
    while not r.log.empty():
        out.append(r.log.get_nowait())
    return out


ok = True


def check(name, cond, detail):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {name}: {detail}")


for off in (-3100.0, 2400.0, -9000.0):
    r = station()
    feed(r, 700 + off, 6)
    h = r.heard_hz()
    check(f"heard {off:+.0f}", h is not None and abs(h - off) < 30, f"heard {h}")
    note = r.net()
    check(f"net {off:+.0f}", note is None and abs(r.net_hz - off) < 30, f"net {r.net_hz:+.0f} Hz, tx offset {r.tx_obj.offset_hz:+.0f}, "
          f"spaces {r.tx_obj.space_hz:+.0f}; {drain(r)}")
    feed(r, 700 + off, 6)
    h = r.heard_hz()
    check(f"after net {off:+.0f}", h is not None and abs(h) < 30, f"heard {h}")
    r.stopping.set()

r = station()                                                    # past the reach upwards: clamped
lo, hi = r._net_limits()
note = r.set_net(8000.0)
check("clamp", r.net_hz == hi and note is None, f"limits {lo:+.0f} .. {hi:+.0f} Hz, net {r.net_hz:+.0f}; {drain(r)}")
edge = r.tx_obj.offset_hz + 700
check("tone inside reach", abs(edge) <= 19226 - 500 + 1, f"tone at {edge:+.0f} Hz from the LO")
r.set_frequency(2394.300)
check("new frequency clears", r.net_hz == 0.0, f"net {r.net_hz}")
r.stopping.set()
print("all passed" if ok else "FAILURES")
sys.exit(0 if ok else 1)
