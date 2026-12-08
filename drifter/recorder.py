#!/usr/bin/env python3
"""Continuous, gapless drifter recorder with per-sample GPS timing information.

For each file NNN-UNIT<id>-YYYY-MM-DD_HHMMSS it writes:
  .wav  audio (16-bit PCM; channel 1 = hydrophone, channel 2 = PPS if wired)
  .tim  timing sidecar: kernel timestamps of the capture pointer, see below
  .gps  raw gpsd output including PPS records (gpspipe -P -r)
  .log  parameters, supply voltage and chrony status (same format as before)

.tim rows are "frame,sec,nsec,avail": at CLOCK_REALTIME time sec.nsec (which chrony
disciplines to GPS via PPS) the ADC had captured up to frame `frame` of this file
(frame indices are relative to the file's first frame and may run past its end).
A linear fit of frame against time gives each file's start time and true sample
rate; see python/src/tdoa/analysis/timing.py.

With --tap HOST:PORT every chunk read from the ADC is also sent as one UDP datagram
(frames as written to the wav, plus the matching timestamp and file position) for live
streaming by tdoa.drifter.tx; see python/src/tdoa/common/protocol.py. Sending never
blocks or raises: if nobody listens the datagrams are simply dropped.

Storage: below --reserve-gb of free space it stops writing (closing the current file) but keeps
capturing and tapping, so the live stream carries on; it starts a new file once there is room again.
A write error (drive unplugged or failed) ends it with exit code 2, so deploy.sh can remount or fall
back to the SD card. Its state, for the status telemetry (tdoa.common.status), is rewritten every
second to --state-file in RAM (/dev/shm, no SD wear): where it records, whether it is writing, when
it last wrote successfully, free space, and the last error.

Requires python3-alsaaudio >= 0.10 (for htimestamp).
"""

import argparse
import array
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime, timezone

try:
    import alsaaudio
except ImportError:
    sys.exit("recorder.py needs python3-alsaaudio (sudo apt install python3-alsaaudio)")

if not hasattr(alsaaudio.PCM, "htimestamp"):
    sys.exit("python3-alsaaudio is too old: PCM.htimestamp() needs version 0.10 or later")


# Tap datagram header; must match TAP_HEADER in python/src/tdoa/common/protocol.py (tested there):
# magic, version, channels, unit, rate, frames_per_file, file_number, frame_in_file, stream_frame,
# ts_frame, ts_sec, ts_nsec, avail, xruns, tap_drops
TAP_HEADER = struct.Struct("<4sBB8sIIIIQQqIiII")
TAP_MAGIC, TAP_VERSION = b"DRTP", 1

# once writing stopped for lack of space, resume only with this much more than the reserve (no flapping)
RESUME_MARGIN_GB = 0.5


class StorageError(Exception):
    """Writing to the recording directory failed (the drive went away or broke)."""


def boottime():
    """Seconds since boot (CLOCK_BOOTTIME): shared with stream_tx, and not stepped by chrony as the wall clock is."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def log(msg):
    """To stdout, which deploy.sh points at log.txt on the drive: when the drive goes, so does the
    log. Then stop logging rather than raise (and exit 120 on the unflushable stdout at the end)."""
    try:
        print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {msg}", flush=True)
    except OSError:
        sys.stdout = sys.stderr = open(os.devnull, "w")


def run(cmd):
    """Output of a status command, or the error, for the per-file log."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return f"{' '.join(cmd)} failed: {e}\n"


def code_version():
    """First line of the VERSION file that push.sh writes next to this script."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.readline().strip() or "unknown"
    except OSError:
        return "unknown"


class Recorder:
    def __init__(self, a):
        self.a = a
        self.version = code_version()
        self.frames_per_file = int(round(a.duration * a.rate))
        self.bytes_per_frame = 2 * a.channels           # as written to the wav
        self.capture_bytes_per_frame = 2 * a.capture_channels
        self.number = a.start_number
        self.stop = False
        self.wav = None
        self.wav_file = None
        self.tim = None
        self.gps = None
        self.file_frames = 0     # frames written to the current file
        self.written = 0         # frames written since the stream started
        self.file_start = 0      # value of `written` at the current file's first frame
        self.last_ts = None      # (frame index since stream start, time) of the latest timestamp
        self.log_threads = []
        self.last_flush = 0.0
        self.xruns = 0           # ALSA overruns since the capture started
        self.tap = self.tap_addr = None
        self.tap_drops = 0
        self.paused = None       # why writing is stopped ("full"), or None while writing
        self.last_write = None   # boottime() of the latest successful flush to disk
        self.bytes = 0           # audio bytes written since the start
        self.free_gb = None
        self.err = None
        if a.tap:
            host, _, port = a.tap.rpartition(":")
            self.tap_addr = (host or "127.0.0.1", int(port))
            self.tap = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.tap.setblocking(False)
            self.tap_unit = a.unit.encode("ascii", errors="replace")[:8]

    # --- capture ---------------------------------------------------------------

    def open_pcm(self):
        a = self.a
        pcm = alsaaudio.PCM(alsaaudio.PCM_CAPTURE, alsaaudio.PCM_NORMAL, device=a.device,
                            channels=a.capture_channels, rate=a.rate, format=alsaaudio.PCM_FORMAT_S16_LE,
                            periodsize=a.period, periods=a.periods)
        pcm.set_tstamp_mode(alsaaudio.PCM_TSTAMP_ENABLE)
        pcm.set_tstamp_type(alsaaudio.PCM_TSTAMP_TYPE_GETTIMEOFDAY)
        return pcm

    def run(self):
        pcm = self.open_pcm()
        log(f"capturing {self.a.channels} ch at {self.a.rate} Hz from {self.a.device}, "
            f"{self.frames_per_file} frames per file, to {self.a.dir} ({self.a.store})")
        self.check_space()
        self.write_state()
        while not self.stop:
            n, data = pcm.read()
            if n < 0:
                # overrun: samples were lost, so the timeline breaks; start a new file
                log(f"ALSA overrun ({n}) in file {self.number - 1:03d} at frame {self.file_frames}")
                self.xruns += 1
                if self.tim:
                    self.tim.write(f"# xrun at frame {self.file_frames}\n")
                self.close_file()
                self.last_ts = None
                continue
            if n == 0:
                continue
            # take the timestamp before writing, so a file opened by this chunk is named from it
            sec, nsec, avail = pcm.htimestamp()
            t = sec + nsec * 1e-9
            if t > 0:
                # at time t the ADC had captured this chunk plus `avail` frames not yet read
                self.last_ts = (self.written + n + avail, t)
            frames = self.select_channels(data[: n * self.capture_bytes_per_frame])
            # where the chunk's first frame lands: the next file if none is open yet
            start = self.written
            file_pos = (self.number, 0) if self.wav is None else (self.number - 1, self.file_frames)
            if self.paused:
                self.written += len(frames) // self.bytes_per_frame  # not saved, but the timeline runs on
            else:
                try:
                    self.write(frames)
                    if t > 0 and self.tim:
                        self.tim.write(f"{self.last_ts[0] - self.file_start},{sec},{nsec},{avail}\n")
                except OSError as e:
                    self.fail(e)
            if self.tap is not None:
                ts = (self.last_ts[0], sec, nsec, avail) if t > 0 else (0, 0, 0, 0)
                self.send_tap(frames, start, file_pos, ts)
            now = time.monotonic()
            if now - self.last_flush >= 1.0:
                try:
                    self.flush()
                    self.check_space()
                except OSError as e:
                    self.fail(e)
                self.write_state()
                self.last_flush = now
        self.close_file()
        pcm.close()
        self.write_state()

    # --- storage health ---------------------------------------------------------

    def check_space(self):
        """Stop writing below the reserve of free space, resume above it (plus a margin)."""
        self.free_gb = shutil.disk_usage(self.a.dir).free / 1e9
        reserve = self.a.reserve_gb
        if self.paused is None and self.free_gb < reserve:
            log(f"only {self.free_gb:.2f} GB free on {self.a.dir} (reserve {reserve} GB): "
                f"stopped writing; the live stream carries on")
            self.close_file()
            self.paused = "full"
        elif self.paused == "full" and self.free_gb >= reserve + RESUME_MARGIN_GB:
            log(f"{self.free_gb:.2f} GB free on {self.a.dir}: writing again")
            self.paused = None

    def fail(self, e):
        """A write failed: record why, let go of the files, and stop (exit code 2, see main)."""
        self.err = f"{type(e).__name__}: {e}"
        log(f"writing to {self.a.dir} failed ({self.err}); stopping so deploy.sh can remount or fall back")
        self.paused = "error"
        self.write_state()
        try:
            self.close_file()
        except OSError:
            pass
        self.wav = self.wav_file = self.tim = None
        raise StorageError(self.err) from e

    def write_state(self):
        """Where and whether we are recording, for stream_tx's status packets (atomically replaced)."""
        path = self.a.state_file
        if not path:
            return
        state = {"t": round(time.time(), 3), "boot": round(boottime(), 3), "pid": os.getpid(),
                 "store": self.a.store, "dir": self.a.dir, "writing": self.paused is None and not self.stop,
                 "paused": self.paused, "file": self.number - 1, "bytes": self.bytes,
                 "last_write": None if self.last_write is None else round(self.last_write, 3),
                 "free_gb": None if self.free_gb is None else round(self.free_gb, 2), "err": self.err}
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(state, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass  # telemetry only: never stop recording over it

    def send_tap(self, frames, start, file_pos, ts):
        """One tap datagram for this chunk; never blocks or raises (recording comes first)."""
        try:
            head = TAP_HEADER.pack(TAP_MAGIC, TAP_VERSION, self.a.channels, self.tap_unit, self.a.rate,
                                   self.frames_per_file, file_pos[0], file_pos[1], start, *ts,
                                   self.xruns, self.tap_drops)
            self.tap.sendto(head + frames, self.tap_addr)
        except (OSError, struct.error):
            self.tap_drops += 1

    def select_channels(self, data):
        """Keep the first `channels` of each captured frame (the hw device delivers both ADC inputs)."""
        cap, keep = self.a.capture_channels, self.a.channels
        if keep == cap:
            return data
        x = array.array("h", data)
        out = array.array("h", bytes(2 * keep * (len(x) // cap)))
        for c in range(keep):
            out[c::keep] = x[c::cap]
        return out.tobytes()

    def write(self, data):
        """Append audio, splitting at file boundaries."""
        while data:
            if self.wav is None:
                self.open_file()
            room = (self.frames_per_file - self.file_frames) * self.bytes_per_frame
            chunk, data = data[:room], data[room:]
            self.wav.writeframesraw(chunk)
            self.bytes += len(chunk)
            k = len(chunk) // self.bytes_per_frame
            self.file_frames += k
            self.written += k
            if self.file_frames >= self.frames_per_file:
                self.close_file()

    # --- files ------------------------------------------------------------------

    def open_file(self):
        a = self.a
        # the new file starts at the next frame to be written; time it from the latest timestamp
        self.file_start = self.written
        if self.last_ts is None:
            t0 = time.time()
        else:
            idx, t = self.last_ts
            t0 = t - (idx - self.file_start) / a.rate
        stamp = datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%d_%H%M%S")
        stem = os.path.join(a.dir, f"{self.number:03d}-UNIT{a.unit}-{stamp}")
        self.file_frames = 0

        self.wav_file = open(stem + ".wav", "wb")
        self.wav = wave.open(self.wav_file, "wb")
        self.wav.setnchannels(a.channels)
        self.wav.setsampwidth(2)
        self.wav.setframerate(a.rate)

        self.tim = open(stem + ".tim", "w")
        self.tim.write(f"# unit={a.unit}\n# file_number={self.number}\n# rate={a.rate}\n"
                       f"# channels={a.channels}\n# device={a.device}\n# clock=CLOCK_REALTIME\n"
                       f"# first_frame_estimate={t0:.6f}\nframe,sec,nsec,avail\n")
        # the timestamp that located this file's first frame belongs to it too
        if self.last_ts is not None:
            idx, t = self.last_ts
            self.tim.write(f"{idx - self.file_start},{int(t)},{int(round((t % 1) * 1e9))},-1\n")

        old_gps = self.gps
        if a.gps:
            try:
                self.gps = subprocess.Popen(["gpspipe", "-P", "-r", "-o", stem + ".gps"],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as e:
                log(f"could not start gpspipe: {e}")
                self.gps = None
        if old_gps:
            old_gps.terminate()

        # status commands are slow; keep them off the capture loop
        th = threading.Thread(target=self.write_log, args=(stem, stamp, self.number), daemon=True)
        th.start()
        self.log_threads = [x for x in self.log_threads if x.is_alive()] + [th]
        log(f"recording {os.path.basename(stem)}")
        self.number += 1

    def write_log(self, stem, stamp, number):
        a = self.a
        params = dict(UNIT_ID=a.unit, GPS_DEVICE=a.gps_device, AUDIO_DEVICE=a.device, SAMPLE_RATE=a.rate,
                      CHANNELS=a.channels, ADC_GAIN=a.gain, PPS_GAIN=a.pps_gain, FILE_DURATION=a.duration,
                      DATA_DIRECTORY=a.dir, TIME_LIMIT=a.time_limit,
                      LOCAL_TIMEZONE=time.strftime("%Z"), CODE_VERSION=self.version, STREAM_TAP=a.tap or "off")
        text = [f"## Log for files beginning at: {stamp} ##", f"File number: {number:03d}", "",
                "Using the following parameters:"]
        text += [f"    {k}={v}" for k, v in params.items()]
        text += ["", "Measured system voltage:", run(["vcgencmd", "measure_volts"]).strip(), "",
                 "Chrony time sources:", run(["chronyc", "sources"]).rstrip(), "",
                 "Chrony time sync details:", run(["chronyc", "tracking"]).rstrip(), "",
                 f"Recording to WAV file: {stem}.wav", f"Timing sidecar: {stem}.tim",
                 f"Recording to GPS file: {stem}.gps", ""]
        with open(stem + ".log", "w") as f:
            f.write("\n".join(text) + "\n")

    def flush(self):
        if self.wav is not None:
            self.wav.writeframes(b"")  # rewrites the header sizes so a power cut leaves a valid file
            self.wav_file.flush()
            self.tim.flush()
            os.fsync(self.wav_file.fileno())
            os.fsync(self.tim.fileno())
            self.last_write = boottime()

    def close_file(self):
        if self.wav is not None:
            self.wav.close()
            self.wav_file.close()
            self.tim.close()
            self.wav = self.wav_file = self.tim = None

    def shutdown(self):
        self.stop = True
        if self.gps:
            self.gps.terminate()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--unit", required=True)
    ap.add_argument("--dir", required=True, help="output directory")
    ap.add_argument("--device", default="hw:CARD=sndrpihifiberry,DEV=0")
    ap.add_argument("--rate", type=int, default=44100)
    ap.add_argument("--channels", type=int, default=1, choices=(1, 2),
                    help="channels to save: 1 = hydrophone, 2 = hydrophone + PPS on input 2")
    ap.add_argument("--capture-channels", type=int, default=2,
                    help="channels to open on the device (the PCM1863 hw device is stereo)")
    ap.add_argument("--duration", type=float, default=300, help="seconds per file")
    ap.add_argument("--period", type=int, default=1024, help="ALSA period size (frames)")
    ap.add_argument("--periods", type=int, default=16, help="ALSA periods per buffer")
    ap.add_argument("--start-number", type=int, default=1)
    ap.add_argument("--no-gps", dest="gps", action="store_false", help="do not run gpspipe")
    ap.add_argument("--tap", default="", metavar="HOST:PORT",
                    help="also send each captured chunk here over UDP, for live streaming (empty = off)")
    ap.add_argument("--store", default="external", choices=("external", "sd"),
                    help="what --dir is on: the external drive, or the SD card fallback (for the telemetry)")
    ap.add_argument("--reserve-gb", type=float, default=0.2,
                    help="stop writing below this much free space (keep capturing and streaming)")
    ap.add_argument("--state-file", default="/dev/shm/drifter-recorder.json",
                    help="recorder state for the status telemetry (empty = off)")
    # recorded in the .log only
    ap.add_argument("--gain", default="")
    ap.add_argument("--pps-gain", default="")
    ap.add_argument("--gps-device", default="")
    # only logged (TIME_LIMIT= in each .log, read by r/); deploy.sh no longer waits for GPS and passes 0
    ap.add_argument("--time-limit", default="")
    a = ap.parse_args()
    if a.channels > a.capture_channels:
        ap.error("--channels cannot exceed --capture-channels")

    os.makedirs(a.dir, exist_ok=True)
    rec = Recorder(a)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: rec.shutdown())
    code = 0
    try:
        rec.run()
    except StorageError:
        code = 2
    finally:
        try:
            rec.close_file()
        except OSError:
            pass
        if rec.gps:
            rec.gps.terminate()
        for th in rec.log_threads:
            th.join(timeout=15)
        rec.write_state()
    log("recorder stopped" + (" (storage failed)" if code else ""))
    sys.exit(code)


if __name__ == "__main__":
    main()
