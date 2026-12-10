"""Readers for drifter deployment files as written by drifter/deploy.sh and drifter/recorder.py.

Each recording interval produces files sharing a stem:
    NNN-UNIT<id>-YYYY-MM-DD_HHMMSS.{wav,log,gps}
plus, from recorder.py, a .tim timing sidecar. Older deploy.sh versions (e.g. GSL 2025) wrote
NNN-YYYY-MM-DD_HHMMSS without the unit; those get DEFAULT_UNIT unless the caller gives another.

The timestamp in the name is the system clock at the start, in the log's LOCAL_TIMEZONE: UTC on
current drifters, but local time (e.g. EDT) on older ones. scan() and from_paths() convert it to UTC. recorder.py files are gapless and,
with CHANNELS=2, carry the GPS PPS on channel 2 (channel 1 is the hydrophone).
Every boot writes into a new deployment folder (dep_NN), and file numbers restart
at 001 in each.
"""

from __future__ import annotations

import json
import os
import re
import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

FILENAME_RE = re.compile(r"^(?P<num>\d+)-(?:UNIT(?P<unit>[^-]+)-)?(?P<ts>\d{4}-\d{2}-\d{2}_\d{6})$")
DEFAULT_UNIT = "0"  # for file names without UNIT<id>

# LOCAL_TIMEZONE values seen in drifter logs (abbreviations aren't IANA zones), as hours east of UTC
TZ_HOURS = {"UTC": 0, "GMT": 0, "Z": 0, "EST": -5, "EDT": -4, "AST": -4, "ADT": -3, "NST": -3.5, "NDT": -2.5,
            "CST": -6, "CDT": -5, "MST": -7, "MDT": -6, "PST": -8, "PDT": -7}


# --- filenames ---------------------------------------------------------------

def parse_stem(stem: str, default_unit: str = DEFAULT_UNIT) -> tuple[int, str, float]:
    """Return (file number, unit id, filename timestamp as POSIX seconds, read as if UTC).

    The timestamp is only UTC when the drifter's LOCAL_TIMEZONE was UTC; see name_utc_offset()."""
    m = FILENAME_RE.match(stem)
    if not m:
        raise ValueError(f"not a drifter file name: {stem}")
    ts = datetime.strptime(m["ts"], "%Y-%m-%d_%H%M%S").replace(tzinfo=timezone.utc)
    return int(m["num"]), m["unit"] or default_unit, ts.timestamp()


class UnknownTimezone(Exception):
    """A log's LOCAL_TIMEZONE can't be interpreted (deliberately not a ValueError, which scan() skips)."""


def name_utc_offset(log_path: str | os.PathLike) -> float:
    """Seconds to subtract from a parse_stem() timestamp to get UTC, from the log's LOCAL_TIMEZONE.

    0 when there is no log, no LOCAL_TIMEZONE or it is UTC. Accepts the abbreviations in TZ_HOURS and
    IANA names (e.g. America/Halifax); anything else raises UnknownTimezone rather than silently guessing."""
    try:
        with open(log_path, errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return 0.0
    m = re.search(r"^\s*LOCAL_TIMEZONE=(\S+)", head, re.M)
    if not m:
        return 0.0
    tz = m[1]
    if tz.upper() in TZ_HOURS:
        return TZ_HOURS[tz.upper()] * 3600.0
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(tz)
    except Exception:
        raise UnknownTimezone(f"{log_path}: unknown LOCAL_TIMEZONE {tz!r}; add it to tdoa.analysis.io.TZ_HOURS") from None
    m2 = FILENAME_RE.match(Path(log_path).stem)
    naive = datetime.strptime(m2["ts"], "%Y-%m-%d_%H%M%S") if m2 else datetime(2000, 1, 1)
    return naive.replace(tzinfo=z).utcoffset().total_seconds()


def _recording(wav: Path, default_unit: str) -> Recording:
    num, unit, t = parse_stem(wav.stem, default_unit)
    return Recording(wav, num, unit, t - name_utc_offset(wav.with_suffix(".log")))


# --- wav ---------------------------------------------------------------------

@dataclass
class WavInfo:
    fs: int
    channels: int
    bits: int
    data_offset: int
    n_frames: int
    header_ok: bool  # False when the data size in the header was a placeholder or stale (unclean stop)


def wav_info(path: str | os.PathLike) -> WavInfo:
    """Parse a PCM WAV header, tolerating the placeholder sizes arecord leaves when killed uncleanly."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise ValueError(f"not a RIFF/WAVE file: {path}")
        fmt = None
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                raise ValueError(f"no data chunk: {path}")
            cid, clen = ch[:4], struct.unpack("<I", ch[4:])[0]
            if cid == b"fmt ":
                body = f.read(clen)
                fmt = struct.unpack("<HHIIHH", body[:16])
                if clen % 2:
                    f.seek(1, 1)
            elif cid == b"data":
                if fmt is None:
                    raise ValueError(f"data chunk before fmt chunk: {path}")
                tag, channels, fs, _, block, bits = fmt
                if tag != 1 or bits != 16:
                    raise ValueError(f"only 16-bit PCM is supported: {path}")
                offset = f.tell()
                avail = size - offset
                # arecord leaves 0x80000000 and Python's wave leaves 0 (or the last size it
                # flushed) when the process is killed; trust the file length instead
                header_ok = 0 < clen <= avail and clen != 0x80000000 and avail - clen < block
                n_bytes = clen if header_ok else avail
                return WavInfo(fs, channels, bits, offset, n_bytes // block, header_ok)
            else:
                f.seek(clen + (clen % 2), 1)


def read_wav(path: str | os.PathLike, channel: int = 0, start: int = 0, stop: int | None = None) -> tuple[np.ndarray, int]:
    """Read samples [start, stop) of one channel as float32 in full-scale units (+/-1)."""
    info = wav_info(path)
    stop = info.n_frames if stop is None else min(stop, info.n_frames)
    start = max(0, start)
    raw = np.memmap(path, dtype="<i2", mode="r", offset=info.data_offset,
                    shape=(info.n_frames, info.channels))
    x = np.asarray(raw[start:stop, channel], dtype=np.float32) / 32768.0
    return x, info.fs


# --- log ---------------------------------------------------------------------

@dataclass
class LogInfo:
    params: dict[str, str] = field(default_factory=dict)
    volts: float | None = None
    leap_status: str | None = None
    freq_ppm: float | None = None  # chrony "Frequency": positive means the local oscillator runs fast
    last_offset_s: float | None = None
    rms_offset_s: float | None = None


def parse_log(path: str | os.PathLike) -> LogInfo:
    out = LogInfo()
    if not os.path.exists(path):
        return out
    for line in Path(path).read_text(errors="replace").splitlines():
        s = line.strip()
        if m := re.match(r"^([A-Z_]+)=(.*)$", s):
            out.params[m[1]] = m[2]
        elif m := re.match(r"^volt=([\d.]+)V", s):
            out.volts = float(m[1])
        elif m := re.match(r"^Leap status\s*:\s*(.*)$", s):
            out.leap_status = m[1]
        elif m := re.match(r"^Frequency\s*:\s*([\d.]+) ppm (fast|slow)", s):
            out.freq_ppm = float(m[1]) * (1 if m[2] == "fast" else -1)
        elif m := re.match(r"^Last offset\s*:\s*([-+\d.]+) seconds", s):
            out.last_offset_s = float(m[1])
        elif m := re.match(r"^RMS offset\s*:\s*([-+\d.]+) seconds", s):
            out.rms_offset_s = float(m[1])
    return out


# --- gps ---------------------------------------------------------------------

@dataclass
class GpsInfo:
    # PPS edges: GPS second and the system clock reading at that edge, both POSIX seconds
    pps_real: np.ndarray
    pps_clock: np.ndarray
    pps_offset: np.ndarray  # pps_clock - pps_real, computed from the integer fields to keep ns precision
    # Position fixes from $GNRMC: POSIX seconds UTC, latitude, longitude (decimal degrees)
    fix_t: np.ndarray
    fix_lat: np.ndarray
    fix_lon: np.ndarray
    # Time gpsd activated each device for this gpspipe session (system clock, POSIX seconds)
    activated: dict[str, float]

    @property
    def clock_offset(self) -> np.ndarray:
        """System clock minus GPS time at each PPS edge (seconds)."""
        return self.pps_offset


def _nmea_deg(v: str, hemi: str, deg_digits: int) -> float:
    d = int(v[:deg_digits]) + float(v[deg_digits:]) / 60.0
    return -d if hemi in ("S", "W") else d


def parse_gps(path: str | os.PathLike) -> GpsInfo:
    pps_real, pps_clock, pps_offset = [], [], []
    fix_t, fix_lat, fix_lon = [], [], []
    activated: dict[str, float] = {}
    if os.path.exists(path):
        with open(path, errors="replace") as f:
            for line in f:
                if line.startswith('{"class":"PPS"'):
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    pps_real.append(d["real_sec"] + d["real_nsec"] * 1e-9)
                    pps_clock.append(d["clock_sec"] + d["clock_nsec"] * 1e-9)
                    pps_offset.append((d["clock_sec"] - d["real_sec"]) + (d["clock_nsec"] - d["real_nsec"]) * 1e-9)
                elif line.startswith('{"class":"DEVICES"'):
                    try:
                        for dev in json.loads(line)["devices"]:
                            ts = datetime.fromisoformat(dev["activated"].replace("Z", "+00:00"))
                            activated[dev["path"]] = ts.timestamp()
                    except (json.JSONDecodeError, KeyError, ValueError):
                        continue
                elif line.startswith(("$GNRMC", "$GPRMC")):
                    p = line.split("*")[0].split(",")
                    if len(p) < 10 or p[2] != "A":
                        continue
                    try:
                        ts = datetime.strptime(p[9] + p[1], "%d%m%y%H%M%S.%f").replace(tzinfo=timezone.utc)
                        fix_lat.append(_nmea_deg(p[3], p[4], 2))
                        fix_lon.append(_nmea_deg(p[5], p[6], 3))
                        fix_t.append(ts.timestamp())
                    except ValueError:
                        continue
    a = lambda v: np.asarray(v, dtype=np.float64)
    return GpsInfo(a(pps_real), a(pps_clock), a(pps_offset), a(fix_t), a(fix_lat), a(fix_lon), activated)


# --- tim (recorder.py timing sidecar) -------------------------------------------

@dataclass
class TimInfo:
    frame: np.ndarray      # frames captured (relative to the file's first frame) ...
    t_sys: np.ndarray      # ... at this system-clock time (POSIX seconds)
    header: dict[str, str]
    xruns: list[int]       # frames at which ALSA reported an overrun


def parse_tim(path: str | os.PathLike) -> TimInfo:
    frame, t_sys, header, xruns = [], [], {}, []
    if os.path.exists(path):
        with open(path, errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("# xrun at frame"):
                    xruns.append(int(line.rsplit(" ", 1)[1]))
                elif line.startswith("#"):
                    k, _, v = line[1:].partition("=")
                    header[k.strip()] = v.strip()
                else:
                    p = line.split(",")
                    try:
                        fr, sec, nsec = int(p[0]), int(p[1]), int(p[2])
                    except (ValueError, IndexError):
                        continue  # column header or a line cut short by a power loss
                    frame.append(fr)
                    t_sys.append(sec + nsec * 1e-9)
    return TimInfo(np.asarray(frame, dtype=np.int64), np.asarray(t_sys, dtype=np.float64), header, xruns)


# --- recordings --------------------------------------------------------------

@dataclass(frozen=True)
class Recording:
    """One recording interval: a wav file plus its sibling .log and .gps files."""
    wav: Path
    number: int
    unit: str
    name_time: float  # timestamp from the file name (system clock, 1 s resolution)

    @property
    def stem(self) -> str:
        return self.wav.stem

    @property
    def deployment(self) -> str:
        """Name of the folder holding the files (deploy.sh starts a new dep_NN on every boot)."""
        return self.wav.parent.name

    @property
    def sort_key(self) -> tuple:
        # file numbers restart in each deployment folder, so order by folder first
        return (self.unit, str(self.wav.parent), self.number)

    @property
    def log_path(self) -> Path:
        return self.wav.with_suffix(".log")

    @property
    def gps_path(self) -> Path:
        return self.wav.with_suffix(".gps")

    @property
    def tim_path(self) -> Path:
        return self.wav.with_suffix(".tim")

    @property
    def has_audio(self) -> bool:
        return self.wav.exists() and self.wav.stat().st_size > 44

    def info(self) -> WavInfo:
        return wav_info(self.wav)

    def log(self) -> LogInfo:
        return parse_log(self.log_path)

    def gps(self) -> GpsInfo:
        return parse_gps(self.gps_path)

    def tim(self) -> TimInfo:
        return parse_tim(self.tim_path)

    def read(self, start: int = 0, stop: int | None = None, channel: int = 0) -> tuple[np.ndarray, int]:
        return read_wav(self.wav, channel=channel, start=start, stop=stop)


def scan(root: str | os.PathLike, include_gps_only: bool = False, default_unit: str = DEFAULT_UNIT) -> list[Recording]:
    """Find drifter recordings under root, sorted by unit, deployment folder and file number.

    Recordings with an empty wav are skipped unless include_gps_only is set and a .gps file exists.
    default_unit is the unit id for file names without one (older drifters).
    """
    recs = []
    for p in Path(root).rglob("*"):
        if p.suffix not in (".wav", ".gps") or (p.suffix == ".gps" and p.with_suffix(".wav").exists()):
            continue
        try:
            rec = _recording(p.with_suffix(".wav"), default_unit)
        except ValueError:
            continue
        if rec.has_audio or (include_gps_only and rec.gps_path.exists()):
            recs.append(rec)
    return sorted(recs, key=lambda r: r.sort_key)


def from_paths(paths, default_unit: str = DEFAULT_UNIT) -> list[Recording]:
    """Recordings for an arbitrary selection of .wav/.gps/.log files (siblings are found by stem).

    Unlike scan(), stems with only a .gps file are kept so their tracks can still be mapped.
    """
    recs = {}
    for p in map(Path, paths):
        if p.suffix.lower() not in (".wav", ".gps", ".log", ".tim"):
            continue
        try:
            wav = p.with_suffix(".wav")
            recs[wav] = _recording(wav, default_unit)
        except ValueError:
            continue
    return sorted(recs.values(), key=lambda r: r.sort_key)
