"""led: the drifter's status light, one addressable RGB LED on SPI (runs on the Pi as led.service).

    cd /home/admin/drifter
    PYTHONPATH=py python3 -m tdoa.drifter.led --status          # what the light should show now, and why
    PYTHONPATH=py python3 -m tdoa.drifter.led --test colors     # check the wiring and the colour order
    PYTHONPATH=py python3 -m tdoa.drifter.led --test states     # each status pattern in turn
    PYTHONPATH=py python3 -m tdoa.drifter.led --test steady     # or flash, off: hold it for a noise test

    green, 1 flash      recording to the drive, clock locked to PPS
    blue, 1 flash       recording to the drive, clock not locked to PPS
    yellow, 2 flashes   recording to the SD card, or something wrong with the drive
    red, fast           not recording
    dark or steady      no power, or the Pi or this service has hung

The LED keeps its last colour until told otherwise, so only a flashing light shows a live drifter.

To keep the light out of the recordings, each colour is only ever fully on or off (the LED dims by
PWM, which could put a tone in the hydrophone channel), and flashes come at random intervals: at
fixed GPS times, interference would reach every drifter at the same instant and look like a sound
with zero TDOA.

Test modes stop led.service while they run and start it again afterwards. Wiring: docs/setup.md.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import random
import signal
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from ..common import status as S

# --- the LED ------------------------------------------------------------------------

# SPI sends the LED's one-wire code: each data bit becomes a few SPI bits of ~305 ns. The Pi can only
# divide its core clock by even numbers: 400 MHz (as on drifter4) gives 3.279 MHz, 250 MHz 3.289 MHz.
SPI_HZ = 3_290_000
SPI_IOC_WR_MODE = 0x40016B01
SPI_IOC_WR_MAX_SPEED_HZ = 0x40046B04

# SparkFun's COM-12877 has two datasheets, for different chips. SPI bits for a data 0 and a data 1:
TIMINGS = {
    "ucs1903": ("100", "110"),      # 2020: high 295 / 595 ns, +-50
    "apa106": ("10000", "11110"),   # 2014: high 350 / 1360 ns, +-150
}

# Low time around the data. After it, the LED shows what it received (the datasheets say 50 to 200 us;
# this is ~290 us). It also makes the transfer long enough (96 bytes) for the Pi's SPI driver to use
# DMA, which leaves no gaps between bytes.
LEAD_BYTES, RESET_BYTES = 16, 120

COLORS = {  # red, green, blue: on or off, never dimmed
    "off": (0, 0, 0), "red": (1, 0, 0), "green": (0, 1, 0), "blue": (0, 0, 1),
    "yellow": (1, 1, 0), "white": (1, 1, 1),
}


def encode(color: str, timing: str = "ucs1903", order: str = "rgb") -> bytes:
    """The SPI bytes that set the LED to a colour."""
    zero, one = TIMINGS[timing]
    level = dict(zip("rgb", COLORS[color]))
    bits = "".join((one if level[c] else zero) * 8 for c in order)
    bits += "0" * (-len(bits) % 8)
    return bytes(LEAD_BYTES) + int(bits, 2).to_bytes(len(bits) // 8, "big") + bytes(RESET_BYTES)


class Led:
    def __init__(self, device: str = "/dev/spidev0.0", timing: str = "ucs1903", order: str = "rgb"):
        self.frames = {c: encode(c, timing, order) for c in COLORS}
        self.fd = os.open(device, os.O_WRONLY)
        fcntl.ioctl(self.fd, SPI_IOC_WR_MODE, struct.pack("B", 0))
        fcntl.ioctl(self.fd, SPI_IOC_WR_MAX_SPEED_HZ, struct.pack("I", SPI_HZ))

    def set(self, color: str) -> None:
        os.write(self.fd, self.frames[color])


# --- patterns -------------------------------------------------------------------------

FLASH_S = 0.1     # length of a flash
BETWEEN_S = 0.2   # dark time between the flashes of a group


@dataclass(frozen=True)
class Pattern:
    color: str
    flashes: int                  # in a group
    pause: tuple[float, float]    # dark time between groups: random within this range (s)


GOOD = Pattern("green", 1, (4.0, 6.0))
NO_LOCK = Pattern("blue", 1, (4.0, 6.0))
STORAGE = Pattern("yellow", 2, (4.0, 6.0))
NOT_RECORDING = Pattern("red", 1, (0.3, 0.6))


def flash(led, p: Pattern, sleep=time.sleep) -> None:
    """One group of flashes, then the pause."""
    for i in range(p.flashes):
        if i:
            sleep(BETWEEN_S)
        led.set(p.color)
        try:
            sleep(FLASH_S)
        finally:
            led.set("off")
    sleep(random.uniform(*p.pause))


# --- status ---------------------------------------------------------------------------

def choose(recorder: dict | None, drive: str, locked: bool) -> tuple[Pattern, str]:
    """The pattern for the drifter's state, and the reason in words.

    recorder: status.recorder_state(); drive: the state from status.drive_mount(); locked: chrony on PPS.
    """
    if recorder is None or "age" not in recorder:
        return NOT_RECORDING, "NOT RECORDING: no recorder state (not started?)"
    # the same judgement as the base station's, so that they agree
    text, ok = S.describe_storage({"store": {**recorder, "drive": drive}})
    if text.startswith("NOT RECORDING"):
        return NOT_RECORDING, text
    if not ok:
        return STORAGE, text
    return (GOOD, f"{text}, clock locked to PPS") if locked else (NO_LOCK, f"{text}, clock not locked to PPS")


class SlowChecks(threading.Thread):
    """The drive and the clock, checked in the background: a dying drive can block for a long time,
    and the light has to keep flashing."""

    STALE_S = 30.0

    def __init__(self, mount_dir: str, interval: float = 5.0):
        super().__init__(daemon=True, name="checks")
        self.mount_dir, self.interval = mount_dir, interval
        self._drive, self._drive_at = "unknown", time.monotonic()
        self._locked, self._locked_at = False, time.monotonic()

    def check_clock(self) -> None:
        self._locked, self._locked_at = bool((S.chrony() or {}).get("locked")), time.monotonic()

    def check_drive(self) -> None:
        self._drive, self._drive_at = S.drive_mount(self.mount_dir)["state"], time.monotonic()

    def run(self) -> None:
        while True:
            self.check_clock()
            self.check_drive()
            time.sleep(self.interval)

    @property
    def drive(self) -> str:
        return self._drive if time.monotonic() - self._drive_at < self.STALE_S else "not responding"

    @property
    def locked(self) -> bool:
        # (if the drive check hangs, this goes stale too; the light then shows the drive, not the clock)
        return self._locked and time.monotonic() - self._locked_at < self.STALE_S


class RecorderState:
    """The recorder's state file, keeping the last one for a few seconds when it goes missing.

    It is in /dev/shm, where systemd-logind deletes the admin user's files whenever their last login
    ends (RemoveIPC). The recorder writes it again within a second, so that isn't a fault.
    """

    KEEP_S = 5.0

    def __init__(self, path: str):
        self.path = path
        self._last: dict | None = None
        self._last_at = 0.0

    def read(self) -> dict | None:
        st, now = S.recorder_state(self.path), time.monotonic()
        if st is not None:
            self._last, self._last_at = st, now
        elif now - self._last_at > self.KEEP_S:
            self._last = None
        return self._last


def open_led(a: argparse.Namespace) -> Led:
    """Open the LED, waiting for the SPI device (it can appear after this service at boot)."""
    said = False
    while True:
        try:
            return Led(a.device, a.timing, a.order)
        except OSError as e:
            if not said:
                print(f"led: cannot open {a.device} ({e.strerror}); retrying. Is SPI on (provision.sh)?", flush=True)
                said = True
            time.sleep(10)


def run(a: argparse.Namespace) -> None:
    led = open_led(a)
    checks = SlowChecks(a.data_dir)
    checks.check_clock()
    checks.start()
    recorder = RecorderState(a.state_file)
    last = None
    try:
        led.set("off")
        while True:
            pattern, why = choose(recorder.read(), checks.drive, checks.locked)
            if pattern != last:
                print(f"led: {pattern.color}: {why}", flush=True)
                last = pattern
            flash(led, pattern)
    finally:
        led.set("off")


# --- test modes -------------------------------------------------------------------------

def run_test(a: argparse.Namespace) -> None:
    led = Led(a.device, a.timing, a.order)
    end = time.monotonic() + a.seconds if a.seconds else float("inf")
    print(f"{a.test}: {f'{a.seconds:g} s' if a.seconds else 'until Ctrl-C'} "
          f"(timing {a.timing}, colour order {a.order})", flush=True)
    try:
        led.set("off")
        if a.test == "colors":
            while time.monotonic() < end:
                for c in ("red", "green", "blue", "yellow", "white", "off"):
                    print(f"  {c}", flush=True)
                    led.set(c)
                    time.sleep(1.5)
        elif a.test == "states":
            while time.monotonic() < end:
                for p, name in ((GOOD, "recording, clock locked"), (NO_LOCK, "recording, clock not locked"),
                                (STORAGE, "SD card or drive problem"), (NOT_RECORDING, "not recording")):
                    print(f"  {p.color}: {name}", flush=True)
                    until = time.monotonic() + (6 if p is NOT_RECORDING else 15)
                    while time.monotonic() < until:
                        flash(led, p)
        elif a.test == "flash":
            while time.monotonic() < end:
                flash(led, Pattern(a.color, 1, GOOD.pause))
        else:
            led.set(a.color if a.test == "steady" else "off")
            while time.monotonic() < end:
                time.sleep(0.2)
    finally:
        led.set("off")


def service(action: str, *options: str) -> bool:
    try:
        sudo = ["sudo", "-n"] if action in ("stop", "start") else []
        return subprocess.run([*sudo, "systemctl", action, *options, "led.service"]).returncode == 0
    except OSError:  # no systemd
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="led", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--test", choices=("colors", "states", "flash", "steady", "off"), help="drive the LED by hand")
    mode.add_argument("--status", action="store_true", help="print what the light should show and why, and exit")
    mode.add_argument("--off", action="store_true", help="turn the LED off and exit")
    ap.add_argument("--color", choices=[c for c in COLORS if c != "off"], default="green", help="for --test flash and steady")
    ap.add_argument("--seconds", type=float, default=0, help="length of the test (default: until Ctrl-C)")
    ap.add_argument("--timing", choices=tuple(TIMINGS), default="ucs1903",
                    help="the LED's data timing; try apa106 if the colours are wrong or it stays dark")
    ap.add_argument("--order", choices=("rgb", "grb"), default="rgb", help="grb if red and green are swapped")
    ap.add_argument("--device", default="/dev/spidev0.0")
    ap.add_argument("--data-dir", default="/external/drifter", help="where the drive is mounted")
    ap.add_argument("--state-file", default="/dev/shm/drifter-recorder.json", help="recorder.py's state")
    a = ap.parse_args(argv)

    # systemctl stop: leave through the finally blocks, which turn the LED off
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    if a.status:
        locked = bool((S.chrony() or {}).get("locked"))
        pattern, why = choose(S.recorder_state(a.state_file), S.drive_mount(a.data_dir)["state"], locked)
        print(f"{pattern.color}: {why}")
        return 0
    try:
        if a.off:
            Led(a.device, a.timing, a.order).set("off")
        elif a.test:
            was_running = service("is-active", "--quiet")
            if was_running and not service("stop"):
                print("led: could not stop led.service, which is using the LED", file=sys.stderr)
                return 1
            try:
                run_test(a)
            finally:
                if was_running:
                    service("start")
        else:
            run(a)
    except KeyboardInterrupt:
        print()
    except OSError as e:
        print(f"led: {a.device}: {e.strerror or e}. Is SPI on (provision.sh)?", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
