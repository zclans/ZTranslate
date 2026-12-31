from __future__ import annotations

import os
import site
import multiprocessing
import threading
from pathlib import Path

from .storage import ROOT
from .quality import isolated_outro, compact, recognition_loop
from .rolling import recognize_window

_dll_handles = []


def enable_cuda_dlls():
    if os.name != "nt":
        return
    for folder in site.getsitepackages():
        nvidia = Path(folder) / "nvidia"
        for dll_dir in list(nvidia.glob("*/bin")) + list(nvidia.glob("*/lib")):
            if dll_dir.is_dir():
                _dll_handles.append(os.add_dll_directory(str(dll_dir)))
                os.environ["PATH"] = str(dll_dir) + os.pathsep + os.environ.get("PATH", "")


def _model_worker(pipe, model, device):
    """GPU work is isolated so Stop can interrupt an in-flight native inference."""
    try:
        enable_cuda_dlls()
        from faster_whisper import WhisperModel
        engine = WhisperModel(model, device=device, compute_type="float16" if device == "cuda" else "int8",
                              download_root=str(ROOT / "models"), cpu_threads=6, num_workers=1)
        pipe.send(("ready", None))
        while True:
            message = pipe.recv()
            if message is None:
                break
            if message[0] is None:
                pipe.send(("result", recognize_window(engine, *message[1:])))
                continue
            samples, vad = message
            segments, _ = engine.transcribe(samples, language="ja", task="transcribe", beam_size=1,
                                             best_of=1, temperature=0, condition_on_previous_text=False,
                                             vad_filter=vad, vad_parameters=dict(min_silence_duration_ms=300),
                                             no_speech_threshold=.6, compression_ratio_threshold=2.4)
            accepted = [s for s in segments if s.avg_logprob >= -1.0]
            if len(accepted) > 1:
                for segment in accepted:
                    if isolated_outro(segment.text):
                        from .diagnostics import record
                        record("whisper.segment", speech={"ja": segment.text},
                               no_speech=round(segment.no_speech_prob, 3), confidence=round(segment.avg_logprob, 3))
                accepted = [s for s in accepted if not isolated_outro(s.text) or
                            (s.end-s.start >= 1.2 and s.no_speech_prob <= .2 and s.avg_logprob >= -.45)]
            text = "".join(s.text for s in accepted).strip()
            if recognition_loop(text) or "�" in text:
                from .diagnostics import record
                retry, _ = engine.transcribe(samples, language="ja", beam_size=4, temperature=0,
                    condition_on_previous_text=False, without_timestamps=True,
                    vad_filter=vad, repetition_penalty=1.1, no_repeat_ngram_size=6)
                alternate = "".join(s.text for s in retry if s.avg_logprob >= -1.).strip()
                record("whisper.loop_retry", speech={"ja": text, "retry": alternate})
                text = "" if recognition_loop(alternate) or "�" in alternate else alternate
            if isolated_outro(text):
                from .diagnostics import record
                candidate = text
                # Only accept a standalone sign-off with substantial, confident speech
                # and agreement from a second decode with different audio boundaries.
                import numpy as np
                if (sum(s.end-s.start for s in accepted) < 1.2 or
                        any(s.no_speech_prob > .2 or s.avg_logprob < -.45 for s in accepted)):
                    text = ""
                else:
                    alternate, _ = engine.transcribe(np.pad(samples, (4800, 6400)), language="ja",
                        beam_size=3, temperature=0, condition_on_previous_text=False,
                        vad_filter=False, without_timestamps=True)
                    if compact("".join(s.text for s in alternate)) != compact(text):
                        text = ""
                record("whisper.outro", speech={"ja": candidate}, accepted=bool(text),
                       confidence=[round(s.avg_logprob, 3) for s in accepted],
                       no_speech=[round(s.no_speech_prob, 3) for s in accepted])
            pipe.send(("result", text))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        try:
            pipe.send(("error", type(exc).__name__))
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        pipe.close()


class RecognitionCancelled(RuntimeError):
    pass


class Recognizer:
    def __init__(self, model="large-v3-turbo", device="cuda", status=lambda _: None, cancel=None):
        self.cancelled = threading.Event()
        self.guard = threading.Lock()
        self.io_lock = threading.Lock()
        self.device = device
        context = multiprocessing.get_context("spawn")
        self.pipe, child = context.Pipe()
        self.process = context.Process(target=_model_worker, args=(child, model, device), daemon=True)
        status(f"Whisper {model} 모델을 준비하고 있습니다.")
        self.process.start()
        child.close()
        try:
            self._receive(cancel)
        except BaseException:
            self.cancel()
            raise

    def _receive(self, stop=None):
        while not self.cancelled.is_set() and not (stop and stop.is_set()):
            try:
                if self.pipe.poll(.05):
                    kind, value = self.pipe.recv()
                    if kind == "error":
                        raise RuntimeError(f"음성 인식 모델을 실행하지 못했습니다 ({value}).")
                    return value
                if not self.process.is_alive():
                    raise RuntimeError("음성 인식 프로세스가 종료되었습니다.")
            except (EOFError, OSError, ValueError):
                if self.cancelled.is_set() or (stop and stop.is_set()):
                    break
                raise RuntimeError("음성 인식 프로세스 연결이 종료되었습니다.") from None
        self.cancel()
        raise RecognitionCancelled("음성 인식을 중지했습니다.")

    def transcribe(self, samples, stop=None, vad=True):
        return self._request((samples, vad), stop)

    def window(self, snapshot, previous, interim, stop):
        origin = snapshot.window_start if snapshot.window is not None else snapshot.start
        samples = snapshot.window if snapshot.window is not None else snapshot.samples
        return self._request((None, samples, snapshot.start-origin, snapshot.end-origin,
                              previous, snapshot.final, interim), stop)

    def _request(self, message, stop):
        with self.io_lock:
            if self.cancelled.is_set() or (stop and stop.is_set()):
                return ""
            try:
                self.pipe.send(message)
                return self._receive(stop)
            except RecognitionCancelled:
                return ""
            except (EOFError, BrokenPipeError, OSError, ValueError):
                if self.cancelled.is_set() or (stop and stop.is_set()):
                    return ""
                raise

    def alive(self):
        return not self.cancelled.is_set() and self.process.is_alive()

    def cancel(self):
        self.cancelled.set()
        with self.guard:
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(timeout=.5)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=.5)
            self.pipe.close()
