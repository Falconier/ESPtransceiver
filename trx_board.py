"""One ESP32-S3 board as a half-duplex CW transceiver, over one USB link.

The esp32-sdr-trx transmitter image also holds the narrowband receiver (build flags 3) and sets the receiver up again after every
transmission, so one board can do both. Built with decimation 16 (release/esp32-sdr-trx-trx-decim16.bin) it streams 62.5 ksps,
which Windows' USB serial driver carries without loss.

Receive: a thread keeps the board streaming (nb.Link.run) and only queues the packets; a second thread does the DSP: conjugate (the
radio delivers LO minus RF), DC removal, the LO's fine offset, then espdr_fldigi's AFC and USB demodulator, then the CW decoder and
the speaker monitor. Transmit: the receive stream is stopped, a transmitter session runs on the same link, then receiving resumes.
The session reads the chip's temperature first and, with a model file for the board, cancels its thermal drift (thermal_tx).
A model measured against a tinySA (kind "sa") also corrects the crystal's fixed error in both directions and the receiver's
drift: its temperature is read after every transmission and then every RX_TEMP_S while nothing is being received.

Net: while the AFC is locked on a station, where it was heard is kept (its offset from where it would be with both crystals
exact: the other board's error minus this one's). net() moves this station's receive and transmit together by that much, like
tuning a VFO onto the station, so the reply goes out where the other station listens and this board's crystal error cancels. With
auto net on, that happens at the start of each transmission (not a beacon's) when a station was heard in the last 30 s at least
1 kHz off. Only the station that nets moves: the other then hears it within its drift (a few hundred Hz) and stays, so two
stations meet in one exchange instead of chasing each other's drift.

The class offers what espdr_cw_tk.Window uses, so that window can drive it.
"""
import collections
import queue
import threading
import time

import numpy as np

import espdr_fldigi as br
import hell
import olivia
import olivia_rx
import power_tx
import thermal_tx
from cw_decoder import CwDecoder
from espdr import board, nb, txlink, txmodes

DECIM = 16
DC_TAU_S = 0.5
BAND_MHZ = (2300.005, 2449.995)
NET_MAX_AGE_S = 30.0     # net only on a station heard within this long
NET_SPAN_S = 2.0         # ... at the median of where it was in the last 2 s it was heard
NET_MIN_S = 1.0          # ... after it was heard for at least 1 s
RX_TEMP_S = 30.0         # between readings of the chip's temperature while receiving (each interrupts reception briefly) ...
RX_TEMP_MAX_S = 300.0    # ... put off while a signal is there, but not longer than this
NET_EDGE_HZ = 500.0      # what a netted transmission keeps free of the records' reach (the thermal correction shares the rest)
NET_DEADBAND_HZ = 1000.0 # auto net leaves a station closer than this alone: that much is drift between overs (the AFC follows
                         # it), and netting on it would only walk the frequency, both stations chasing each other's residual


def esp_ports():
    """Native USB ports of ESP32-S3 boards: [(port, serial number = chip MAC)]."""
    from serial.tools import list_ports
    return sorted((p.device, p.serial_number or "") for p in list_ports.comports() if (p.vid, p.pid) == board.NATIVE)


class Transceiver:
    def __init__(self, args):
        self.a = args
        self.text = queue.Queue()
        self.log = queue.Queue()
        self.decoder = CwDecoder(rate=br.AUDIO_RATE, tone=args.tone, wpm=args.wpm, emit=self.text.put)
        self.dial_mhz = args.dial
        self.volume = 0.5
        self.monitor = None
        self.link = None
        self.rx = self.tx = None                 # both set to self once running (the window checks them)
        self.afc = None
        self.ready = False
        self.sending = False
        self.stopping = threading.Event()
        self.hold = threading.Event()            # set while transmitting: the receive loop leaves link.run and waits
        self.idle = threading.Event()            # set while the receive loop is outside link.run
        self.restart = False                     # retune: leave link.run once, reconfigure
        self.packets = queue.Queue(maxsize=2000)
        self.space_hz = 0.0
        self.mode = "cw"                         # "cw" or "hell" (Feld Hellschreiber)
        self.hell_cols = queue.Queue()           # received Hell image columns for the window
        self.hell_rx = hell.HellRx(rate=br.AUDIO_RATE, tone=args.tone, emit=self.hell_cols.put)
        self.olivia_rx = None                    # olivia_rx.OliviaRx in the Olivia modes
        self.beacon_stop = None                  # threading.Event while a beacon runs
        self.base_ppm = 0.0                      # the crystal's fixed error, from the board's model
        self.rx_thermal = None                   # the receiver's drift correction (thermal_tx.RxThermal), with an "sa" model
        self.sent_from = None                    # start temperature of the transmission since the last reading
        self.net_hz = 0.0                        # receive and transmit moved this far from the dial (net)
        self.auto_net = getattr(args, "net", "off") == "auto"
        self.heard = collections.deque(maxlen=400)   # (time, Hz off) while the AFC is locked on a station

    # -- start
    def start(self):
        a = self.a
        try:
            br.RTL_RATE = br.DECIM_RATES[DECIM]
            self.log.put(f"loading the transceiver firmware on {a.port} (about 8 s) ...")
            board.ensure(board.TX, port=a.port, native=True, load="always", image=a.image, log=lambda m: None)
            self.link = nb.open_link(a.port)
            self.afc = br.RxAfc(a.tone, space_hz=abs(a.space_shift))
            self.demod = br.UsbDemod()
            self.tx_obj = self._make_transmitter()
            self.rx = self.tx = self
            threading.Thread(target=self._rx_loop, daemon=True).start()
            threading.Thread(target=self._dsp_loop, daemon=True).start()
            self.ready = True
            self.log.put(f"{a.port}: receiving on {self.dial_mhz:.3f} MHz")
        except (RuntimeError, SystemExit, OSError, board.BoardError) as e:
            self.log.put(f"start failed: {e}")

    def _make_transmitter(self):
        """A br.Transmitter on this board's open link (its constructor would open the port a second time)."""
        if not br.cli_tx._licence_accepted():
            raise RuntimeError("transmitting needs the espdr-tx licence confirmation (espdr-tx --accept-licence, once)")
        t = br.Transmitter.__new__(br.Transmitter)
        self.mac = dict(esp_ports()).get(self.a.port, "")
        mode = getattr(self.a, "thermal", "auto")
        params = thermal_tx.load_model(self.mac) if mode == "auto" else None
        self.base_ppm = thermal_tx.base_ppm(params)
        self.rx_thermal = thermal_tx.RxThermal(params) if self.base_ppm else None
        power, real_db = power_tx.setting(self.mac, self.a.power)     # by the board's own power curve, if it has one
        if self.a.power:
            self.log.put(f"{self.a.port}: power {self.a.power:g} dB asked for, {real_db:.1f} dB set")
        t.power_db, t.tone_hz, t.ppm, t.space_hz = power, self.a.tone, self.a.tx_ppm + self.base_ppm, 0.0
        t.set_dial(self.dial_mhz * 1e6, self.a.space_shift)
        t.session = thermal_tx.ThermalSession(self.link, params, log=self.log.put)
        if params is not None:
            self.log.put(f"{self.a.port}: thermal model {thermal_tx.model_path(self.mac)}"
                         + (f", crystal {self.base_ppm:+.2f} ppm" if self.base_ppm else ""))
        self.space_hz = t.space_hz
        return t

    # -- receive
    def _rx_loop(self):
        a = self.a
        while not self.stopping.is_set():
            if self.hold.is_set():
                if self.sending and self.tx_obj.session.start_c is not None:
                    self.sent_from = self.tx_obj.session.start_c
                self.idle.set()
                time.sleep(0.05)
                continue
            self.idle.clear()
            freq = self.dial_mhz * 1e6
            self.restart = False
            ppm = a.rx_ppm + self.base_ppm
            try:
                self.link.ser.timeout = 0.05
                if self.rx_thermal is not None and time.monotonic() - self.rx_thermal.t > 1.0:
                    self._read_temperature()
                lo = nb.configure_receiver(self.link, int(round(freq / (1 + ppm * 1e-6))), DECIM, nb.FORMATS["cs8"],
                                           getattr(a, "rx_shift", 4), a.rx_gain)
                self.fine_hz = lo * (1 + ppm * 1e-6) - freq
                self.link.run(0, lambda h, p: self._queue(p, h["format"]),
                              stop_flag=lambda: self.stopping.is_set() or self.hold.is_set() or self.restart or self._temperature_due())
            except Exception as e:                               # noqa: BLE001 - keep receiving; shown in the window
                self.log.put(f"receive: {e}; retrying")
                time.sleep(1.0)
        self.idle.set()

    def _read_temperature(self):
        """Reads the chip's temperature for the receiver's correction (only while the link is free: not receiving or sending)."""
        c = self.tx_obj.session.chip_temperature()
        self.rx_thermal.reading(c, time.monotonic(), self.sent_from)
        self.sent_from = None
        return c

    def _temperature_due(self):
        if self.rx_thermal is None:
            return False
        age = time.monotonic() - self.rx_thermal.t
        return age > RX_TEMP_MAX_S or (age > RX_TEMP_S and not self.afc.locked)

    def _queue(self, payload, fmt):
        try:
            self.packets.put_nowait((payload, fmt, getattr(self, "fine_hz", 0.0)))
        except queue.Full:
            pass

    def _dsp_loop(self):
        rate = br.RTL_RATE
        dc = None
        phase = 0.0
        while not self.stopping.is_set():
            try:
                parts = [self.packets.get(timeout=0.2)]
            except queue.Empty:
                continue
            while len(parts) < 40 and not self.packets.empty():     # batch up to ~80 ms
                parts.append(self.packets.get_nowait())
            fine = parts[-1][2] - self.net_hz                 # the LO's fine offset, and the net: the dial moves by net_hz
            if self.rx_thermal is not None:                   # and where the LO really is at the chip's temperature
                fine += self.rx_thermal.shift_hz(time.monotonic(), self.dial_mhz * 1e6)
            self.afc.dc_hz = fine                             # the LO leakage (DC before this mixing) ends up there
            z = np.concatenate([self._iq(p, f) for p, f, _ in parts])
            z = np.conj(z)
            m = z.mean()
            dc = m if dc is None else dc + min(1.0, len(z) / (DC_TAU_S * rate)) * (m - dc)
            z = z - dc
            if abs(fine) > 0.5:
                w = 2 * np.pi * fine / rate
                z = z * np.exp(1j * (phase + w * np.arange(len(z))))
                phase = (phase + w * len(z)) % (2 * np.pi)
            zc = self.afc.process(z)
            audio = self.demod.process(zc)
            if self.afc.locked and not self.sending:
                off = self.afc.shift
                orx = self.olivia_rx
                if self.mode.startswith("olivia-") and orx is not None:
                    if not orx.locked:
                        off = None
                    else:
                        off += orx.df                         # the Olivia receiver's own correction on top of the AFC's
                if off is not None:
                    self.heard.append((time.monotonic(), off, self.afc.level / self.afc.floor))
            if self.mode == "hell":
                self.hell_rx.process(audio)
            elif self.mode.startswith("olivia-"):
                orx = self.olivia_rx
                if orx is not None:
                    orx.process(zc)                           # complex baseband: room for kHz of drift (the audio band is not)
            else:
                self.decoder.process(audio)
            mon = self.monitor
            if mon is not None:
                mon.write((audio * self.volume).astype(np.float32))

    @staticmethod
    def _iq(payload, fmt):
        if fmt == 1:
            a = np.frombuffer(payload, dtype=np.int8).astype(np.float32)
        else:
            a = np.frombuffer(payload, dtype="<i2").astype(np.float32) / 256.0
        return a[0::2] + 1j * a[1::2]

    # -- controls (called from the window)
    def set_monitor(self, on):
        if on and self.monitor is None:
            try:
                self.monitor = br.AudioOut(br.find_device(self.a.monitor_device, False) if self.a.monitor_device else None)
            except Exception as e:                               # noqa: BLE001
                return f"monitor: {e}"
        elif not on and self.monitor is not None:
            m, self.monitor = self.monitor, None
            m.close()
        return None

    def set_mode(self, mode):
        if self.sending:
            return "wait until the transmission ends"
        self.mode = mode
        if mode.startswith("olivia-"):
            m = olivia.Mode(mode.split("-", 1)[1], center=self.a.tone)
            self.olivia_rx = olivia_rx.OliviaRx(m, rate=br.DECIM_RATES[DECIM], emit=self.text.put, complex_in=True,
                                                search=m.bw + 300)
        else:
            self.olivia_rx = None
        if self.afc is not None:                         # Olivia: lock on the lead tone, then hold (the tones would pull it)
            self.afc.hold_after_lock = mode.startswith("olivia-")
            self.afc.reset()
        return None

    def set_frequency(self, mhz):
        if self.sending:
            return "wait until the transmission ends"
        if not BAND_MHZ[0] <= mhz <= BAND_MHZ[1]:
            return f"outside {BAND_MHZ[0]:.3f} .. {BAND_MHZ[1]:.3f} MHz"
        if self.ready:
            try:
                self.tx_obj.set_dial(mhz * 1e6, abs(self.space_hz) or self.a.space_shift)
            except ValueError as e:
                return str(e)
            self.space_hz = self.tx_obj.space_hz
            self.afc.reset()
        self.dial_mhz = mhz
        self.net_hz = 0.0                                # a new frequency, a new station: the net starts over
        self.heard.clear()
        self.restart = True
        return None

    # -- net (receive and transmit onto the station heard)
    def heard_hz(self):
        """Where the station last heard is against this station's (netted) dial, in Hz, or None: not heard for at least
        NET_MIN_S within the last NET_MAX_AGE_S."""
        h = list(self.heard)
        if not h or time.monotonic() - h[-1][0] > NET_MAX_AGE_S:
            return None
        t_last = h[-1][0]
        run = [(t, f) for t, f, _ in h if t >= t_last - NET_SPAN_S]
        if run[-1][0] - run[0][0] < NET_MIN_S:
            return None
        return float(np.median([f for _, f in run]))

    def _net_limits(self):
        """How far the net may go each way: the transmitted tone must stay inside the records' reach (NET_EDGE_HZ to spare)."""
        t = self.tx_obj
        reach = txmodes.MAX_Q4 * txmodes.Q4_HZ - NET_EDGE_HZ
        half = olivia.Mode(self.mode.split("-", 1)[1], center=self.a.tone).bw / 2 if self.mode.startswith("olivia-") else 0.0
        mark = t.offset_hz - self.net_hz + self.a.tone              # where the tone would sit without any net
        return -reach - (mark - half), reach - (mark + half)

    def set_net(self, hz):
        """Moves receive and transmit to `hz` from the dial (clamped to what the transmitter reaches). Returns a note or None."""
        if self.sending:
            return "wait until the transmission ends"
        lo, hi = self._net_limits()
        want = hz
        hz = float(min(max(hz, lo), hi))
        try:
            self.tx_obj.set_dial(self.dial_mhz * 1e6 + hz, abs(self.space_hz) or self.a.space_shift)
        except ValueError as e:
            return f"net {want:+.0f} Hz: {e}"
        self.space_hz = self.tx_obj.space_hz
        moved = hz - self.net_hz
        self.net_hz = hz
        self.heard.clear()
        self.afc.reset()
        self.log.put(f"net {hz:+.0f} Hz ({moved:+.0f} Hz)" + (f"; {want:+.0f} Hz is past the transmitter's reach" if hz != want else ""))
        return None

    def net(self):
        """Nets on the station heard last (see heard_hz). Returns a note or None."""
        off = self.heard_hz()
        if off is None:
            return "no station heard in the last %.0f s" % NET_MAX_AGE_S
        return self.set_net(self.net_hz + off)

    def clear_net(self):
        return self.set_net(0.0)

    def _auto_net(self):
        off = self.heard_hz()
        if self.auto_net and off is not None and abs(off) >= NET_DEADBAND_HZ:
            note = self.net()
            if note:
                self.log.put(note)

    def send(self, text, wpm, lead_s, shift_spaces):
        if not self.ready:
            return "not ready"
        if self.sending:
            return "already transmitting"
        self._auto_net()
        self.sending = True
        threading.Thread(target=self._send, args=(text, wpm, lead_s, shift_spaces), daemon=True).start()
        return None

    def _send(self, text, wpm, lead_s, shift_spaces):
        if self.mode.startswith("olivia-"):
            return self._send_olivia(text, lead_s)
        rate, tone = br.TX_RATE, self.a.tone
        parts = []
        if lead_s:
            t = np.arange(int(lead_s * rate)) / rate
            parts.append(0.5 * np.minimum(1, np.minimum(t, t[::-1]) / 0.005) * np.sin(2 * np.pi * tone * t))
            if text:
                parts.append(np.zeros(rate // 2))
        hell_mode = self.mode == "hell"
        if text:
            parts.append(hell.audio(text, tone=tone, rate=rate) if hell_mode else br.morse_audio(text, wpm=wpm, tone=tone))
        audio = np.concatenate(parts)
        self.tx_obj.env_taps = 8 if hell_mode else 40      # Hell's 4 ms elements need a 1 ms envelope window
        self.hold.set()
        try:
            if not self.idle.wait(5.0):
                raise RuntimeError("the receiver did not stop")
            self.tx_obj.space_hz = self.space_hz if shift_spaces else 0.0
            what = (f"Feld Hell {text!r}" if hell_mode else f"{text!r} at {wpm:g} WPM") if text else f"{lead_s:g} s tone"
            self.log.put(f"TX {self.dial_mhz:.3f} MHz{self._net_note()}: {what}")
            self.tx_obj.transmit((audio[i:i + 160] for i in range(0, len(audio), 160)), threading.Event())
        except Exception as e:                                   # noqa: BLE001 - shown in the window
            self.log.put(f"transmit failed: {e}")
        finally:
            self.afc.reset()
            self.sending = False
            self.hold.clear()

    def _send_olivia(self, text, lead_s):
        """Olivia goes out as records (one tone per symbol, exact average frequencies), always after a lead tone: the
        receiver's AFC locks on it and then holds."""
        name = self.mode.split("-", 1)[1]
        m = olivia.Mode(name, center=self.a.tone)
        t = self.tx_obj
        try:
            reach = txmodes.MAX_Q4 * txmodes.Q4_HZ
            edge = max(abs(t.offset_hz + m.tone_hz(0)), abs(t.offset_hz + m.tone_hz(m.tones - 1)))
            if edge > reach:
                raise RuntimeError(f"Olivia {name} does not fit here: the band reaches {edge:.0f} Hz from the LO, records {reach:.0f}")
            recs = m.tx_records(text, t.offset_hz, txmodes.peak_code(t.power_db), lead_s=lead_s or 2.0, rate=br.TX_RATE)
            self.hold.set()
            if not self.idle.wait(5.0):
                raise RuntimeError("the receiver did not stop")
            what = f"Olivia {name} {text!r}, {len(recs) / br.TX_RATE:.1f} s" if text else f"{lead_s or 2.0:g} s tone"
            self.log.put(f"TX {self.dial_mhz:.3f} MHz{self._net_note()}: {what}")
            s = t.session
            s.configure(t.lo_hz, br.TX_RATE, limit_s=600)
            s.begin(expect_word=txlink.lo_word(t.lo_hz))
            q = queue.Queue()
            for i in range(0, len(recs), 800):
                q.put(recs[i:i + 800])
            q.put(None)
            summary = s.stream(q, target_fill=br.TX_FILL)
            br.log(f"TX: off ({txlink.END_REASONS.get(summary['reason'], summary['reason'])}; underruns {summary['underruns']})")
        except Exception as e:                                   # noqa: BLE001 - shown in the window
            self.log.put(f"transmit failed: {e}")
        finally:
            self.afc.reset()
            self.sending = False
            self.hold.clear()

    # -- Olivia, typed live (as in fldigi)
    def start_live(self, lead_s=2.0):
        """Starts an Olivia transmission that sends what set_pending() offers, block by block (one block carries 3 or 4
        characters in 2.048 s; idle blocks of NUL go out while nothing is typed). end_live() ends it once the typed text is
        out, abort_live() at once."""
        if not self.ready:
            return "not ready"
        if self.sending:
            return "already transmitting"
        if not self.mode.startswith("olivia-"):
            return "live transmit is for the Olivia modes"
        self._auto_net()
        self.sending = True
        self.live_lock = threading.Lock()
        self.live_text, self.live_base, self.live_sent = "", 0, 0
        self.live_end, self.live_abort = threading.Event(), threading.Event()
        threading.Thread(target=self._live, args=(lead_s or 2.0,), daemon=True).start()
        return None

    def set_pending(self, text, base):
        """The window's unsent text; `base`: how many characters of this transmission it had seen as sent when it took it."""
        with self.live_lock:
            self.live_text, self.live_base = text, base

    def _take(self, n):
        with self.live_lock:
            avail = self.live_text[max(0, self.live_sent - self.live_base):]
            chars = avail[:n]
            self.live_sent += len(chars)
            return chars

    def end_live(self):
        if self.sending and getattr(self, "live_end", None) is not None:
            self.live_end.set()

    def abort_live(self):
        if self.sending and getattr(self, "live_abort", None) is not None:
            self.live_abort.set()

    def _live(self, lead_s):
        name = self.mode.split("-", 1)[1]
        m = olivia.Mode(name, center=self.a.tone)
        t = self.tx_obj
        try:
            reach = txmodes.MAX_Q4 * txmodes.Q4_HZ
            edge = max(abs(t.offset_hz + m.tone_hz(0)), abs(t.offset_hz + m.tone_hz(m.tones - 1)))
            if edge > reach:
                raise RuntimeError(f"Olivia {name} does not fit here: the band reaches {edge:.0f} Hz from the LO, records {reach:.0f}")
            rs = m.record_stream(t.offset_hz, txmodes.peak_code(t.power_db), rate=br.TX_RATE)
            self.hold.set()
            if not self.idle.wait(5.0):
                raise RuntimeError("the receiver did not stop")
            self.log.put(f"TX {self.dial_mhz:.3f} MHz{self._net_note()}: Olivia {name}, live (RX or Ctrl+R ends, Esc aborts)")
            s = t.session
            s.configure(t.lo_hz, br.TX_RATE, limit_s=600)
            s.begin(expect_word=txlink.lo_word(t.lo_hz))
            q = queue.Queue()
            q.put(rs.lead(lead_s))

            def feed():
                # One block waits in the queue while the stream sends the one before: text typed reaches the air within one
                # to two blocks (2-4 s), and the next block is built just in time from what is typed by then.
                while not self.live_abort.is_set():
                    if q.qsize():
                        time.sleep(0.05)
                        continue
                    chars = self._take(m.bits)
                    if not chars and self.live_end.is_set():
                        break
                    q.put(rs.block(chars))
                q.put(None)

            threading.Thread(target=feed, daemon=True).start()
            summary = s.stream(q, target_fill=br.TX_FILL, stop=self.live_abort)
            br.log(f"TX: off ({txlink.END_REASONS.get(summary['reason'], summary['reason'])}; underruns {summary['underruns']})")
            if summary["reason"] != 0 and not self.live_abort.is_set():
                self.log.put(f"transmission ended: {txlink.END_REASONS.get(summary['reason'], summary['reason'])}")
        except Exception as e:                                   # noqa: BLE001 - shown in the window
            self.log.put(f"transmit failed: {e}")
        finally:
            self.live_abort.set()
            self.afc.reset()
            self.sending = False
            self.hold.clear()

    def _net_note(self):
        return f" net {self.net_hz:+.0f} Hz" if self.net_hz else ""

    # -- CW beacon
    def beacon_cycle(self, text, wpm, period_s, rate=None):
        """One beacon cycle as keyer audio: the ID in CW, then a steady carrier to the end of `period_s`."""
        rate, tone = rate or br.TX_RATE, self.a.tone
        ident = br.morse_audio(text, wpm=wpm, tone=tone)
        ident = np.concatenate([np.zeros(6 * int(rate * 1.2 / wpm)), ident])   # a word space after the carrier (morse_audio adds one unit)
        n = int(period_s * rate) - len(ident)
        if n < 2 * rate:
            raise ValueError(f"the ID takes {len(ident) / rate:.1f} s: the period must be at least 2 s longer")
        ramp = np.minimum(1.0, np.minimum(np.arange(n), np.arange(n)[::-1]) / (0.005 * rate))   # 5 ms edges
        carrier = 0.5 * ramp * np.sin(2 * np.pi * tone * np.arange(n) / rate)
        return np.concatenate([ident, carrier])

    def start_beacon(self, text, wpm, period_s, shift_spaces):
        """Transmits beacon cycles back to back until stop_beacon(). Receiving pauses meanwhile (half duplex)."""
        if not self.ready:
            return "not ready"
        if self.sending:
            return "already transmitting"
        try:
            cycle = self.beacon_cycle(text, wpm, period_s)
        except ValueError as e:
            return str(e)
        self.sending = True
        self.beacon_stop = threading.Event()
        threading.Thread(target=self._beacon, args=(cycle, text, wpm, period_s, shift_spaces, self.beacon_stop), daemon=True).start()
        return None

    def stop_beacon(self):
        if self.beacon_stop is not None:
            self.beacon_stop.set()

    def _beacon(self, cycle, text, wpm, period_s, shift_spaces, stop):
        def blocks():
            i = 0
            while not stop.is_set():
                yield cycle[i:i + 160]
                i = i + 160 if i + 160 < len(cycle) else 0
        self.hold.set()
        try:
            if not self.idle.wait(5.0):
                raise RuntimeError("the receiver did not stop")
            self.tx_obj.space_hz = self.space_hz if shift_spaces else 0.0
            self.tx_obj.env_taps = 40
            self.log.put(f"beacon on {self.dial_mhz:.3f} MHz: {text!r} at {wpm:g} WPM every {period_s:g} s")
            while not stop.is_set():                             # a session ends after 600 s: start the next one
                self.tx_obj.transmit(blocks(), stop)
        except Exception as e:                                   # noqa: BLE001 - shown in the window
            self.log.put(f"beacon failed: {e}")
        finally:
            self.beacon_stop = None
            self.afc.reset()
            self.sending = False
            self.hold.clear()
            self.log.put("beacon off")

    def chip_temperature(self):
        """The chip's temperature in degrees C (pauses receiving for the moment it takes; not while transmitting)."""
        if self.sending:
            raise RuntimeError("transmitting")
        self.hold.set()
        try:
            if not self.idle.wait(5.0):
                raise RuntimeError("the receiver did not stop")
            return self._read_temperature() if self.rx_thermal is not None else self.tx_obj.session.chip_temperature()
        finally:
            self.hold.clear()

    def close(self):
        self.stop_beacon()
        self.set_monitor(False)
        self.stopping.set()
        self.idle.wait(2.0)
        if self.link:
            try:
                self.link.ser.close()
            except Exception:                                    # noqa: BLE001
                pass
