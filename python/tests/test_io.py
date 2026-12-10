import struct
from datetime import datetime, timezone

import numpy as np
import pytest

from tdoa.analysis.io import parse_gps, parse_log, parse_stem, read_wav, wav_info
from tdoa.analysis.timing import FileClock, file_clock, system_to_gps
from tdoa.analysis.io import Recording


def write_wav(path, x, fs=44100, data_size=None):
    pcm = (np.asarray(x) * 32767).astype("<i2").tobytes()
    size = len(pcm) if data_size is None else data_size
    hdr = b"RIFF" + struct.pack("<I", 36 + size & 0xFFFFFFFF) + b"WAVE"
    hdr += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, fs, fs * 2, 2, 16)
    hdr += b"data" + struct.pack("<I", size)
    path.write_bytes(hdr + pcm)


def test_parse_stem():
    num, unit, t = parse_stem("030-UNIT1-2026-04-20_171949")
    assert (num, unit) == (30, "1")
    assert t == 1776705589.0


def test_truncated_wav_uses_file_length(tmp_path):
    p = tmp_path / "001-UNIT1-2026-04-20_171949.wav"
    x = np.linspace(-0.5, 0.5, 1000)
    write_wav(p, x, data_size=0x80000000)  # placeholder arecord leaves when killed
    info = wav_info(p)
    assert not info.header_ok and info.n_frames == 1000
    y, fs = read_wav(p, start=10, stop=20)
    assert fs == 44100 and np.allclose(y, x[10:20], atol=1e-4)


LOG = """\
## Log for files beginning at: 2026-04-20_171949 ##
    UNIT_ID=1
    SAMPLE_RATE=44100
volt=1.2250V
Last offset     : +0.000000138 seconds
RMS offset      : 0.000000664 seconds
Frequency       : 7.250 ppm fast
Leap status     : Not synchronised
"""

GPS = """\
{"class":"DEVICES","devices":[{"class":"DEVICE","path":"/dev/ttyS0","activated":"2026-04-20T17:19:49.628Z"}]}
{"class":"PPS","device":"/dev/pps0","real_sec":1776705590,"real_nsec":0,"clock_sec":1776705590,"clock_nsec":454775,"precision":-20}
$GNRMC,171950.000,A,4147.4685,N,07016.4100,W,0.55,113.67,200426,,,A*65
{"class":"PPS","device":"/dev/pps0","real_sec":1776705591,"real_nsec":0,"clock_sec":1776705591,"clock_nsec":455962,"precision":-20}
$GNRMC,171951.000,A,4147.4685,N,07016.4096,W,0.39,113.67,200426,,,A*60
"""


def test_parse_log_and_gps(tmp_path):
    (tmp_path / "a.log").write_text(LOG)
    (tmp_path / "a.gps").write_text(GPS)
    log = parse_log(tmp_path / "a.log")
    assert log.params["UNIT_ID"] == "1" and log.freq_ppm == 7.25 and log.volts == 1.225
    assert log.leap_status == "Not synchronised"
    gps = parse_gps(tmp_path / "a.gps")
    assert gps.fix_t[0] == 1776705590.0
    assert np.isclose(gps.fix_lat[0], 41 + 47.4685 / 60) and np.isclose(gps.fix_lon[0], -(70 + 16.41 / 60))
    assert np.allclose(gps.clock_offset, [454775e-9, 455962e-9])
    assert np.isclose(gps.activated["/dev/ttyS0"], 1776705589.628)
    # the system clock reads ~455 us fast, so GPS time is that much earlier
    assert np.isclose(system_to_gps(1776705590.5, gps), 1776705590.5 - 455368.5e-9)


def test_file_clock_round_trip(tmp_path):
    stem = "030-UNIT1-2026-04-20_171949"
    write_wav(tmp_path / f"{stem}.wav", np.zeros(44100))
    (tmp_path / f"{stem}.log").write_text(LOG)
    (tmp_path / f"{stem}.gps").write_text(GPS)
    num, unit, t = parse_stem(stem)
    rec = Recording(tmp_path / f"{stem}.wav", num, unit, t)
    c = file_clock(rec, "gpsd")
    assert c.method == "gpsd" and np.isclose(c.fs, 44100 * (1 + 7.25e-6))
    assert np.isclose(c.sample(c.time(12345)), 12345)
    assert np.isclose(file_clock(rec, "name").t0, t - 454775e-9)  # offset clamps to the nearest PPS edge


def test_carried_offset_fixes_files_recorded_before_gps_sync(tmp_path):
    from tdoa.analysis.timing import carried_offsets

    step = -1884223.441  # system clock minus GPS before chrony stepped it
    pre = "001-UNIT1-2026-03-29_193102"   # no PPS at all: clock never corrected
    post = "002-UNIT1-2026-03-29_193602"  # first PPS logged before the step
    for stem in (pre, post):
        write_wav(tmp_path / f"{stem}.wav", np.zeros(44100))
    (tmp_path / f"{pre}.gps").write_text("")
    (tmp_path / f"{post}.gps").write_text(
        '{"class":"PPS","real_sec":1776705590,"real_nsec":0,"clock_sec":1774821366,"clock_nsec":558861000}\n')
    recs = [Recording(tmp_path / f"{s}.wav", *parse_stem(s)) for s in (pre, post)]
    off = carried_offsets(recs)
    assert set(off) == {recs[0]} and np.isclose(off[recs[0]], step, atol=1e-6)
    c = file_clock(recs[0], "name", carried_offset=off[recs[0]])
    assert c.method == "name+carried" and np.isclose(c.t0, recs[0].name_time - step)


def test_parse_stem_without_unit():
    num, unit, t = parse_stem("003-2025-07-16_112553")
    assert (num, unit) == (3, "0")
    assert parse_stem("003-2025-07-16_112553", default_unit="G")[1] == "G"


def _old_drifter_files(tmp_path, stem, tz):
    write_wav(tmp_path / f"{stem}.wav", np.zeros(100))
    (tmp_path / f"{stem}.log").write_text(f"## Log for files beginning at: x ##\n    SAMPLE_RATE=44100\n    LOCAL_TIMEZONE={tz}\n")


def test_name_time_in_local_timezone_is_converted_to_utc(tmp_path):
    from tdoa.analysis.io import scan
    # GSL 2025: name 11:25:53 EDT, the log's chrony "Ref time (UTC)" says 15:25:52
    _old_drifter_files(tmp_path, "003-2025-07-16_112553", "EDT")
    _old_drifter_files(tmp_path, "001-UNIT2-2026-04-20_171949", "UTC")
    recs = {r.stem: r for r in scan(tmp_path, default_unit="G")}
    assert recs["003-2025-07-16_112553"].unit == "G"
    assert recs["003-2025-07-16_112553"].name_time == datetime(2025, 7, 16, 15, 25, 53, tzinfo=timezone.utc).timestamp()
    assert recs["001-UNIT2-2026-04-20_171949"].name_time == 1776705589.0


def test_name_time_iana_zone_and_unknown_zone(tmp_path):
    from tdoa.analysis.io import UnknownTimezone, name_utc_offset, scan
    _old_drifter_files(tmp_path, "001-2025-01-10_120000", "America/Halifax")  # AST in January
    assert name_utc_offset(tmp_path / "001-2025-01-10_120000.log") == -4 * 3600
    _old_drifter_files(tmp_path, "002-2025-01-10_120500", "Mars/Olympus")
    with pytest.raises(UnknownTimezone):
        scan(tmp_path)  # fails loudly rather than skipping the file or guessing
