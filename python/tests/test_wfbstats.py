import numpy as np
import pytest

from tdoa.stream.wfbstats import WfbReceiver, parse_line

# lines as wfb_rx prints them (src/rx.cpp), from the bench test on 2026-11-04
ANT = "1199685493\tRX_ANT\t5825:1:20\t1\t73:-34:-33:-32:13:29:34\n"
ANT2 = "1199685493\tRX_ANT\t5825:1:20\t0\t73:-36:-35:-31:23:27:33\n"
PKT = "1199685493\tPKT\t74:32062:0:1:73:73:2:0:0:52:21320:72:3\n"


def test_parse_lines():
    kind, ts, f = parse_line(ANT)
    assert (kind, ts, f["freq"], f["rssi"], f["snr"], f["count"]) == ("ant", 1199685493, 5825, (-34, -33, -32), (13, 29, 34), 73)
    kind, _, f = parse_line(PKT)
    assert kind == "pkt" and (f["frames"], f["fec_recovered"], f["lost"], f["out"], f["frags"], f["frags_lost"]) == (74, 2, 0, 52, 72, 3)
    assert parse_line("Listening on wlx00c0cabda60f\n") is None and parse_line("1\tPKT\tx:y\n") is None


def test_receiver_groups_a_report_per_second():
    w = WfbReceiver("gs.key", 3)
    assert w.feed(ANT, 1.0) is None and w.feed(ANT2, 1.0) is None
    s = w.feed(PKT, 1.0)
    assert s.rssi == (-34, -33, -32) and s.snr == (13, 29, 34)  # best antenna by average RSSI
    assert s.raw_loss == pytest.approx(3 / 72) and set(s.antennas) == {"0", "1"}
    quiet = w.feed("1199686493\tPKT\t0:0:0:0:0:0:0:0:0:0:0:0:0\n", 2.0)
    assert quiet.rssi is None and quiet.raw_loss is None  # no frames heard: no antenna report
    assert [x.t for x in w.since(0.5)] == [1.0, 2.0] and w.since(1.5)[0] is quiet
    w.feed("wfb_rx: something went wrong\n")
    assert w.lines[-1] == "wfb_rx: something went wrong"


def test_fieldtest_helpers():
    pytest.importorskip("PySide6.QtWidgets")
    from tdoa.gui.fieldtest import Waterfall, throttle_text
    assert throttle_text("0x0") == ("ok (0x0)", "ok")
    text, col = throttle_text("0x50000")
    assert col == "warn" and "under-voltage since boot" in text and "throttled since boot" in text
    assert throttle_text("0x50005")[1] == "bad"
    w = Waterfall(span=5)
    fs = 8820.0
    t = np.arange(int(3 * fs)) / fs
    w.push(np.sin(2 * np.pi * 600 * t[:int(fs)]), True, fs)
    w.push(np.zeros(int(fs)), False, fs)            # a dropout
    w.push(np.sin(2 * np.pi * 600 * t[:int(fs)]), True, fs)
    img, ftop = w.image(1000, 30)
    assert ftop >= 1000 and img.shape[1] == w.cols.shape[0]
    row600 = int(600 / (fs / w.nfft))
    filled = ~np.isnan(w.cols[:, 0])
    assert img[row600, filled].mean() > 20          # the tone stands out
    gap = np.isnan(w.cols[:, 0])
    assert gap.sum() > 0.8 * fs / w.hop and (img[:, gap] == 0).all()  # dropout drawn black


SESSION = "1199685400\tSESSION\t0:1:100:200\n"


def test_session_sets_fec_and_ant_sets_mcs():
    assert parse_line(SESSION) == ("session", 1199685400, {"epoch": 0, "fec_type": 1, "k": 100, "n": 200})
    w = WfbReceiver("gs.key", 3, block_timeout_ms=4000)
    assert w.cmd[w.cmd.index("-T") + 1] == "4000"
    assert w.feed(SESSION, 0.5) is None and w.fec == (100, 200)
    w.feed(ANT.replace("5825:1:20", "5825:0:20"), 1.0)
    s = w.feed(PKT, 1.0)
    assert s.fec == (100, 200) and s.mcs == 0


def test_fieldtest_radio_settings(tmp_path):
    pytest.importorskip("PySide6.QtWidgets")
    from tdoa.gui.fieldtest import radio_text, rx_block_timeout_ms
    assert radio_text({"ch": 165, "power": 40, "fec": [100, 200], "mcs": 0, "stbc": 1, "ldpc": 1, "live": True}) == \
        "channel 165, power 40; FEC 100/200, MCS 0, STBC on, LDPC on"
    assert radio_text({"ch": 165, "power": "default"}) == "channel 165, power default"
    f = tmp_path / "drifter-wfb"
    f.write_text("WFB_CHANNEL=165\nWFB_RX_BLOCK_TIMEOUT_MS=7000   # comment\n")
    assert rx_block_timeout_ms(str(f)) == 7000 and rx_block_timeout_ms(str(tmp_path / "missing")) == 6000


def test_fieldtest_reference_and_metrics_file(tmp_path):
    pytest.importorskip("PySide6.QtWidgets")
    from tdoa.gui.fieldtest import METRICS_FIELDS, metrics_path, parse_latlon

    assert parse_latlon("41.523456, -70.671234") == (41.523456, -70.671234)
    assert parse_latlon("41.5 -70.6") == (41.5, -70.6)
    assert parse_latlon("") is None and parse_latlon("41.5") is None and parse_latlon("95, 10") is None
    assert metrics_path(tmp_path) == tmp_path / "metrics.csv"           # new
    (tmp_path / "metrics.csv").write_text(",".join(METRICS_FIELDS) + "\n1\n")
    assert metrics_path(tmp_path) == tmp_path / "metrics.csv"           # same columns: append
    (tmp_path / "metrics.csv").write_text("time,rssi\n1,-40\n")
    assert metrics_path(tmp_path).name.startswith("metrics-")           # older columns: new file


def test_playout_releases_blocks_evenly_after_the_delay():
    pytest.importorskip("PySide6.QtWidgets")
    from types import SimpleNamespace
    from tdoa.gui.fieldtest import Playout

    blk = lambda t0, arrival: SimpleNamespace(t_first=t0, samples=np.zeros(353), fs=8820.0, arrival=arrival)
    p = Playout(delay=2.5)
    # a burst: 3 blocks captured 40 ms apart all arrive together at t=12
    for i in range(3):
        p.put(blk(10.0 + 0.04 * i, 12.0))
    assert p.get(12.0) == []
    assert len(p.get(10.04 + 2.5 + 0.001)) == 1          # each comes out 2.5 s after its capture
    assert len(p.get(10.12 + 2.5 + 0.001)) == 2
    p.put(blk(0.0, 20.0))                                  # no GPS time: by arrival
    assert p.get(22.4) == [] and len(p.get(22.5)) == 1
    p.put(blk(100.0, 20.0))                                # laptop clock behind GPS: never later than arrival + delay
    assert len(p.get(22.5)) == 1
    p.delay = 0
    p.put(blk(10.0, 30.0))
    assert len(p.get(0.0)) == 1                            # 0 = straight through
