from __future__ import annotations

import math
import threading
import time
import queue
from collections import deque
from dataclasses import dataclass

import numpy as np
from scipy.signal import resample_poly


@dataclass(frozen=True)
class AudioSnapshot:
    utterance: int
    revision: int
    samples: np.ndarray
    final: bool
    start: float
    end: float
    pause: bool = False
    window: np.ndarray | None = None
    window_start: float = 0.


def to_mono_16k(raw, channels, rate):
    pcm = np.frombuffer(raw, dtype=np.float32).reshape(-1, channels)
    mono = pcm.mean(axis=1)
    if rate != 16000:
        divisor = math.gcd(rate, 16000)
        mono = resample_poly(mono, 16000 // divisor, rate // divisor)
    return mono.astype(np.float32, copy=False)


class UtteranceBuffer:
    """Prefer a breath after 3s; bound the amount of speech revised together."""
    def __init__(self, emit, interval=.8, silence=.65, threshold=.004, maximum=5.0,
                 lookahead=0.):
        self.emit = emit
        self.interval = interval
        self.silence = silence
        self.threshold = threshold
        self.maximum = maximum
        self.clock = 0.0
        self.start = 0.0
        self.last_voice = 0.0
        self.last_emit = 0.0
        self.utterance = 0
        self.revision = 0
        self.parts = []
        self.preroll = deque(maxlen=3)
        self.levels = deque(maxlen=20)
        self.quiet_duration = 0.
        self.history = deque()
        self.history_size = 0
        self.lookahead = lookahead
        self.pending = None

    def feed(self, samples):
        duration = len(samples) / 16000
        self.clock += duration
        # Keep silence too: absolute word times must include gaps between blocks.
        self.history.append(samples.copy())
        self.history_size += len(samples)
        while self.history_size - len(self.history[0]) >= 160000:
            self.history_size -= len(self.history.popleft())
        if self.pending and self.clock >= self.pending.end+self.lookahead-1e-6:
            self._deliver(self.pending)
            self.pending = None
        rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.
        voiced = rms >= self.threshold
        if not self.parts:
            if not voiced:
                self.preroll.append(samples.copy())
                return rms
            self.utterance += 1
            self.revision = 0
            self.parts = list(self.preroll)
            self.preroll.clear()
            self.start = self.clock - duration - sum(len(p) for p in self.parts) / 16000
            self.last_emit = self.start
        self.parts.append(samples.copy())
        if voiced:
            self.last_voice = self.clock
        # A steady background can keep even short pauses above the absolute gate.
        # Compare with recent speech, not a single loud peak.
        baseline = sorted(self.levels)[len(self.levels)*3//4] if self.levels else 0.
        self.levels.append(rms)
        self.quiet_duration = self.quiet_duration + duration if rms < max(self.threshold, baseline*.2) else 0.
        elapsed = self.clock - self.start
        breath = elapsed >= 3.-1e-6 and self.quiet_duration >= .2-1e-6
        if breath or self.clock - self.last_voice >= self.silence or elapsed >= self.maximum-1e-6:
            self.flush()
        elif self.clock - self.last_emit >= self.interval-1e-6 and elapsed + .25 < self.maximum:
            self._emit(False)
        return rms

    def _emit(self, final):
        if not self.parts:
            return
        self.revision += 1
        self.last_emit = self.clock
        data = np.concatenate(self.parts)
        if len(data) >= 4800:
            job = AudioSnapshot(self.utterance, self.revision, data, final, self.start, self.clock,
                                final and self.clock-self.last_voice >= self.silence)
            if self.pending:
                self._deliver(self.pending)
                self.pending = None
            if final and self.lookahead and not job.pause:
                self.pending = job
            else:
                self._deliver(job)

    def _deliver(self, job):
        # The ownership interval [start, end) stays disjoint; only inference
        # windows overlap. No sound is written to disk.
        window = np.concatenate(self.history)[-160000:]
        self.emit(AudioSnapshot(job.utterance, job.revision, job.samples, job.final,
                                job.start, job.end, job.pause, window,
                                max(0., self.clock-len(window)/16000)))

    def flush(self):
        self._emit(True)
        self.parts = []
        self.preroll.clear()
        self.levels.clear()
        self.quiet_duration = 0.


def list_devices():
    import pyaudiowpatch as pa
    with pa.PyAudio() as audio:
        devices = list(audio.get_loopback_device_info_generator())
        try:
            default = audio.get_default_wasapi_loopback()["index"]
        except Exception:
            default = devices[0]["index"] if devices else None
    return devices, default


class LoopbackCapture:
    def __init__(self, device, buffer, on_level):
        self.device = device
        self.buffer = buffer
        self.on_level = on_level
        self.stream = None

    def run(self, stop: threading.Event):
        import pyaudiowpatch as pa
        with pa.PyAudio() as audio:
            device = audio.get_device_info_by_index(self.device)
            if not device.get("isLoopbackDevice"):
                raise RuntimeError("재생음 입력 장치를 선택해 주세요. 마이크는 사용하지 않습니다.")
            channels = min(2, int(device["maxInputChannels"]))
            rate = int(device["defaultSampleRate"])
            frames = rate // 10
            chunks = queue.Queue(maxsize=30)
            overrun = threading.Event()
            def callback(data, frame_count, time_info, status):
                if stop.is_set():
                    return (None, pa.paComplete)
                try:
                    chunks.put_nowait(data)
                except queue.Full:
                    overrun.set()
                    return (None, pa.paComplete)
                return (None, pa.paContinue)
            stream = audio.open(format=pa.paFloat32, channels=channels, rate=rate, input=True,
                                input_device_index=self.device, frames_per_buffer=frames,
                                stream_callback=callback)
            self.stream = stream
            try:
                while not stop.is_set():
                    if overrun.is_set():
                        raise RuntimeError("실시간 처리 속도를 따라가지 못해 오디오 입력을 중지했습니다.")
                    try:
                        raw = chunks.get(timeout=.05)
                    except queue.Empty:
                        continue
                    if stop.is_set():
                        break
                    rms = self.buffer.feed(to_mono_16k(raw, channels, rate))
                    self.on_level(min(1., rms * 12))
            finally:
                if stream.is_active():
                    stream.stop_stream()
                stream.close()
                self.stream = None
