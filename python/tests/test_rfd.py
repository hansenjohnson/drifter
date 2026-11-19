import os
import select
import socket
import time

import pytest

from tdoa.stream import rfd

# Reference frames from pymavlink 2.4 (dialect common, MAVLink 2)
HB_SYS42_SEQ7 = bytes.fromhex("fd090000072a01000000000000000008000003078d")
# RADIO_STATUS(rssi 70, remrssi 75, txbuf 95, noise 110, remnoise 108, rxerrors 3, fixed 1), as SiK sends it
RADIO_STATUS = bytes.fromhex("fd0900000333446d000003000100464b5f6e6c89a5")
# V2_EXTENSION(message_type 0x4452, payload b"hello" + zeros): MAVLink 2 drops the trailing zeros
EXT_HELLO = bytes.fromhex("fd0a0000092a01f80000524400000068656c6c6f77fc")


def test_crc_and_frames_match_mavlink():
    assert rfd.x25_crc(b"123456789") == 0x6F91  # CRC-16/MCRF4XX check value
    assert rfd.heartbeat(7, 42) == HB_SYS42_SEQ7
    assert rfd.mav_frame(rfd.MSG_RADIO_STATUS, rfd.radio_status_payload(70, 75, 95, 110, 108, 3, 1), 3,
                         sysid=51, compid=68) == RADIO_STATUS
    assert rfd.mav_frame(rfd.MSG_V2_EXTENSION, rfd.ext_payload(b"hello"), 9) == EXT_HELLO


def test_parser_finds_frames_in_noise_and_split_reads():
    p = rfd.MavParser()
    stream = b"\x00garbage\xfd\x01" + RADIO_STATUS + HB_SYS42_SEQ7 + EXT_HELLO
    got = []
    for i in range(0, len(stream), 5):  # arrives a few bytes at a time
        got += p.feed(stream[i:i + 5])
    assert [m for m, _, _ in got] == [rfd.MSG_RADIO_STATUS, rfd.MSG_HEARTBEAT, rfd.MSG_V2_EXTENSION]
    assert rfd.parse_radio_status(got[0][2]) == {"rssi": 70, "remrssi": 75, "txbuf": 95, "noise": 110,
                                                "remnoise": 108, "rxerrors": 3, "fixed": 1}
    assert got[0][1] == rfd.SIK_SYSID
    bad = bytearray(RADIO_STATUS)
    bad[12] ^= 0xFF
    assert p.feed(bytes(bad)) == [] and p.crc_errors >= 1


def test_parser_accepts_mavlink1_radio_status():
    payload = rfd.radio_status_payload(60, 65, 90, 100, 101, 0, 0)
    head = bytes([len(payload), 4, 51, 68, rfd.MSG_RADIO_STATUS])
    crc = rfd.x25_crc(bytes([185]), rfd.x25_crc(head + payload))
    frame = bytes([0xFE]) + head + payload + crc.to_bytes(2, "little")
    [(msgid, sysid, pl)] = rfd.MavParser().feed(frame)
    assert msgid == rfd.MSG_RADIO_STATUS and rfd.parse_radio_status(pl)["rssi"] == 60


def test_parser_recovers_a_frame_with_radio_status_written_inside_it():
    # SiK 3.57 puts RADIO_STATUS anywhere in the bytes to the host: on the bench from 3 bytes in (inside
    # the header, 2026-11-17) to the last byte
    frame = rfd.mav_frame(rfd.MSG_V2_EXTENSION, rfd.ext_payload(bytes(range(1, 241))), 9)
    next_frame = EXT_HELLO
    for at, step in [(at, 7) for at in range(1, len(frame))] + [(at, 1000) for at in (1, 3, 9, 10, 100)]:
        stream = frame[:at] + RADIO_STATUS + frame[at:] + next_frame
        p = rfd.MavParser()
        got = []
        for i in range(0, len(stream), step):
            got += p.feed(stream[i:i + step])
        assert [m for m, _, _ in got] == [rfd.MSG_RADIO_STATUS, rfd.MSG_V2_EXTENSION, rfd.MSG_V2_EXTENSION], at
        assert rfd.parse_radio_status(got[0][2])["rssi"] == 70
        assert got[1][2] == rfd.ext_payload(bytes(range(1, 241)))
        assert p.crc_errors == 0 and p.spliced == 1


def test_parser_still_rejects_a_corrupt_frame_holding_radio_status():
    frame = bytearray(rfd.mav_frame(rfd.MSG_V2_EXTENSION, rfd.ext_payload(bytes(range(1, 241))), 9))
    frame[50] ^= 0xFF
    p = rfd.MavParser()
    got = p.feed(bytes(frame[:100]) + RADIO_STATUS + bytes(frame[100:]) + EXT_HELLO + EXT_HELLO)
    assert rfd.MSG_RADIO_STATUS in [m for m, _, _ in got] and p.crc_errors >= 1 and p.spliced == 0


def test_cobs_round_trip_and_raw_frames():
    for d in (b"", b"\0", b"\0\0", b"abc", bytes(range(256)) * 3, b"x" * 254, b"x" * 253 + b"\0"):
        enc = rfd.cobs_encode(d)
        assert 0 not in enc and rfd.cobs_decode(enc) == d
    p = rfd.RawParser()
    frag = rfd.split(b"payload\0\0", 5)[0]
    stream = b"\x07junk\0" + rfd.raw_frame(frag)
    [(msgid, _, pl)] = p.feed(stream)
    assert msgid == rfd.MSG_V2_EXTENSION and pl[5:] == frag and p.crc_errors == 1


def test_fragments_reassemble_and_losses_are_counted():
    d = bytes(range(256)) * 3 + bytes(100)  # ends in zeros, as silence does
    frags = rfd.split(d, 10)
    assert len(frags) == 4 and all(len(f) <= rfd.FRAG_HEADER.size + rfd.FRAG_DATA for f in frags)
    r = rfd.Reassembler(timeout=1.0)
    assert [r.add(f, 0.0) for f in frags][-1] == d
    # strip trailing zeros as MAVLink 2 does: still rebuilt
    assert [r.add(f.rstrip(b"\0"), 0.1) for f in rfd.split(d, 11)][-1] == d
    # datagram 12 loses a fragment, 13 never arrives, 14 is whole
    for f in rfd.split(d, 12)[1:]:
        assert r.add(f, 0.2) is None
    assert [r.add(f, 2.0) for f in rfd.split(b"ok", 14)] == [b"ok"]
    assert r.incomplete == 1 and r.missing == 1


def test_masked_fragments_avoid_frame_start_bytes_and_round_trip():
    import random
    rng = random.Random(3)
    cases = [bytes(rng.randrange(256) for _ in range(240)) for _ in range(200)]
    cases += [b"\xfd" * 240, b"\xfe" * 240, bytes([0xFD, 0xFE] * 120), bytes(240), b"\xff\x00" * 120, b"\xfd"]
    for d in cases:
        frag = rfd.split(d, 0xFDFE)[0]
        wire = rfd.mask_fragment(frag)
        assert 0xFD not in wire and 0xFE not in wire, d[:8]
        assert rfd.unmask_fragment(wire) == frag
        assert rfd.unmask_fragment(wire.rstrip(b"\0")) == frag      # as MAVLink 2 sends it


def test_mask_copes_when_every_mask_collides():
    # a fragment that rules out every mask: the one with the fewest frame-start bytes is used, and it still round-trips
    d = bytes((m ^ 0xFD) for m in range(0, 240, 1))
    frag = rfd.split(d, 1)[0]
    wire = rfd.mask_fragment(frag)
    assert wire[0] not in (0xFD, 0xFE) and rfd.unmask_fragment(wire) == frag


def test_frames_have_no_frame_start_bytes_in_sequence_numbers():
    b = rfd.Bridge("/dev/null", listen=None)
    assert all(b._take_seq() not in (0xFD, 0xFE) for _ in range(600))


def test_bridge_carries_datagrams_over_a_serial_line():
    # a pty stands in for the modems: the "buoy" bridge writes to the slave, the master end is read back
    # and fed to a "laptop" bridge, which forwards to a UDP socket
    master, slave = os.openpty()
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.bind(("127.0.0.1", 0))
    out.settimeout(2)
    buoy = rfd.Bridge(os.ttyname(slave), listen=("127.0.0.1", 0), rtscts=False)
    laptop = rfd.Bridge("/dev/null", forward=out.getsockname())
    laptop.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    buoy.start()
    try:
        sent = [bytes([k]) * 700 + bytes(64) for k in range(1, 6)]
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for d in sent:
            tx.sendto(d, buoy.sock.getsockname())
        got, end = [], time.time() + 5
        while len(got) < len(sent) and time.time() < end:
            data = os.read(master, 65536)
            laptop.feed(data)
            try:
                while True:
                    out.settimeout(0.05)
                    got.append(out.recv(65536))
            except socket.timeout:
                pass
        assert got == sent
    finally:
        buoy.stop()
        os.close(master)
        os.close(slave)


def _frames(datagrams: list[bytes]) -> bytes:
    """What a buoy bridge writes to its modem for these datagrams."""
    master, slave = os.openpty()
    buoy = rfd.Bridge(os.ttyname(slave), listen=("127.0.0.1", 0), rtscts=False)
    buoy.start()
    try:
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for d in datagrams:
            tx.sendto(d, buoy.sock.getsockname())
        buf, end = b"", time.time() + 3
        while time.time() < end:
            r, _, _ = select.select([master], [], [], 0.3)
            if not r:
                if buf:
                    break
                continue
            buf += os.read(master, 65536)
        return buf
    finally:
        buoy.stop()
        os.close(master)
        os.close(slave)


def test_bridge_drops_what_the_modem_held_while_the_port_was_closed():
    # the modem hands over stale datagrams as soon as the port opens; forwarding them would make the
    # receiver count the jump to live ones as a long loss
    stale = _frames([bytes([1]) * 300, bytes([2]) * 300])
    live = _frames([bytes([3]) * 300])
    master, slave = os.openpty()
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.bind(("127.0.0.1", 0))
    laptop = rfd.Bridge(os.ttyname(slave), forward=out.getsockname(), rtscts=False, discard_s=0.4)
    laptop.start()
    try:
        os.write(master, stale)
        time.sleep(0.6)
        os.write(master, live)
        out.settimeout(2)
        assert out.recv(65536) == bytes([3]) * 300
    finally:
        laptop.stop()
        os.close(master)
        os.close(slave)


def test_bridge_counts_radio_status_and_writes_a_status_file(tmp_path):
    b = rfd.Bridge("/dev/null", status_file=str(tmp_path / "rfd.json"))
    b.feed(RADIO_STATUS + EXT_HELLO, now=100.0)
    b._sec_start = 0.0
    b._roll(101.0)
    [s] = b.since(0)
    assert s.radio["rssi"] == 70 and s.frames == 2 and s.crc_err == 0
    import json
    st = json.loads((tmp_path / "rfd.json").read_text())
    assert st["rssi"] == -70.0 and st["remrssi"] == -75.0 and st["txbuf"] == 95


def test_queue_drops_stale_datagrams():
    b = rfd.Bridge("/dev/null", listen=None, max_age=0.5)
    b.fd = 0  # not written: the writer thread isn't started
    t = time.monotonic()
    b.send(b"old", now=t - 1.0)
    b.send(b"new", now=t)
    b.q_max = 2
    b.send(b"newer", now=t)
    assert [d for _, d in b.q] == [b"new", b"newer"] and b._c.drops == 1


def test_pacer_backs_off_when_the_modem_buffer_runs_low_and_recovers():
    p = rfd.Pacer()
    p.report(90, 0.0)
    p.wrote(12000)
    p.report(90, 1.0)
    assert p.rate is None and p.delay(500, 1.0) == 0.0   # healthy: no limit
    p.wrote(12000)
    p.report(5, 2.0)                                     # buffer nearly full: slower than it was sending
    assert p.rate == pytest.approx(9600)
    p.wrote(9600)
    p.report(5, 3.0)
    assert p.rate == pytest.approx(7680)                 # still low: slower again
    assert p.delay(768, 3.0) == 0.0 and p.delay(768, 3.0) == pytest.approx(0.1)   # spaced at the limit
    p.wrote(7680)
    p.report(50, 4.0)
    assert p.rate == pytest.approx(7680)                 # between the thresholds: hold
    p.wrote(7680)
    p.report(90, 5.0)
    assert p.rate == pytest.approx(8064)                 # recovered: creep back up
    p.wrote(2000)                                        # the stream needs far less than the limit now
    p.report(90, 6.0)
    assert p.rate is None


def test_pacer_ignores_long_gaps_and_has_a_floor():
    p = rfd.Pacer()
    p.report(5, 0.0)
    assert p.rate is None                                # no earlier report to measure a rate from
    p.wrote(10000)
    p.report(5, 60.0)
    assert p.rate is None                                # too long ago to mean anything
    for k in range(61, 90):
        p.report(0, float(k))
    assert p.rate == rfd.Pacer.FLOOR


def test_bridge_paces_on_radio_status():
    b = rfd.Bridge("/dev/null", listen=("127.0.0.1", 0), pace=True)
    low = rfd.mav_frame(rfd.MSG_RADIO_STATUS, rfd.radio_status_payload(70, 75, 5, 110, 108, 0, 0), 1, sysid=51, compid=68)
    b.feed(low, now=0.0)
    b.pacer.wrote(10000)
    b.feed(low, now=1.0)
    assert b.pacer.rate == pytest.approx(8000)
    assert rfd.Bridge("/dev/null", pace=False).pacer is None


def test_at_helpers():
    text = "S0:FORMAT=27\nS1:SERIAL_SPEED=57\nS2:AIR_SPEED=64\nS27:RSSI_IN_DBM=0\nR0:TARGET_RSSI=0\n"
    assert rfd.parse_ati5(text) == {"FORMAT": (0, 27), "SERIAL_SPEED": (1, 57), "AIR_SPEED": (2, 64),
                                    "RSSI_IN_DBM": (27, 0)}
    rt, at = rfd.set_commands({2: 224, 4: 20}, remote=True, local=True)
    assert rt == ["RTS2=224", "RTS4=20", "RT&W", "RTZ"] and at == ["ATS2=224", "ATS4=20", "AT&W", "ATZ"]
    assert rfd.set_commands({2: 224}, remote=False, local=True)[0] == []
    assert rfd.rssi_dbm(70) == -70.0 and rfd.rssi_dbm(None) is None and rfd.rssi_dbm(190, in_dbm=False) == -27.0


def test_parse_ati5_from_a_real_modem():
    # SiK 3.57 on an RFD900UX2-US
    text = "S0:FORMAT=63\nS1:SERIAL_SPEED=57\nS6:MAVLINK=1\nS16:GPI1_1R/CIN=0\nS23:RATE/FREQBAND=0\nR0:TARGET_RSSI_dBm=0\n"
    assert rfd.parse_ati5(text) == {"FORMAT": (0, 63), "SERIAL_SPEED": (1, 57), "MAVLINK": (6, 1),
                                    "GPI1_1R/CIN": (16, 0), "RATE/FREQBAND": (23, 0)}


class ScriptedModem:
    """A pty answering AT commands the way SiK 3.57 on an RFD900UX2 did on the bench (2026-11-08)."""

    def __init__(self, replies):
        import threading
        self.replies, self.seen = replies, []
        self.master, self.slave = os.openpty()
        self.fd = rfd.open_serial(os.ttyname(self.slave), 57600, rtscts=False)
        self.halt = threading.Event()
        self.th = threading.Thread(target=self.run, daemon=True)
        self.th.start()

    def run(self):
        import select
        buf = b""
        while not self.halt.is_set():
            if not select.select([self.master], [], [], 0.05)[0]:
                continue
            buf += os.read(self.master, 1024)
            if buf.endswith(b"+++"):
                os.write(self.master, b"OK\r\n")
                buf = b""
            while b"\r" in buf:
                line, _, buf = buf.partition(b"\r")
                cmd = line.decode()
                self.seen.append(cmd)
                reply = self.replies.get(cmd, "OK")
                if cmd[2:] not in ("Z", "O"):
                    os.write(self.master, f"{cmd}\r\n{reply}\r\n".encode())

    def close(self):
        self.halt.set()
        self.th.join()
        for f in (self.fd, self.master, self.slave):
            os.close(f)


def test_refused_write_is_not_saved_and_leaves_command_mode():
    m = ScriptedModem({"ATS2=200": "ERROR"})
    try:
        text, ok = rfd.at_steps(m.fd, ["ATS2=200", "ATS4=20", "AT&W", "ATZ"])
    finally:
        m.close()
    assert not ok and "refused" in text
    assert m.seen == ["ATS2=200", "ATO"]


def test_remote_write_with_no_peer_stops_before_the_local_modem():
    m = ScriptedModem({"RTS2=224": "ERROR3"})
    try:
        text, ok = rfd.at_steps(m.fd, ["RTS2=224", "RT&W", "RTZ", "ATS2=224", "AT&W", "ATZ"])
    finally:
        m.close()
    assert not ok and "no answer from the other modem" in text
    assert m.seen == ["RTS2=224", "ATO"]


def test_remote_read_with_no_peer_still_reads_the_local_modem():
    m = ScriptedModem({"RTI5": "ERROR3", "ATI5": "S2:AIR_SPEED=224"})
    try:
        text, ok = rfd.at_steps(m.fd, ["RTI5", "ATI5"])
    finally:
        m.close()
    assert ok and "no answer from the other modem" in text
    assert rfd.parse_ati5(text.partition("ATI5:")[2]) == {"AIR_SPEED": (2, 224)}


def test_at_session_against_a_fake_modem():
    """+++ / AT commands / ATO over a pty, with a thread answering like SiK."""
    import threading
    master, slave = os.openpty()
    fd = rfd.open_serial(os.ttyname(slave), 57600, rtscts=False)
    stop = threading.Event()

    def modem():
        buf = b""
        while not stop.is_set():
            import select
            r, _, _ = select.select([master], [], [], 0.05)
            if not r:
                continue
            buf += os.read(master, 1024)
            if buf.endswith(b"+++"):
                os.write(master, b"OK\r\n")
                buf = b""
            while b"\r" in buf:
                line, _, buf = buf.partition(b"\r")
                cmd = line.decode()
                if cmd == "ATI":
                    os.write(master, b"ATI\r\nRFD SiK 3.64 on RFD900X2\r\n")
                elif cmd.startswith("RT"):
                    pass  # no remote modem
                elif cmd != "ATO":
                    os.write(master, cmd.encode() + b"\r\nOK\r\n")

    th = threading.Thread(target=modem, daemon=True)
    th.start()
    try:
        assert rfd.at_session(fd, ["ATI", "ATS2=224"]) == "ATI: RFD SiK 3.64 on RFD900X2\nATS2=224: OK"
        out = rfd.at_session(fd, ["RTS2=224", "RT&W", "ATS2=224"])
        assert "no answer from the other modem" in out and "ATS2=224" not in out
    finally:
        stop.set()
        th.join()
        os.close(fd)
        os.close(master)
        os.close(slave)
