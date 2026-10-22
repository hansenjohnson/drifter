"""Audio playback through QtMultimedia (PulseAudio/PipeWire on Linux, native elsewhere)."""

from __future__ import annotations

from fractions import Fraction

import numpy as np
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Signal
from PySide6.QtMultimedia import QAudio, QAudioDevice, QAudioFormat, QAudioSink, QMediaDevices
from scipy import signal


def prepare(x: np.ndarray, fs: float, out_rate: int, speed: float = 1.0, lowpass: float | None = None,
            gain_db: float = 0.0) -> np.ndarray:
    """Filter, normalise and resample audio for playback at out_rate, sped up by `speed`.

    Speed works like tape speed: 2x halves the duration and doubles the pitch.
    Loudness is normalised to the 99.9th percentile of |x| so a single knock does
    not make everything else inaudible; louder peaks are clipped.
    """
    if x.size == 0:
        return x.astype(np.float32)
    sos = signal.butter(2, 10.0, "highpass", fs=fs, output="sos")
    y = signal.sosfiltfilt(sos, x.astype(np.float64))
    if lowpass and lowpass < 0.45 * fs:
        y = signal.sosfiltfilt(signal.butter(6, lowpass, "lowpass", fs=fs, output="sos"), y)
    ratio = Fraction(out_rate / (fs * speed)).limit_denominator(1000)
    if ratio != 1:
        y = signal.resample_poly(y, ratio.numerator, ratio.denominator)
    ref = np.percentile(np.abs(y), 99.9)
    if ref > 0:
        y *= 0.5 * 10 ** (gain_db / 20) / ref
    return np.clip(y, -1, 1).astype(np.float32)


class Player(QObject):
    """Plays one buffer at a time and reports how far through it playback is."""

    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sink: QAudioSink | None = None
        self.buffer: QBuffer | None = None
        self.device: QAudioDevice = QMediaDevices.defaultAudioOutput()
        self.rate = 48000
        self.channels = 1
        self._bytes_per_s = 1

    @staticmethod
    def devices() -> list[QAudioDevice]:
        return list(QMediaDevices.audioOutputs())

    def set_device(self, dev: QAudioDevice) -> None:
        self.stop()
        self.device = dev

    def output_rate(self) -> int:
        return self.device.preferredFormat().sampleRate() or 48000

    def _format(self) -> QAudioFormat:
        fmt = QAudioFormat()
        fmt.setSampleRate(self.output_rate())
        fmt.setSampleFormat(QAudioFormat.Float)
        for ch in (1, 2):
            fmt.setChannelCount(ch)
            if self.device.isFormatSupported(fmt):
                return fmt
        return self.device.preferredFormat()

    def play(self, y: np.ndarray) -> None:
        """Play float32 mono samples (already at output_rate(), see prepare())."""
        self.stop()
        fmt = self._format()
        self.rate, self.channels = fmt.sampleRate(), fmt.channelCount()
        frames = np.repeat(y[:, None], self.channels, axis=1)
        if fmt.sampleFormat() == QAudioFormat.Int16:
            data = (frames * 32767).astype("<i2").tobytes()
        elif fmt.sampleFormat() == QAudioFormat.Int32:
            data = (frames * 2147483647).astype("<i4").tobytes()
        else:
            data = frames.astype("<f4").tobytes()
        self._bytes_per_s = fmt.bytesPerFrame() * self.rate
        self.buffer = QBuffer()
        self.buffer.setData(QByteArray(data))
        self.buffer.open(QIODevice.ReadOnly)
        self.sink = QAudioSink(self.device, fmt)
        # generous buffer so redrawing spectrograms on the GUI thread does not cause dropouts
        self.sink.setBufferSize(self._bytes_per_s)
        self.sink.stateChanged.connect(self._state)
        self.sink.start(self.buffer)

    @property
    def playing(self) -> bool:
        return self.sink is not None and self.sink.state() == QAudio.ActiveState

    def position_s(self) -> float:
        """Seconds of the buffer heard so far (output time, before undoing any speed-up)."""
        if self.sink is None:
            return 0.0
        queued = self.sink.bufferSize() - self.sink.bytesFree()
        return max(0.0, self.sink.processedUSecs() / 1e6 - queued / self._bytes_per_s)

    def stop(self) -> None:
        if self.sink is not None:
            sink, self.sink = self.sink, None
            sink.stateChanged.disconnect(self._state)
            sink.stop()
            sink.deleteLater()
        if self.buffer is not None:
            self.buffer.close()
            self.buffer = None

    def _state(self, state) -> None:
        # Idle means the buffer has been fully played
        if state in (QAudio.IdleState, QAudio.StoppedState) and self.sink is not None:
            self.stop()
            self.finished.emit()
