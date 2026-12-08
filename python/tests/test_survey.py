import struct

import pytest

from tdoa.receive.survey import ChannelStats, airtime_us, channel_mhz, parse_80211, parse_radiotap, table_row

EXT, NS = 1 << 31, 1 << 29


def radiotap(flags=0x10, rate=None, mcs=None, antennas=(-40, -45), bad=False):
    """A radiotap header laid out as the RTL8812AU driver builds it (core/rtw_recv.c): the main namespace
    (flags, rate or MCS, channel, RX flags), then one namespace per antenna (signal, antenna number)."""
    present = (1 << 1) | (1 << 3) | (1 << 14) | (1 << 2 if rate else 0) | (1 << 19 if mcs is not None else 0)
    words = [present | EXT | NS]
    for i in range(len(antennas)):
        words.append((1 << 5) | (1 << 11) | ((EXT | NS) if i < len(antennas) - 1 else 0))
    body = bytearray(struct.pack("<" + "I" * len(words), *words))
    off = 4 + 4 * len(words)

    def put(b, align=1):
        nonlocal off
        while (off + 4) % align:  # aligned from the start of the header (4 bytes before body)
            body.append(0)
            off += 1
        body.extend(b)
        off += len(b)

    put(bytes([flags | (0x40 if bad else 0)]))
    if rate:
        put(bytes([int(rate * 2)]))
    put(struct.pack("<HH", 2437, 0x80), align=2)
    put(b"\0\0", align=2)
    if mcs is not None:
        put(bytes([0x07, 0x00, mcs]))
    for i, a in enumerate(antennas):
        put(struct.pack("bB", a, i))
    return struct.pack("<BBH", 0, 0, 4 + len(body)) + bytes(body)


def beacon(bssid=b"\x02\x11\x22\x33\x44\x55", ssid=b"boat-wifi"):
    hdr = b"\x80\x00\x00\x00" + b"\xff" * 6 + bssid + bssid + b"\x00\x00"
    return hdr + b"\0" * 12 + bytes([0, len(ssid)]) + ssid + b"\x01\x01\x82" + b"FCS!"


def wfb_frame(port=3, n=400):
    return b"\x08\x01\x00\x00" + b"\xff" * 6 + b"\x57\x42\x00\x00\x00" + bytes([port]) + b"\x57\x42\x00\x00\x00" + \
        bytes([port]) + b"\x00\x00" + b"\0" * n + b"FCS!"


def test_radiotap_takes_the_strongest_antenna():
    hlen, info = parse_radiotap(radiotap(rate=1.0, antennas=(-62, -48)) + beacon())
    assert info["signal"] == -48 and info["rate"] == 1.0 and info["flags"] & 0x10
    _, info = parse_radiotap(radiotap(mcs=7, antennas=(-30, 0)))
    assert info["mcs"] == (0x07, 0, 7) and info["signal"] == -30  # 0 = antenna not measured
    assert parse_radiotap(b"\x00\x00\x40\x00") is None and parse_radiotap(b"\x01" + b"\0" * 20) is None


def test_airtime():
    info = {"flags": 0, "rate": 1.0, "mcs": None, "vht": None}
    assert airtime_us(100, info) == pytest.approx(192 + 800)                    # DSSS, long preamble
    assert airtime_us(100, {**info, "rate": 6.0}) == pytest.approx(20 + 800 / 6)  # OFDM
    assert airtime_us(65, {**info, "rate": None, "mcs": (7, 0, 7)}) == pytest.approx(36 + 520 / 65)
    assert airtime_us(65, {**info, "rate": None, "vht": (0, 0, 0x91)}) == pytest.approx(40 + 520 / 86.7)


def test_80211_and_channel_stats():
    f = parse_80211(beacon())
    assert f["type"] == 0 and f["subtype"] == 8 and f["ssid"] == "boat-wifi" and f["bssid"] == b"\x02\x11\x22\x33\x44\x55"
    assert parse_80211(b"\xd4\x00\x00\x00" + b"\x11" * 6)["addr2"] is None    # ACK: no transmitter
    assert parse_80211(beacon(ssid=b"\0\0\0"))["ssid"] == ""                    # hidden
    st = ChannelStats(6)
    for _ in range(10):
        st.add(radiotap(rate=1.0, antennas=(-50, -55)) + beacon())
    st.add(radiotap(rate=1.0, antennas=(-44, -70)) + beacon())
    st.add(radiotap(rate=6.0, antennas=(-60, -60)) + beacon(bssid=b"\x02" * 6, ssid=b""))
    for _ in range(5):
        st.add(radiotap(mcs=0, antennas=(-38, -41)) + wfb_frame())
    st.add(radiotap(rate=6.0, bad=True) + b"\x08garbage")
    r = st.result(1.0)
    assert (r["frames"], r["bad"], r["transmitters"], r["rssi_max"]) == (12, 1, 2, -44)
    assert [(n["ssid"], n["rssi"]) for n in r["networks"]] == [("boat-wifi", -44), ("", -60)]
    assert r["wfb"]["frames"] == 5 and r["wfb"]["ports"] == [3] and r["wfb"]["rssi_median"] == -38
    assert 0 < r["busy_pct"] < 5 and r["wfb"]["busy_pct"] > 0                 # wfb airtime kept apart
    assert r["mhz"] == channel_mhz(6) == 2437
    row = table_row(r)
    assert "boat-wifi -44" in row and "wfb port 3" in row
    assert "iw failed" in table_row({"ch": 6, "mhz": 2437, "error": "iw failed"})


def test_survey_window_helpers():
    pytest.importorskip("PySide6.QtWidgets")
    from tdoa.gui.surveyview import bar_positions, level_colour, networks_text, quietest

    assert bar_positions([1, 6, 11, 149, 165]) == {1: 0, 6: 1, 11: 2, 149: 4, 165: 5}  # gap between bands
    assert bar_positions([149, 165]) == {149: 0, 165: 1}
    assert [level_colour(v) for v in (0.5, 10, 40)] == ["#2e7d32", "#ef6c00", "#c62828"]
    nets = [{"ssid": "a", "rssi": -40}, {"ssid": "", "rssi": None}]
    assert networks_text(nets) == "a -40, (hidden) ?" and networks_text(nets * 3, 2) == "a -40, (hidden) ? +4 more"
    res = {1: {"ch": 1, "busy_pct": 12.0}, 9: {"ch": 9, "busy_pct": 0.9}, 165: {"ch": 165, "busy_pct": 0.0},
           6: {"ch": 6, "error": "x"}}
    assert quietest(res) == "Quietest: 2.4 GHz 9 (0.9 %), 5 GHz 165 (0.0 %)"
