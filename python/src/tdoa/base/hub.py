"""The base station's live state: every buoy's stream and status, recorded, summarised and listened to.

Hub runs the stream Receiver (UDP 5600, fed by wfb_rx), and in its own thread:
  - records each unit's audio, timing, status.jsonl and stats.csv to the output directory, exactly
    as tdoa-stream-rx --out does (which it replaces on the base station)
  - keeps per-unit rates (packets/s, loss, latency) over the last few seconds
  - hands each unit's audio to its live listeners (the web app's audio websockets)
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

from ..stream.rx import Block, Receiver, UnitRecorder, UnitStats
from ..stream.status import describe_storage
from ..stream.wfbstats import LinkSecond, WfbReceiver

LINK_LOST_S = 15.0       # nothing heard (audio or status) for this long: the radio link is down
RATE_INTERVAL_S = 2.0    # rates are updated this often ...
RATE_WINDOW_S = 10.0     # ... over this window: the radio's error correction delivers audio in bursts
STATS_CSV_INTERVAL_S = 60.0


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

    def __init__(self, path: str, radio_port: int):
        super().__init__(daemon=True, name=f"link-{radio_port}")
        self.path = path
        self.parser = WfbReceiver("", radio_port)  # only its line parser is used
        self.latest: LinkSecond | None = None
        self.latest_at = 0.0
        self.stop = threading.Event()

    def feed(self, line: str, now: float | None = None) -> None:
        s = self.parser.feed(line, now)
        if s is not None:
            self.latest, self.latest_at = s, s.t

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
    """One live listener's audio: int16 PCM chunks, the oldest dropped if it falls behind."""

    def __init__(self, loop: asyncio.AbstractEventLoop, maxsize: int = 200):
        self.loop = loop
        self.q: asyncio.Queue[bytes] = asyncio.Queue(maxsize)

    def put(self, pcm: bytes) -> None:  # on the event loop
        if self.q.full():
            self.q.get_nowait()
        self.q.put_nowait(pcm)


class Hub:
    def __init__(self, expected: list[str], out_dir: str | None, wfb_log_dir: str | None = None,
                 port: int = 5600, bind: str = "0.0.0.0", latency_s: float = 6.0):
        self.expected = list(expected)
        self.out_dir = out_dir
        self.rx = Receiver(port, bind, latency_s)
        self.recorders: dict[str, UnitRecorder] = {}
        self.rates: dict[str, Rates] = {}
        self.last_audio: dict[str, float] = {}   # unit -> arrival of its latest received audio
        self.fs: dict[str, float] = {}
        self.listeners: dict[str, set[Listener]] = {}
        self.reachable: dict[str, tuple[bool, float]] = {}  # unit -> (ssh port open, when checked); control.py
        self.links: dict[str, LinkTail] = {}
        if wfb_log_dir:
            for u in self.expected:
                if u.isdigit():
                    self.links[u] = LinkTail(os.path.join(wfb_log_dir, f"rx-port{u}.log"), int(u))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.status_f = self.stats_f = self.stats_w = None
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            self.status_f = open(os.path.join(out_dir, "status.jsonl"), "a")
            self.stats_f = open(os.path.join(out_dir, "stats.csv"), "a", newline="")
            self.stats_w = csv.writer(self.stats_f)
            if self.stats_f.tell() == 0:
                self.stats_w.writerow(["time", "unit", "received", "lost", "late", "duplicate", "gap_samples",
                                       "sessions", "kbps", "latency_ms_median", "latency_ms_max", "test"])

    @property
    def port(self) -> int:
        return self.rx.port

    def start(self) -> "Hub":
        self.rx.start()
        for target, name in ((self._run, "hub"), (self._rates_loop, "rates")):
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
        for f in (self.status_f, self.stats_f):
            if f:
                f.close()

    # --- receiving thread -----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._block(self.rx.blocks.get(timeout=0.2))
            except queue.Empty:
                pass
            self._statuses()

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
        listeners = self.listeners.get(b.unit)
        if listeners:
            pcm = np.clip(np.round(b.samples * 32768.0), -32768, 32767).astype("<i2").tobytes()
            for lst in list(listeners):
                lst.loop.call_soon_threadsafe(lst.put, pcm)

    def _statuses(self) -> None:
        wrote = False
        while not self.rx.statuses.empty():
            u, st, t = self.rx.statuses.get()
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

    # --- listeners --------------------------------------------------------------------

    def listen(self, unit: str, loop: asyncio.AbstractEventLoop) -> Listener:
        lst = Listener(loop)
        with self._lock:
            self.listeners.setdefault(unit, set()).add(lst)
        return lst

    def unlisten(self, unit: str, lst: Listener) -> None:
        with self._lock:
            self.listeners.get(unit, set()).discard(lst)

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
            "listeners": len(self.listeners.get(unit, ())),
        }
