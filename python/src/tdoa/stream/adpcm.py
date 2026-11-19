"""IMA ADPCM (4 bits per sample, 4:1 against 16-bit PCM) for audio packets on slow links (the 900 MHz modem).

Each packet is coded on its own: its payload starts with the encoder's state (the first sample's
predictor as int16 and the step index as uint8), so a lost packet costs only its own audio and the
next one decodes from scratch. Then one 4-bit code per sample, two to a byte, first sample in the low
nibble (as in WAV's IMA ADPCM). Sample-for-sample: no lookahead and no delay, so a packet's timestamps
apply to its decoded samples exactly as to PCM ones (what TDOA needs).

The first sample is sent exactly (it is the predictor); each code then moves the prediction by up to
~1.5x the current step, and the step adapts (x0.9 per small code, up to x2.4 per large one). The
quantisation noise follows the signal level and grows with frequency: at 4410 Hz, a 100-300 Hz sweep
(an upcall) comes through ~37 dB above it, a 1 kHz tone ~18 dB, a 2 kHz tone or white noise ~13-15 dB,
and the first few ms after silence (while the step catches up) worse.

5-bit ADPCM (encode5/decode5, ~3.2:1) is the same scheme with one more magnitude bit, as in ffmpeg's
IMA ADPCM at 5 bits per sample: a code of sign s and magnitude d (0-15) moves the prediction by
(2d+1)/16 of the step, and the step index moves by INDEX_ADJ5[d]. Its payload starts with the
predictor, step index and sample count, then the 5-bit codes packed least significant bit first.
Measured on the buoy's stream: 5-7 dB less noise than 4 bits (40 dB below an upcall, 22-24 dB below
1-2 kHz tones, 11 dB below a 20 ms gunshot).

Pure Python (the Pi has no audioop since Python 3.13): about 0.25 us a sample on the laptop.
"""

from __future__ import annotations

import struct

import numpy as np

STEPS = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88,
    97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598,
    658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024,
    3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767)
INDEX_ADJ = (-1, -1, -1, -1, 2, 4, 6, 8)
STATE = struct.Struct("<hB")   # predictor (= the first sample), step index
INDEX_ADJ5 = (-1, -1, -1, -1, -1, -1, -1, -1, 1, 2, 4, 6, 8, 10, 13, 16)
STATE5 = struct.Struct("<hBH")  # predictor (= the first sample), step index, sample count


def payload_size(n: int) -> int:
    """Bytes of the payload for n samples."""
    return STATE.size + (n + 1) // 2


def n_samples(payload_len: int) -> int:
    """Samples in a payload of this many bytes (an even count: packets are an even number of samples)."""
    return max(0, 2 * (payload_len - STATE.size))


def _start_index(x: list[int]) -> int:
    """A step index suited to the first samples' differences, so a loud packet starts without a ramp."""
    d = max((abs(b - a) for a, b in zip(x[:8], x[1:9])), default=0)
    i = 0
    while i < 88 and STEPS[i] * 2 < d:
        i += 1
    return i


def encode(pcm: np.ndarray) -> bytes:
    """int16 samples (an even count) -> payload."""
    x = np.asarray(pcm, dtype=np.int16).tolist()
    if len(x) % 2:
        raise ValueError("IMA ADPCM packets carry an even number of samples")
    if not x:
        return STATE.pack(0, 0)
    pred = x[0]
    idx = _start_index(x)
    out = bytearray(STATE.pack(pred, idx))
    steps, adj = STEPS, INDEX_ADJ
    codes = []
    for s in x[1:]:
        step = steps[idx]
        diff = s - pred
        code = 0
        if diff < 0:
            code = 8
            diff = -diff
        vp = step >> 3
        if diff >= step:
            code |= 4
            diff -= step
            vp += step
        if diff >= step >> 1:
            code |= 2
            diff -= step >> 1
            vp += step >> 1
        if diff >= step >> 2:
            code |= 1
            vp += step >> 2
        pred = pred - vp if code & 8 else pred + vp
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768
        idx += adj[code & 7]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88
        codes.append(code)
    codes.append(0)  # pad: x[0] is the predictor, so n samples need n-1 codes
    out += bytes(codes[k] | (codes[k + 1] << 4) for k in range(0, len(codes), 2))
    return bytes(out)


def decode(payload: bytes) -> np.ndarray:
    """payload -> int16 samples."""
    if len(payload) < STATE.size:
        return np.zeros(0, dtype=np.int16)
    pred, idx = STATE.unpack_from(payload)
    idx = min(idx, 88)
    n = n_samples(len(payload))
    if n == 0:
        return np.zeros(0, dtype=np.int16)
    steps, adj = STEPS, INDEX_ADJ
    y = [pred]
    for b in payload[STATE.size:]:
        for code in (b & 15, b >> 4):
            step = steps[idx]
            vp = step >> 3
            if code & 4:
                vp += step
            if code & 2:
                vp += step >> 1
            if code & 1:
                vp += step >> 2
            pred = pred - vp if code & 8 else pred + vp
            if pred > 32767:
                pred = 32767
            elif pred < -32768:
                pred = -32768
            idx += adj[code & 7]
            if idx < 0:
                idx = 0
            elif idx > 88:
                idx = 88
            y.append(pred)
    return np.array(y[:n], dtype=np.int16)


def payload_size5(n: int) -> int:
    """Bytes of a 5-bit payload for n samples."""
    return STATE5.size + (5 * max(0, n - 1) + 7) // 8


def n_samples5(payload: bytes) -> int:
    """Samples in a 5-bit payload (from its header), 0 if it is malformed."""
    if len(payload) < STATE5.size:
        return 0
    n = STATE5.unpack_from(payload)[2]
    return n if len(payload) == payload_size5(n) else 0


def encode5(pcm: np.ndarray) -> bytes:
    """int16 samples (up to 65535) -> 5-bit payload."""
    x = np.asarray(pcm, dtype=np.int16).tolist()
    if len(x) > 0xFFFF:
        raise ValueError("too many samples for one 5-bit ADPCM packet")
    if not x:
        return STATE5.pack(0, 0, 0)
    pred = x[0]
    idx = _start_index(x)
    head = STATE5.pack(pred, idx, len(x))
    steps, adj = STEPS, INDEX_ADJ5
    acc = 0
    pos = 0
    for s in x[1:]:
        step = steps[idx]
        diff = s - pred
        if diff < 0:
            sign, diff = 16, -diff
        else:
            sign = 0
        d = (diff << 3) // step   # the interval [d, d+1) * step/8, reconstructed at its middle
        if d > 15:
            d = 15
        vp = ((2 * d + 1) * step) >> 4
        pred = pred - vp if sign else pred + vp
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768
        idx += adj[d]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88
        acc |= (sign | d) << pos
        pos += 5
    return head + acc.to_bytes((pos + 7) // 8, "little")


def decode5(payload: bytes) -> np.ndarray:
    """5-bit payload -> int16 samples."""
    n = n_samples5(payload)
    if n == 0:
        return np.zeros(0, dtype=np.int16)
    pred, idx, _ = STATE5.unpack_from(payload)
    idx = min(idx, 88)
    acc = int.from_bytes(payload[STATE5.size:], "little")
    steps, adj = STEPS, INDEX_ADJ5
    y = [pred]
    for _ in range(n - 1):
        c = acc & 31
        acc >>= 5
        d = c & 15
        step = steps[idx]
        vp = ((2 * d + 1) * step) >> 4
        pred = pred - vp if c & 16 else pred + vp
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768
        idx += adj[d]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88
        y.append(pred)
    return np.array(y, dtype=np.int16)
