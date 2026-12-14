"""The drifter's status light: the LED's data signal, and which pattern each state gives."""

import pytest

from tdoa.drifter import led as L

SLOT_NS = 1e9 / (400e6 / 122)  # one SPI bit: the Pi's 400 MHz core clock, divided by an even number


def pulses(data: bytes) -> list[tuple[float, float]]:
    """(high, low) times in ns of each pulse in the SPI data."""
    bits = "".join(f"{b:08b}" for b in data).strip("0")
    out = []
    while bits:
        high = len(bits) - len(bits.lstrip("1"))
        bits = bits[high:]
        low = len(bits) - len(bits.lstrip("0"))
        bits = bits[low:]
        out.append((high * SLOT_NS, low * SLOT_NS))
    return out


# datasheet (high, low) times for a 0 and a 1, and their tolerance
SPEC = {"ucs1903": ((295, 595), (595, 295), 50), "apa106": ((350, 1360), (1360, 350), 150)}


@pytest.mark.parametrize("timing", L.TIMINGS)
def test_encode_meets_datasheet(timing):
    zero, one, tol = SPEC[timing]
    got = pulses(L.encode("yellow", timing))
    assert len(got) == 24
    for i, (high, low) in enumerate(got):
        want = one if i < 16 else zero  # red and green on, blue off
        assert abs(high - want[0]) <= tol
        if i < 23:  # the last low runs into the reset
            assert abs(low - want[1]) <= tol


@pytest.mark.parametrize("timing", L.TIMINGS)
def test_encode_order_and_padding(timing):
    def channels(color, order):
        highs = [h > 450 for h, _ in pulses(L.encode(color, timing, order))]
        assert all(len(set(highs[i:i + 8])) == 1 for i in (0, 8, 16))  # full on or off: no dimming
        return highs[::8]

    assert channels("red", "rgb") == [True, False, False]
    assert channels("red", "grb") == [False, True, False]
    data = L.encode("white", timing)
    assert len(data) >= 96  # DMA
    assert (len(data) - len(data.rstrip(b"\0"))) * 8 * SLOT_NS >= 200e3  # reset


def rec(**kw):
    return {"store": "external", "writing": True, "free_gb": 100.0, "age": 0.5, "wrote": 0.5, **kw}


@pytest.mark.parametrize("recorder, drive, locked, want", [
    (rec(), "ok", True, L.GOOD),
    (rec(), "ok", False, L.NO_LOCK),
    (rec(store="sd"), "missing", True, L.STORAGE),
    (rec(), "stale", True, L.STORAGE),
    (rec(), "not responding", True, L.STORAGE),
    (None, "ok", True, L.NOT_RECORDING),                             # no state file: recorder never ran
    ({"store": "external"}, "ok", True, L.NOT_RECORDING),            # no age: cannot tell
    (rec(age=60), "ok", True, L.NOT_RECORDING),                      # recorder died
    (rec(wrote=60), "ok", True, L.NOT_RECORDING),                    # running, but nothing reaches the disk
    (rec(paused="full"), "ok", True, L.NOT_RECORDING),
    (rec(paused="starting", err="waiting for the drive"), "missing", True, L.NOT_RECORDING),
    (rec(paused="error", err="OSError: gone"), "ok", True, L.NOT_RECORDING),
])
def test_choose(recorder, drive, locked, want):
    assert L.choose(recorder, drive, locked)[0] == want


class FakeLed:
    def __init__(self):
        self.log = []

    def set(self, color):
        self.log.append(color)


def test_flash_groups_and_random_pause():
    led, sleeps = FakeLed(), []
    L.flash(led, L.STORAGE, sleeps.append)
    assert led.log == ["yellow", "off", "yellow", "off"]
    pauses = set()
    for _ in range(20):
        sleeps.clear()
        L.flash(led, L.GOOD, sleeps.append)
        assert 4 <= sleeps[-1] <= 6
        pauses.add(sleeps[-1])
    assert len(pauses) > 1  # not locked to any clock


def test_flash_interrupted_leaves_led_off():
    led = FakeLed()

    def interrupt(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        L.flash(led, L.GOOD, interrupt)
    assert led.log[-1] == "off"


def test_stale_checks():
    c = L.SlowChecks("/nowhere")
    c._drive, c._locked = "ok", True
    assert c.drive == "ok" and c.locked
    c._drive_at -= 60
    c._locked_at -= 60
    assert c.drive == "not responding" and not c.locked


def test_recorder_state_survives_a_logout(tmp_path):
    p = tmp_path / "state.json"
    r = L.RecorderState(str(p))
    assert r.read() is None  # never ran
    p.write_text('{"store": "external", "boot": 1.0}')
    assert r.read()["store"] == "external"
    p.unlink()  # systemd-logind cleared /dev/shm
    assert r.read()["store"] == "external"
    r._last_at -= 10  # still missing: the recorder is gone
    assert r.read() is None
