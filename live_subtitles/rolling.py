"""Decode overlapping audio but publish only the owned interval of each block."""
from __future__ import annotations

from dataclasses import dataclass
import re

import numpy as np

from .quality import compact, isolated_outro, recognition_loop


def suspicious(text):
    return isolated_outro(text) or bool(re.fullmatch(
        r"(?:お疲れ(?:さま|様)(?:です|でした)|ありがとうございました|おやすみなさい|"
        r"お待ちしております|ご覧いただきありがとうございました|おわり|終わり)", compact(text)))


@dataclass(frozen=True)
class Reading:
    text: str = ""
    confidence: float = 0.
    voiced: float = 0.
    filtered: float = 0.
    signoff: bool = False


def owned_words(words, start, end, previous):
    """Prefer a local text seam over small timestamp drift at an audio cut."""
    mids = [(w.start+w.end)/2 for w in words]
    left = next((i for i, t in enumerate(mids) if t >= start-.001), len(words))
    right = next((i for i, t in enumerate(mids) if t >= end-.001), len(words))
    if start > 0 and previous:
        tail = compact(previous)[-48:]
        best = (0, -1.)
        for i in range(1, right+1):
            distance = abs(words[i-1].end-start)
            if distance > .75:
                continue
            before = compact("".join(w.word for w in words[max(0, i-36):i]))
            size = min(len(tail), len(before))
            while size >= 3 and not before.endswith(tail[-size:]):
                size -= 1
            if size >= 3 and (size, -distance) > best:
                best = (size, -distance)
                left = i
    return words[left:right]


def decode(engine, audio, start, end, previous, vad, beam):
    segments, info = engine.transcribe(
        audio, language="ja", task="transcribe", beam_size=beam, best_of=1, temperature=0,
        condition_on_previous_text=False, word_timestamps=True,
        vad_filter=vad, vad_parameters=dict(min_silence_duration_ms=300, speech_pad_ms=400),
        no_speech_threshold=.6, compression_ratio_threshold=2.4)
    words = []
    signoffs = set()
    for s in segments:
        if s.avg_logprob < -1.0 or (s.no_speech_prob > .7 and s.avg_logprob < -.5):
            continue
        if isolated_outro(s.text) and (s.end-s.start < 1.2 or s.no_speech_prob > .2 or s.avg_logprob < -.45):
            continue
        words.extend(s.words or ())
        if suspicious(s.text):
            signoffs.update(id(w) for w in s.words or ())
    owned = owned_words(words, start, end, previous)
    text = "".join(w.word for w in owned).strip()
    if not compact(text) or recognition_loop(text) or "�" in text:
        text = ""
    confidence = sum(w.probability for w in owned)/max(1, len(owned))
    voiced = sum(max(0., min(w.end,end)-max(w.start,start)) for w in owned)
    # Judge the whole decoded phrase: the ownership cut can leave only
    # "聴ありがとうございました", which no longer looks like a stock sign-off.
    signoff = suspicious(text) or bool(text) and all(id(w) in signoffs for w in owned)
    return Reading(text, confidence, voiced, max(0., info.duration-info.duration_after_vad), signoff)


def recognize_window(engine, window, start, end, previous, final, interim):
    """A provisional string is never evidence enough to fill an empty final."""
    first = decode(engine, window, start, end, previous, True, 1)
    text = first.text
    reason = ""
    if first.signoff:
        if not final:
            return "", first, None, "hold_signoff"
        reason = "signoff"
    elif final and not text:
        reason = "empty"
    elif final and first.filtered > .25 and (
            first.confidence < .50 or (len(compact(interim)) >= 5 and
                                       len(compact(text))*2 < len(compact(interim)))):
        reason = "vad_check"
    if not reason:
        return text, first, None, ""

    # Use different boundaries, no Silero filtering, and a wider beam. Keep
    # context on both sides rather than decoding a tiny isolated fragment.
    left = max(0, round((start-2.5)*16000))
    audio = np.pad(window[left:], (3200, 4800))
    shift = .2-left/16000
    check = decode(engine, audio, start+shift, end+shift, previous, False, 3)
    reliable = (check.text and not check.signoff and check.confidence >= .55
                and check.voiced >= .12)
    if reason == "signoff":
        if reliable:
            # The sign-off was invented over real speech, which this pass heard.
            text = check.text
        elif (compact(text) != compact(check.text) or first.voiced < .55 or
                min(first.confidence, check.confidence) < .65):
            text = ""
    elif reliable:
        if not text or (len(compact(check.text)) > len(compact(text)) and
                        compact(text) in compact(check.text) and check.confidence >= first.confidence-.1):
            text = check.text
    return text, first, check, reason
