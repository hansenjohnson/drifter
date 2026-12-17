"""The base station's live state: every buoy's stream and status, recorded, summarised and listened to.

Hub runs the stream Receiver (UDP 5600, fed by wfb_rx), and in its own thread:
  - records each unit's audio, timing, status.jsonl and stats.csv to the output directory, exactly
    as tdoa-stream-rx --out does (which it replaces on the base station)
  - writes metrics.csv: a row per unit per second with the radio link, audio stream, buoy health and
    distance from the base station, the same columns as the field test GUI's (tdoa.receive.metrics), so
    tdoa-linkreport reads it; and keeps wfb_rx's raw statistics in wfb/rx-port<N>.log, each line
    prefixed with the base station's time (wfb-rx.sh's own log starts afresh when it restarts)
  - keeps per-unit rates (packets/s, loss, latency) over the last few seconds
  - hands each unit's audio to its live listeners (the web app's audio websockets)
  - keeps the last hour of each unit's spectrogram and audio for the real-time listening page, or shows a
    simulated feed there instead (simulate.py; never recorded)
LinkTail follows wfb-rx.sh's per-port log for each buoy's radio statistics (signal, error correction).
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from ..receive.metrics import (METRICS_FIELDS, link_fields, position_fields, status_fields,
                              stream_fields)
from ..receive.rx import Block, Receiver, UnitRecorder, UnitStats
from ..common.status import describe_storage, wfb_radio
from . import audio as AU
from . import spectro as SP
from ..receive.wfbstats import LinkSecond, WfbReceiver
from .simulate import Simulator

LINK_LOST_S = 15.0       # nothing heard (audio or status) for this long: the radio link is down
RATE_INTERVAL_S = 2.0    # rates are updated this often ...
RATE_WINDOW_S = 10.0     # ... over this window: the radio's error correction delivers audio in bursts
STATS_CSV_INTERVAL_S = 60.0
METRICS_INTERVAL_S = 1.0  # metrics.csv: a row per unit this often, as the field test GUI
RX_CHANNEL_EVERY = 5      # look up the base station's own channel every this many metrics rows
GPS_MAX_AGE_S = 15.0
TRACK_LEN = 2000          # positions kept per unit: over an hour of statuses
TRACK_GAP_S = 60.0        # a unit's position is known this far from a fix


@dataclass
class Rates:
    t: float
    pkt_s: float
    loss: float           # fraction of packets lost (after the radio's error correction)
    late: int
    kbps: float
    latency_ms: float | None
    test_s: float


class LinkTail(threading.Thread):
    """Follows one buoy's wfb_rx statistics log (wfb-rx.sh writes rx-port<N>.log) for its radio link."""

    def __init__(self, path: str, radio_port: int, archive: str | None = None):
        """archive: also append every line here, prefixed with the time it was read."""
        super().__init__(daemon=True, name=f"link-{radio_port}")
        self.path = path
        self.parser = WfbReceiver("", radio_port)  # only its line parser (and its last hour of seconds)
        self.latest: LinkSecond | None = None
        self.latest_at = 0.0
        self.stop = threading.Event()
        self.archive = None
        if archive:
            os.makedirs(os.path.dirname(archive), exist_ok=True)
            self.archive = open(archive, "a", buffering=1)  # line buffered

    def feed(self, line: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if self.archive:
            text = line.rstrip("\n")
            self.archive.write(f"{now:.3f}\t{text}\n")
        s = self.parser.feed(line, now)
        if s is not None:
            self.latest, self.latest_at = s, s.t

    def catch_up(self, f) -> None:
        """Starting part way through the log: take the transmitter's FEC block size from its last SESSION
        line (wfb_rx only prints one when a session starts)."""
        last = None
        for line in f:
            if "\tSESSION\t" in line:
                last = line
        if last:
            self.parser.feed(last)

    def since(self, t: float) -> list[LinkSecond]:
        """The statistics reports read after time t."""
        return self.parser.since(t)

    def run(self) -> None:
        f, ino, pos = None, None, 0
        while not self.stop.is_set():
            try:
                st = os.stat(self.path)
                if f is None or st.st_ino != ino or st.st_size < pos:  # new or restarted (wfb-rx.sh truncates)
                    if f:
                        f.close()
                    f, ino = open(self.path), st.st_ino
                    pos = st.st_size if pos == 0 and self.latest is None else 0  # first time: from the end
                    if pos:
                        self.catch_up(f)
                    f.seek(pos)
                line = f.readline()
                if line.endswith("\n"):
                    pos = f.tell()
                    self.feed(line)
                    continue
                f.seek(pos)  # partial line: read it again when complete
            except OSError:
                f = None
            self.stop.wait(0.5)

    def summary(self, now: float) -> dict | None:
        s = self.latest
        if s is None or now - self.latest_at > LINK_LOST_S:
            return None
        return {"rssi": s.rssi[1] if s.rssi else None, "snr": s.snr[1] if s.snr else None, "frames": s.frames,
                "fec_recovered": s.fec_recovered, "lost": s.lost,
                "raw_loss": None if s.raw_loss is None else round(s.raw_loss, 3), "fec": s.fec, "mcs": s.mcs}


class Listener:
    """One live listener's messages (audio: int16 PCM chunks; spectrograms: packed columns), the oldest
    dropped if it falls behind."""

    def __init__(self, loop: asyncio.AbstractEventLoop, maxsize: int = 200):
        self.loop = loop
        self.q: asyncio.Queue[bytes | str] = asyncio.Queue(maxsize)

    def put(self, pcm: bytes | str) -> None:  # on the event loop
        if self.q.full():
            self.q.get_nowait()
        self.q.put_nowait(pcm)


class Hub:
    def __init__(self, expected: list[str], out_dir: str | None, wfb_log_dir: str | None = None,
                 port: int = 5600, bind: str = "0.0.0.0", latency_s: float = 6.0,
                 spectro_history_s: float = SP.HISTORY_S):
        self.expected = list(expected)
        self.out_dir = out_dir
        self.rx = Receiver(port, bind, latency_s)
        self.recorders: dict[str, UnitRecorder] = {}
        self.rates: dict[str, Rates] = {}
        self.last_audio: dict[str, float] = {}   # unit -> arrival of its latest received audio
        self.fs: dict[str, float] = {}
        self.listeners: dict[str, set[Listener]] = {}
        self.spectro: dict[str, SP.UnitSpectrogram] = {}  # every unit's live spectrogram and its history
        self.audio: dict[str, AU.UnitAudio] = {}  # and its audio, on the same time axis and as far back
        self.spectro_history_s = spectro_history_s
        self.watchers: set[Listener] = set()  # the real-time listening pages: every unit's new columns
        self.sim: Simulator | None = None     # the simulated feed, changed only by the hub thread ...
        self._sim_next: queue.Queue[tuple[Simulator | None, threading.Event]] = queue.Queue()  # ... on request
        self._sim_lock = threading.Lock()
        self.track: dict[str, deque[tuple[float, float, float]]] = {}  # unit -> recent (time, lat, lon)
        self.reachable: dict[str, tuple[bool, float]] = {}  # unit -> (ssh port open, when checked); control.py
        self.links: dict[str, LinkTail] = {}
        if wfb_log_dir:
            for u in self.expected:
                if u.isdigit():
                    self.links[u] = LinkTail(os.path.join(wfb_log_dir, f"rx-port{u}.log"), int(u),
                                             os.path.join(out_dir, "wfb", f"rx-port{u}.log") if out_dir else None)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.status_f = self.stats_f = self.stats_w = self.metrics_f = self.metrics_w = None
        self.rx_gps = None  # the base station's GPS (status.GpsdWatcher), for each buoy's distance
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            self.status_f = open(os.path.join(out_dir, "status.jsonl"), "a")
            self.stats_f = open(os.path.join(out_dir, "stats.csv"), "a", newline="")
            self.stats_w = csv.writer(self.stats_f)
            if self.stats_f.tell() == 0:
                self.stats_w.writerow(["time", "unit", "received", "lost", "late", "duplicate", "gap_samples",
                                       "sessions", "kbps", "latency_ms_median", "latency_ms_max", "test"])
            self.metrics_f = open(self._metrics_path(out_dir), "a", newline="")
            self.metrics_w = csv.DictWriter(self.metrics_f, fieldnames=METRICS_FIELDS, extrasaction="ignore")
            if self.metrics_f.tell() == 0:
                self.metrics_w.writeheader()

    @staticmethod
    def _metrics_path(out_dir: str) -> str:
        """out_dir/metrics.csv, or metrics-<time>.csv if that one has other columns (an older version's)."""
        path = os.path.join(out_dir, "metrics.csv")
        try:
            with open(path) as f:
                head = f.readline().strip()
        except OSError:
            return path
        return path if head in ("", ",".join(METRICS_FIELDS)) else \
            os.path.join(out_dir, f"metrics-{time.strftime('%Y%m%d-%H%M%S')}.csv")

    @property
    def port(self) -> int:
        return self.rx.port

    def start(self) -> "Hub":
        self.rx.start()
        for target, name in ((self._run, "hub"), (self._rates_loop, "rates"), (self._metrics_loop, "metrics")):
            th = threading.Thread(target=target, daemon=True, name=name)
            th.start()
            self._threads.append(th)
        for t in self.links.values():
            t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        for t in self.links.values():
            t.stop.set()
        self.rx.stop()
        for th in self._threads:
            th.join(3)
        self._drain()
        for r in self.recorders.values():
            r.close()
        for f in (self.status_f, self.stats_f, self.metrics_f):
            if f:
                f.close()
        for t in self.links.values():
            if t.archive:
                t.archive.close()

    # --- receiving thread -----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._block(self.rx.blocks.get(timeout=0.2))
            except queue.Empty:
                pass
            self._statuses()
            self._simulate()

    def _drain(self) -> None:
        while not self.rx.blocks.empty():
            self._block(self.rx.blocks.get())
        self._statuses()

    def _block(self, b: Block) -> None:
        if self.out_dir:
            rec = self.recorders.get(b.unit)
            if rec is None:
                rec = self.recorders[b.unit] = UnitRecorder(self.out_dir, b.unit)
            rec.write(b)
        if b.valid:
            self.last_audio[b.unit] = b.arrival
        self.fs[b.unit] = b.fs
        sp = self.spectro.get(b.unit)
        if sp is None:
            sp = self.spectro[b.unit] = SP.UnitSpectrogram(self.spectro_history_s)
            self.audio[b.unit] = AU.UnitAudio(self.spectro_history_s)
        cols = sp.feed(b)
        self.audio[b.unit].add(sp.block_time, b, sp.clock)
        if b.valid and self.simulated(b.unit):  # the real drifter is here: it takes its channel back
            self.sim.units.remove(b.unit)
            self._source_changed([b.unit])
        if cols is not None and not self.simulated(b.unit):
            self._tell(SP.pack(b.unit, *cols))
        listeners = self.listeners.get(b.unit)
        if listeners:
            pcm = np.clip(np.round(b.samples * 32768.0), -32768, 32767).astype("<i2").tobytes()
            for lst in list(listeners):
                lst.loop.call_soon_threadsafe(lst.put, pcm)

    def _tell(self, msg: bytes | str) -> None:
        for w in list(self.watchers):
            w.loop.call_soon_threadsafe(w.put, msg)

    # --- the simulated feed (simulate.py) ---------------------------------------------

    def simulated(self, unit: str) -> bool:
        sim = self.sim
        return sim is not None and unit in sim.units

    def simulate(self, on: bool, center: tuple[float, float] | None = None) -> list[str]:
        """Switch the simulated feed on (for every expected unit not being received) or off; returns the units
        simulated. They float around center (lat, lon). Takes a few seconds to switch on (it makes some
        history): not for the event loop."""
        with self._sim_lock:
            if on and self.sim and self.sim.units:
                return list(self.sim.units)
            sim = None
            if on:
                now = time.time()
                units = [u for u in self.expected if now - self.last_audio.get(u, 0) > LINK_LOST_S]
                if not units:
                    return []
                sim = Simulator(units, now, self.spectro_history_s, center=center)
                sim.advance(now)
            done = threading.Event()
            self._sim_next.put((sim, done))
            done.wait(5)
            return list(self.sim.units) if self.sim else []

    def _simulate(self) -> None:
        try:
            while not self._sim_next.empty():
                sim, done = self._sim_next.get()
                changed = set(self.sim.units if self.sim else []) | set(sim.units if sim else [])
                self.sim = sim
                self._source_changed(sorted(changed))
                done.set()
            if self.sim:
                for u, times, levels in self.sim.advance(time.time()):
                    if u in self.sim.units:
                        self._tell(SP.pack(u, times, levels))
        except Exception as e:  # never disturb receiving and recording
            print(f"simulated audio stopped: {e!r}", flush=True)
            units, self.sim = self.sim.units if self.sim else [], None
            self._source_changed(units)

    def _source_changed(self, units: list[str]) -> None:
        """Tell the listening pages, in line with the columns: what they have of these units is not theirs now."""
        for u in units:
            self._tell(json.dumps({"type": "source", "unit": u, "sim": self.simulated(u),
                                   "audio_end": self.audio_latest(u)}))

    def _statuses(self) -> None:
        wrote = False
        while not self.rx.statuses.empty():
            u, st, t = self.rx.statuses.get()
            g = st.get("gps") or {}
            if g.get("mode", 0) >= 2 and g.get("lat") is not None and g.get("lon") is not None:
                self.track.setdefault(u, deque(maxlen=TRACK_LEN)).append((t - g.get("age", 0.0), g["lat"], g["lon"]))
            if self.status_f:
                self.status_f.write(json.dumps({"arrival": round(t, 3), "unit": u, **st}) + "\n")
                wrote = True
        if wrote:
            self.status_f.flush()

    # --- rates ------------------------------------------------------------------------

    def _rates_loop(self) -> None:
        history: deque[tuple[float, dict[str, UnitStats]]] = deque([(time.time(), {})])
        csv_prev: dict[str, UnitStats] = {}
        csv_t = history[0][0]
        while not self._stop.wait(RATE_INTERVAL_S):
            now = time.time()
            stats = self.rx.stats()
            while len(history) > 1 and now - history[1][0] >= RATE_WINDOW_S:
                history.popleft()
            prev_t, prev = history[0]
            self.rates.update(self.compute_rates(stats, prev, now - prev_t, now))
            history.append((now, stats))
            if self.stats_w and now - csv_t >= STATS_CSV_INTERVAL_S:
                self._write_csv(stats, csv_prev, now - csv_t, now)
                csv_prev, csv_t = stats, now

    @staticmethod
    def compute_rates(stats: dict[str, UnitStats], prev: dict[str, UnitStats], dt: float,
                      now: float) -> dict[str, Rates]:
        out = {}
        for u, s in stats.items():
            p = prev.get(u, UnitStats())
            rec, lost = s.received - p.received, s.lost - p.lost
            lat = sorted(s.latency[-max(1, rec):]) if s.latency and rec else []
            out[u] = Rates(now, rec / dt, max(0, lost) / max(1, rec + max(0, lost)), s.late - p.late,
                           8 * (s.bytes - p.bytes) / dt / 1e3, 1e3 * lat[len(lat) // 2] if lat else None,
                           (s.test - p.test) / dt)
        return out

    def _write_csv(self, stats: dict[str, UnitStats], prev: dict[str, UnitStats], dt: float, now: float) -> None:
        for u, s in sorted(stats.items()):
            p = prev.get(u, UnitStats())
            rec = s.received - p.received
            lat = sorted(s.latency[-max(1, rec):]) if s.latency and rec else []
            self.stats_w.writerow([f"{now:.3f}", u, rec, s.lost - p.lost, s.late - p.late, s.duplicate - p.duplicate,
                                   s.gap_samples - p.gap_samples, s.sessions, f"{8 * (s.bytes - p.bytes) / dt / 1e3:.1f}",
                                   f"{1e3 * lat[len(lat) // 2]:.1f}" if lat else "", f"{1e3 * lat[-1]:.1f}" if lat else "",
                                   s.test - p.test])
        self.stats_f.flush()

    # --- metrics.csv --------------------------------------------------------------------

    def rx_position(self) -> tuple[float, float] | None:
        g = self.rx_gps.summary() if self.rx_gps else None
        if g and g.get("mode", 0) >= 2 and "lat" in g and g.get("age", 0) <= GPS_MAX_AGE_S:
            return g["lat"], g["lon"]
        return None

    def metrics_rows(self, now: float, dt: float, since: float, stats: dict[str, UnitStats],
                     prev: dict[str, UnitStats], rx_channel: int | None) -> list[dict]:
        """A metrics.csv row per unit for the last dt seconds, as the field test GUI's."""
        pos = self.rx_position()
        rows = []
        for u in self.units():
            row = {"time": round(now, 3), "unit": u, "dt": round(dt, 3), "rx_channel": rx_channel}
            if u in self.links:
                row.update(link_fields(self.links[u].since(since)))
            row.update(stream_fields(stats.get(u), prev.get(u)))
            st = self.rx.status.get(u, (None, None))[0]
            row.update(status_fields(st))
            fec = ((st or {}).get("radio") or {}).get("fec")
            if "fec_k" not in row and fec:  # no SESSION line seen yet: the block size the buoy reports
                row.update(fec_k=fec[0], fec_n=fec[1])
            row.update(position_fields(row, pos))
            rows.append(row)
        return rows

    def _metrics_loop(self) -> None:
        last, prev, n, rx_channel = time.time(), self.rx.stats(), 0, None
        while not self._stop.wait(max(0.0, last + METRICS_INTERVAL_S - time.time())):
            now = time.time()
            if n % RX_CHANNEL_EVERY == 0:  # iw takes a few ms
                radio = wfb_radio()
                rx_channel = radio.get("ch") if radio else None
            n += 1
            stats = self.rx.stats()
            try:
                rows = self.metrics_rows(now, now - last, last, stats, prev, rx_channel)
                if self.metrics_w:
                    self.metrics_w.writerows(rows)
                    self.metrics_f.flush()
            except Exception as e:  # never stop recording the metrics over one bad row
                print(f"metrics.csv: {e!r}", flush=True)
            last, prev = now, stats

    # --- listeners --------------------------------------------------------------------

    def listen(self, unit: str, loop: asyncio.AbstractEventLoop) -> Listener:
        lst = Listener(loop)
        with self._lock:
            self.listeners.setdefault(unit, set()).add(lst)
        return lst

    def unlisten(self, unit: str, lst: Listener) -> None:
        with self._lock:
            self.listeners.get(unit, set()).discard(lst)

    def watch(self, loop: asyncio.AbstractEventLoop) -> Listener:
        """Every unit's new spectrogram columns (spectro.pack messages), as they are made."""
        w = Listener(loop, maxsize=2000)
        with self._lock:
            self.watchers.add(w)
        return w

    def unwatch(self, w: Listener) -> None:
        with self._lock:
            self.watchers.discard(w)

    def _shown(self, what: str, unit: str):
        """The unit's history ("spectro" or "audio") for the listening page: the simulated one if it is on."""
        sim = self.sim
        return getattr(sim if sim and unit in sim.units else self, what).get(unit)

    def spectrogram(self, unit: str, t0: float, t1: float) -> bytes:
        sp = self._shown("spectro", unit)
        if sp is None:
            return SP.pack(unit, np.zeros(0), np.zeros((0, SP.BINS), np.uint8))
        return SP.pack(unit, *sp.range(t0, t1))

    def audio_range(self, unit: str, t0: float, t1: float) -> bytes:
        au = self._shown("audio", unit)
        return AU.pack(au.range(t0, t1) if au else AU.Piece(t0, t0, 0.0, int(SP.NOMINAL_FS), 0, np.zeros(0, np.int16)))

    def audio_latest(self, unit: str) -> float | None:
        """The time up to which the unit's audio has been received."""
        au = self._shown("audio", unit)
        return au.latest if au and au.latest else None

    def position(self, unit: str, t: float) -> tuple[float, float] | None:
        """Where the (real) unit was at time t, from its status packets; None if it had no fix around then."""
        track = list(self.track.get(unit, ()))
        if not track:
            return None
        ts, lat, lon = (np.array(v) for v in zip(*sorted(track)))
        if np.abs(ts - t).min() > TRACK_GAP_S:
            return None
        return float(np.interp(t, ts, lat)), float(np.interp(t, ts, lon))

    def spectro_clock(self, unit: str) -> str | None:
        sp = self._shown("spectro", unit)
        return sp.clock if sp else None

    # --- summaries for the web app ----------------------------------------------------

    def units(self) -> list[str]:
        heard = set(self.rx.status) | set(self.rx.stats()) | set(self.last_audio)
        return sorted(set(self.expected) | heard, key=lambda u: (len(u), u))

    def summary(self, unit: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        st, at = self.rx.status.get(unit, (None, None))
        st = st or {}
        heard = [t for t in (at, self.last_audio.get(unit)) if t]
        heard_age = now - max(heard) if heard else None
        connected = heard_age is not None and heard_age < LINK_LOST_S
        r = self.rates.get(unit)
        audio_fresh = r is not None and now - r.t < 3 * RATE_INTERVAL_S and r.pkt_s > 0
        storage_text, storage_ok = describe_storage(st) if st else ("-", True)
        gps, ch, pi = st.get("gps") or {}, st.get("chrony") or {}, st.get("pi") or {}
        reach = self.reachable.get(unit)
        link = self.links[unit].summary(now) if unit in self.links else None

        problems = []
        if not connected:
            problems.append("no radio link")
        else:
            if not storage_ok:
                problems.append(storage_text)
            if not audio_fresh:
                problems.append("no audio")
            elif r.loss > 0.05:
                problems.append(f"{100 * r.loss:.0f}% loss")
            if gps and gps.get("mode", 0) < 2:
                problems.append("no GPS fix")
            if pi.get("throttled") not in (None, "0x0"):
                problems.append(f"power flags {pi['throttled']}")
            if pi.get("temp", 0) >= 75:
                problems.append(f"{pi['temp']:.0f} °C")
        state = "down" if not connected else ("warn" if problems else "ok")

        return {
            "unit": unit,
            "state": state,
            "problems": problems,
            "expected": unit in self.expected,
            "heard_age": None if heard_age is None else round(heard_age, 1),
            "status_age": None if at is None else round(now - at, 1),
            "audio": None if not audio_fresh else {
                "pkt_s": round(r.pkt_s, 1), "loss": round(r.loss, 4), "late": r.late, "kbps": round(r.kbps),
                "latency_ms": None if r.latency_ms is None else round(r.latency_ms), "test_s": round(r.test_s, 1),
                "fs": self.fs.get(unit)},
            "link": link,
            "storage": {"text": storage_text, "ok": storage_ok, **(st.get("store") or {})},
            "gps": gps or None,
            "clock": ({"locked": bool(ch.get("locked")), "ref": ch.get("ref"), "leap": ch.get("leap"),
                       "offset_ms": None if ch.get("off") is None else round(1e3 * ch["off"], 3)} if ch else None),
            "pi": pi or None,
            "radio": st.get("radio"),
            "rec": st.get("rec"),
            "test": st.get("test"),
            "version": st.get("ver"),
            "uptime": st.get("up"),
            "host": st.get("host"),
            "ssh": None if reach is None else {"ok": reach[0], "age": round(now - reach[1], 1)},
            "simulated": self.simulated(unit),  # on the listening page only: all the rest here is real
            "listeners": len(self.listeners.get(unit, ())),
        }
