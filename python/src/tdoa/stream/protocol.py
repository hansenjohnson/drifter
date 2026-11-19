"""Wire formats for live streaming. Standard library and numpy only; little-endian; versioned.

Tap datagram (recorder.py -> stream_tx, over loopback UDP): one per ALSA read, carrying the frames
exactly as written to the wav plus the matching .tim timestamp, so stream_tx can do anything the
offline tools can (including PPS edges on channel 2).

Audio packet (stream_tx -> boat): a short run of decimated hydrophone samples with the GPS time of
its first sample, so packets from different buoys can be placed on a common time axis for TDOA.
The samples are 16-bit PCM, or IMA ADPCM at 4 or 5 bits a sample for slow links like the 900 MHz modem.

Status packet (stream_tx -> boat): JSON health/position summary, every few seconds.

Every datagram that goes on air is at most MAX_DATAGRAM bytes, below wfb-ng's payload limit.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass

import numpy as np

from . import adpcm

VERSION = 1
MAX_DATAGRAM = 1400

# Timing quality of an audio packet's t_first
TIMING_NONE = 0     # no usable timestamps yet
TIMING_SYSTEM = 1   # Pi system clock, not (yet) locked to the GPS PPS
TIMING_GPS = 2      # kernel capture timestamps with chrony locked to PPS (~10-20 us)

CODEC_S16 = 0       # 16-bit little-endian PCM, mono
CODEC_ADPCM = 1     # IMA ADPCM, 4 bits a sample, each packet decodable on its own (adpcm.py)
CODEC_ADPCM5 = 2    # the same at 5 bits a sample (adpcm.encode5)
CODECS = {"s16": CODEC_S16, "adpcm": CODEC_ADPCM, "adpcm5": CODEC_ADPCM5}

# Audio packet flags
FLAG_TEST = 1       # a synthetic test call (tdoa.stream.testcalls) is mixed into these samples

TAP_MAGIC, AUDIO_MAGIC, STATUS_MAGIC = b"DRTP", b"DRFA", b"DRFS"

# magic, version, channels, unit, rate, frames_per_file, file_number, frame_in_file, stream_frame,
# ts_frame, ts_sec, ts_nsec, avail, xruns, tap_drops. src/recorder.py packs the same layout
# (it has no access to this package on the Pi); tests/test_recorder_tap.py checks they match.
TAP_HEADER = struct.Struct("<4sBB8sIIIIQQqIiII")
# magic, version, timing, codec, flags, unit, seq, session, sample_index, t_first, fs, n,
# file_number, frame_in_file
AUDIO_HEADER = struct.Struct("<4sBBBB8sIIQddHII")
# magic, version, unit, seq
STATUS_HEADER = struct.Struct("<4sB8sI")


def _unit_bytes(unit: str) -> bytes:
    b = unit.encode("ascii")
    if not 0 < len(b) <= 8:
        raise ValueError(f"unit id must be 1-8 ASCII characters: {unit!r}")
    return b


def _unit_str(b: bytes) -> str:
    return b.rstrip(b"\0").decode("ascii", errors="replace")


@dataclass
class TapChunk:
    unit: str
    channels: int
    rate: int
    frames_per_file: int
    file_number: int      # file holding the chunk's first frame
    frame_in_file: int    # index of the chunk's first frame within that file
    stream_frame: int     # index of the chunk's first frame since the capture started
    ts_frame: int         # frames captured (since capture start) at time ts; 0 = no timestamp
    ts: float             # CLOCK_REALTIME seconds
    avail: int
    xruns: int            # ALSA overruns since the capture started (each breaks the timeline)
    tap_drops: int        # tap datagrams the recorder failed to send
    data: bytes           # int16 interleaved frames

    @property
    def n_frames(self) -> int:
        return len(self.data) // (2 * self.channels)


def pack_tap(c: TapChunk) -> bytes:
    sec = int(c.ts)
    nsec = int(round((c.ts - sec) * 1e9))
    return TAP_HEADER.pack(TAP_MAGIC, VERSION, c.channels, _unit_bytes(c.unit), c.rate, c.frames_per_file,
                           c.file_number, c.frame_in_file, c.stream_frame, c.ts_frame, sec, nsec, c.avail,
                           c.xruns, c.tap_drops) + c.data


def parse_tap(d: bytes) -> TapChunk | None:
    if len(d) < TAP_HEADER.size or d[:4] != TAP_MAGIC:
        return None
    (_, ver, ch, unit, rate, fpf, fn, fif, sf, tsf, sec, nsec, avail, xruns, drops) = TAP_HEADER.unpack_from(d)
    if ver != VERSION or ch < 1:
        return None
    return TapChunk(_unit_str(unit), ch, rate, fpf, fn, fif, sf, tsf, sec + nsec * 1e-9, avail, xruns, drops,
                    d[TAP_HEADER.size:])


@dataclass
class AudioPacket:
    unit: str
    seq: int              # per-transmitter packet counter (gaps = lost packets)
    session: int          # changes when the audio timeline breaks (recorder restart, overrun)
    sample_index: int     # index of the first sample at the stream rate, since the session started
    t_first: float        # GPS time (POSIX s) of the first sample
    fs: float             # measured sample rate of the stream
    timing: int           # TIMING_* quality of t_first
    file_number: int      # recorded file containing the first sample
    frame_in_file: int    # its 44.1 kHz frame index within that file
    payload: bytes        # samples, encoded per codec
    codec: int = CODEC_S16
    flags: int = 0        # FLAG_* bits

    @property
    def n(self) -> int:
        if self.codec == CODEC_S16:
            return len(self.payload) // 2
        if self.codec == CODEC_ADPCM:
            return adpcm.n_samples(len(self.payload))
        if self.codec == CODEC_ADPCM5:
            return adpcm.n_samples5(self.payload)
        return 0

    def samples(self) -> np.ndarray:
        """The audio as float32 in [-1, 1)."""
        if self.codec == CODEC_ADPCM:
            x = adpcm.decode(self.payload)
        elif self.codec == CODEC_ADPCM5:
            x = adpcm.decode5(self.payload)
        else:
            x = np.frombuffer(self.payload, dtype="<i2")
        return x.astype(np.float32) / 32768.0


def encode_samples(pcm: np.ndarray, codec: int) -> bytes:
    """int16 samples -> payload in this codec."""
    if codec == CODEC_ADPCM:
        return adpcm.encode(pcm)
    if codec == CODEC_ADPCM5:
        return adpcm.encode5(pcm)
    return np.asarray(pcm, dtype="<i2").tobytes()


def payload_size(n: int, codec: int) -> int:
    if codec == CODEC_ADPCM:
        return adpcm.payload_size(n)
    if codec == CODEC_ADPCM5:
        return adpcm.payload_size5(n)
    return 2 * n


@dataclass
class StatusPacket:
    unit: str
    seq: int
    status: dict


def pack_audio(p: AudioPacket) -> bytes:
    d = AUDIO_HEADER.pack(AUDIO_MAGIC, VERSION, p.timing, p.codec, p.flags, _unit_bytes(p.unit), p.seq, p.session,
                          p.sample_index, p.t_first, p.fs, p.n, p.file_number, p.frame_in_file) + p.payload
    if len(d) > MAX_DATAGRAM:
        raise ValueError(f"audio packet of {len(d)} bytes exceeds {MAX_DATAGRAM}")
    return d


def pack_status(unit: str, seq: int, status: dict) -> bytes:
    body = json.dumps(status, separators=(",", ":"), allow_nan=False).encode()
    d = STATUS_HEADER.pack(STATUS_MAGIC, VERSION, _unit_bytes(unit), seq) + body
    if len(d) > MAX_DATAGRAM:
        raise ValueError(f"status packet of {len(d)} bytes exceeds {MAX_DATAGRAM}")
    return d


def parse(d: bytes) -> AudioPacket | StatusPacket | None:
    """Decode an on-air datagram; None for anything unrecognised or from another protocol version."""
    if d[:4] == AUDIO_MAGIC and len(d) >= AUDIO_HEADER.size:
        (_, ver, timing, codec, flags, unit, seq, session, idx, t_first, fs, n, fn, fif) = AUDIO_HEADER.unpack_from(d)
        payload = d[AUDIO_HEADER.size:]
        if ver != VERSION or codec not in CODECS.values() or len(payload) != payload_size(n, codec) \
                or (codec == CODEC_ADPCM and n % 2) \
                or (codec == CODEC_ADPCM5 and adpcm.n_samples5(payload) != n):
            return None
        return AudioPacket(_unit_str(unit), seq, session, idx, t_first, fs, timing, fn, fif, payload, codec, flags)
    if d[:4] == STATUS_MAGIC and len(d) >= STATUS_HEADER.size:
        _, ver, unit, seq = STATUS_HEADER.unpack_from(d)
        if ver != VERSION:
            return None
        try:
            status = json.loads(d[STATUS_HEADER.size:])
        except ValueError:
            return None
        return StatusPacket(_unit_str(unit), seq, status)
    return None


def parse_addr(s: str, default_host: str = "127.0.0.1") -> tuple[str, int]:
    """'host:port' or ':port' or 'port' -> (host, port)."""
    host, _, port = s.rpartition(":")
    return (host or default_host), int(port)
