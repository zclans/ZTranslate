from __future__ import annotations

import threading
import queue
import re
from .live_text import read_translation, sentence_ends, two_line_overflow
from .cleanup import UNTRANSLATED, clean, japanese_words, presentable, show_kana
from .quality import isolated_outro, safe_partial, unsupported_outro, added_ellipsis
from .translation import TranslationError
from .auth import AuthError
from .diagnostics import record
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from functools import partial

from .audio import LoopbackCapture, UtteranceBuffer
from .recognition import Recognizer
from .context import ContextMemory, SUMMARY_INSTRUCTIONS


class LatestJobs:
    """Only pending revisions of the same utterance are coalesced, never finals of other speech."""
    def __init__(self, maximum=6):
        self.items = OrderedDict()
        self.maximum = maximum
        self.condition = threading.Condition()

    def put(self, job):
        with self.condition:
            previous = self.items.get(job.utterance)
            if previous and (job.revision < previous.revision or previous.final):
                return
            if not previous and len(self.items) >= self.maximum:
                raise RuntimeError("실시간 처리 속도를 따라가지 못해 중지했습니다. 더 작은 Whisper 모델로 다시 시작해 주세요.")
            self.items[job.utterance] = job
            self.condition.notify()

    def get(self, stop):
        with self.condition:
            while not self.items and not stop.is_set():
                self.condition.wait(.2)
            if stop.is_set():
                return None
            return self.items.popitem(last=False)[1]

    def clear(self):
        with self.condition:
            self.items.clear()
            self.condition.notify_all()

    def retire_draft(self, uid):
        with self.condition:
            pending = self.items.get(uid)
            if pending and not pending.final:
                del self.items[uid]


@dataclass(frozen=True)
class Transcript:
    utterance: int
    revision: int
    source: str
    final: bool
    start: float
    end: float
    block_end: bool = False
    align_sentences: bool = False
    long_turn: bool = False
    stable_length: int = 0


@dataclass
class Rollover:
    korean: str
    boundaries: list[tuple[int, int]]
    done: threading.Event = field(default_factory=threading.Event)
    prefix: str = ""
    preview: tuple[str, str] | None = None
    sealed: tuple[Transcript, str] | None = None


@dataclass
class Draft:
    revision: int = -1
    source: str = ""
    raw: str = ""
    visible: dict | None = None
    earlier: dict = field(default_factory=dict)
    aligned: dict = field(default_factory=dict)

    def reusable(self, part):
        """Use only aligned, finished sentences inside immutable ASR audio."""
        stable = len(part.source) if part.final or part.block_end else part.stable_length
        for ja in sorted(self.aligned, key=len, reverse=True):
            if len(ja) > stable or not part.source.startswith(ja):
                continue
            rest = part.source[len(ja):].lstrip()
            if not rest or rest.startswith(("けど", "から", "って", "ので", "のに", "が、", "とい")):
                continue
            ko = self.aligned[ja]
            if (self.source.startswith(ja) and self.visible and self.visible["ja"].startswith(ja)
                    and self.visible["ko"].startswith(ko)):
                return ja, ko
        return "", ""


def joinable_pause(text, duration):
    """A brief pause after a Japanese fragment need not end a subtitle."""
    text = text.strip()
    if not text or sentence_ends(text) or len(text) > 32 or duration > 5:
        return False
    if re.fullmatch(r"(?:はい|うん|ええ|いいえ|そうですね|なるほど|ありがとう)[、…]*", text):
        return False
    if re.search(r"(?:です|ます|でした|ました|ません|だよ|だね|だろう|だな|だよね|ですね|ますね)[よねか]?$", text):
        return False
    return text.endswith(("、", "けど", "から", "って", "ので", "とか", "を", "は", "が",
                          "に", "の", "で", "て", "し", "その", "でも", "あと", "ても",
                          "とき", "時", "なら", "ながら", "やっぱもう", "という", "つまり",
                          "それから", "例えば", "それで", "について", "けれども", "ような"))


class LivePipeline:
    def __init__(self, translator, recognizer, settings, emit):
        self.translator = translator
        self.recognizer = recognizer
        self.settings = settings
        self.emit = emit
        self.stop_event = threading.Event()
        self.stop_lock = threading.Lock()
        self.asr_queue = LatestJobs()
        # Seconds between confirmed subtitles, for services that allow few requests.
        self.turn_gap = settings.get("turn_gap", 0.)
        self.translation_queue = LatestJobs(20 if self.turn_gap else 6)
        self.segments = queue.Queue()
        self.threads = []
        self.failed = False
        self.failure_lock = threading.Lock()
        self.memory = ContextMemory(settings.get("reference"), settings.get("preferences", ""))
        self.summary_ready = threading.Event()
        sessions = getattr(translator, "sessions", None)
        self.lanes = sessions if isinstance(sessions, tuple) and sessions else (translator,)
        # Network waits never hold this lock. Publication, rollover and handoff
        # of confirmed context form a single ordered operation across sockets.
        self.publication = threading.Lock()
        self.active = {}
        self.drafts = {}
        self.sealed = set()
        self.pending_turns = {lane: {} for lane in self.lanes}

    def start(self):
        record("start", live=self.settings.get("model"), sessions=len(self.lanes),
               interval=self.settings.get("interval"))
        targets = [self._recognize, self._capture]
        targets.append(self._segment)
        if getattr(self.translator, "persistent_session", False) is True:
            targets.extend(partial(self._live, lane) for lane in self.lanes)
        else:
            targets.extend((self._translate, self._summarize))
        for target in targets:
            thread = threading.Thread(target=self._guard, args=(target,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def _guard(self, target):
        try:
            target()
        except Exception as exc:
            if not self.stop_event.is_set():
                with self.failure_lock:
                    if not self.failed:
                        self.failed = True
                        # Network libraries may put URLs/tokens into exceptions. Never surface those.
                        from .auth import AuthError
                        from .translation import TranslationError
                        message = str(exc) if isinstance(exc, (AuthError, TranslationError)) else (
                            str(exc) if str(exc).startswith("실시간 처리") else
                            f"{type(exc).__name__}: 오디오 또는 음성 인식 처리에 실패했습니다. 진단 버튼으로 환경을 확인해 주세요.")
                        self.emit("error", message)
                self.stop()

    def _capture(self):
        buffer = UtteranceBuffer(self.asr_queue.put, interval=self.settings["interval"],
                                 threshold=self.settings["threshold"], silence=self.settings["silence"],
                                 lookahead=.5)
        self.emit("status", "듣고 있습니다.")
        LoopbackCapture(self.settings["device"], buffer, lambda level: self.emit("level", level)).run(self.stop_event)

    def _recognize(self):
        previous = interim = ""
        last_end = 0.
        last_outro = float("-inf")
        while not self.stop_event.is_set():
            snapshot = self.asr_queue.get(self.stop_event)
            if snapshot is None:
                break
            began = time.monotonic()
            if snapshot.start - last_end > 1.:
                previous = ""
            result = self.recognizer.window(snapshot, previous, interim, self.stop_event)
            if self.stop_event.is_set() or not result:
                break
            source, first, retry, reason = result
            if isolated_outro(source):
                if not snapshot.final or snapshot.start-last_outro < 30:
                    source = ""
                else:
                    last_outro = snapshot.end
            record("asr", uid=snapshot.utterance, revision=snapshot.revision, block_end=snapshot.final,
                   start=round(snapshot.start, 2), end=round(snapshot.end, 2),
                   window_start=round(snapshot.window_start, 2), pause=snapshot.pause,
                   window_s=round(len(snapshot.window)/16000, 2) if snapshot.window is not None else None,
                   ms=round((time.monotonic()-began)*1000), outro=isolated_outro(first.text),
                   confidence=round(first.confidence, 3), vad_removed_s=round(first.filtered, 2),
                   recheck=reason, retry_confidence=round(retry.confidence, 3) if retry else None,
                   speech={"ja":first.text, "retry":retry.text if retry else "", "used":source})
            if (source and source != interim) or (snapshot.final and (source or interim)):
                # An empty final explicitly retracts this window's draft. It
                # must never be committed by a later timeout or late response.
                transcript = Transcript(snapshot.utterance, snapshot.revision, source, snapshot.final,
                                        snapshot.start, snapshot.end)
                self.segments.put((transcript, snapshot.pause))
                self.emit("asr_time", time.monotonic() - began)
            if snapshot.final:
                previous = (previous + source)[-100:] if source else ""
                last_end = snapshot.end
                interim = ""
            elif source:
                interim = source

    def _translate(self):
        if getattr(self.translator, "persistent_session", False) is True:
            return self._live()
        cache = {}
        while not self.stop_event.is_set():
            transcript = self.translation_queue.get(self.stop_event)
            if transcript is None:
                break
            if not transcript.source:
                continue
            began = time.monotonic()
            key = (transcript.utterance, transcript.source)
            def on_text(text):
                if not self.stop_event.is_set():
                    self.emit("translation", (transcript, text, False))
            if key in cache:
                translated = cache[key]
            else:
                translated = self.translator.translate(transcript.source, self.memory.payload(), self.settings["model"],
                                                       on_text, self.stop_event)
            if translated and not self.stop_event.is_set():
                cache[key] = translated
                self.emit("translation", (transcript, translated, True))
                self.emit("translation_time", time.monotonic() - began)
                if transcript.final:
                    self.memory.append(transcript.source, translated)
                    if getattr(self.translator, "persistent_session", False) is not True:
                        self.summary_ready.set()
                    cache = {k: v for k, v in cache.items() if k[0] > transcript.utterance}

    def _segment(self):
        # Only completed ASR windows may supply the source of a sealed sentence.
        uid, revision = 1, 0
        stable = ""
        windows = []  # cumulative source length and end time for each stable window
        start = end = 0.
        recent = None
        soft_pause = False
        last_update = time.monotonic()
        last_final = float("-inf")

        def merging():
            """Too soon for another confirmed subtitle: join the next words instead."""
            return time.monotonic()-last_final < self.turn_gap

        def send(text, final, until, preview=None):
            nonlocal revision, uid, recent, start, last_final
            if not text.strip() or self.stop_event.is_set():
                return
            revision += 1
            layout = self.settings.get("layout")
            capacity = layout.capacity if layout else self.settings.get("line_capacity", 32)
            align = not final and len(text) >= min(capacity, 16)
            item = Transcript(uid, revision, text, final, start, until, text == stable,
                              align, align and len(text) >= min(2*capacity, 60), len(stable))
            self.emit("source", item)
            if preview:
                original, korean, preview_end = preview
                shown = Transcript(uid, revision, original, False, start, preview_end)
                self.emit("translation", (shown, korean, False))
            if not preview or preview[0] != text:
                self.translation_queue.put(item)
            recent = item
            if final:
                last_final = time.monotonic()
                windows.clear()
                record("segment", uid=uid, start=start, end=until, speech={"ja":text})
                start = until
                uid += 1
                revision = 0
                recent = None

        while not self.stop_event.is_set():
            try:
                part, pause = self.segments.get(timeout=.1)
            except queue.Empty:
                if stable and recent and recent.source == stable and not merging() and (
                        time.monotonic()-last_update > (1.15 if soft_pause else 2.2)):
                    send(stable, True, end)
                    stable = ""
                    soft_pause = False
                continue
            if isinstance(pause, Rollover):
                split = pause
                try:
                    if uid != part.utterance or not recent:
                        continue
                    # The trailing ASR hypothesis may have changed while translating.
                    # Compare only the proposed prefix, never discard newer speech.
                    match = next(((j, k) for j, k in split.boundaries
                                  if stable.startswith(part.source[:j])), None)
                    if not match:
                        continue
                    j, k = match
                    prefix = part.source[:j]
                    translated = split.korean[:k].rstrip()
                    remaining = recent.source[j:]
                    until = recent.end
                    # Interpolate only within the window containing the boundary.
                    offset, when = 0, start
                    for length, finish in windows:
                        if length >= j:
                            cut = when + (finish-when)*(j-offset)/(length-offset)
                            break
                        offset, when = length, finish
                    else:
                        continue
                    windows = [(n-j, t) for n, t in windows if n > j]
                    self.translation_queue.retire_draft(uid)
                    sealed = Transcript(uid, revision+1, prefix, True, start, cut)
                    split.sealed = (sealed, translated)
                    self.emit("source", sealed)
                    self.emit("translation", (sealed, translated, True))
                    record("segment", uid=uid, start=start, end=cut, reason="sentence",
                           speech={"ja":prefix, "ko":translated})
                    stable = stable[j:]
                    uid += 1
                    start = cut
                    revision = 0
                    recent = None
                    split.prefix = prefix
                    if remaining:
                        preview = None
                        tail = split.korean[k:].lstrip()
                        if tail:
                            # Keep the rest on screen even if its last words were
                            # recognized differently since. send() translates it again.
                            preview = (part.source[j:], tail, part.end)
                            split.preview = (part.source[j:], tail)
                        send(remaining, False, until, preview)
                finally:
                    split.done.set()
                continue
            last_update = time.monotonic()
            if soft_pause and stable and not merging() and (part.start - end > .55 or
                    re.match(r"^(?:はい|うん|いいえ|ありがとう|お疲れ|なるほど)", part.source.lstrip())):
                send(stable, True, end)
                stable = ""
            soft_pause = False
            if not stable:
                start = part.start
            combined = stable + part.source
            if part.final and not combined.strip():
                # The final pass rejected the only hypothesis. Take back its
                # visible draft and invalidate translations still in flight.
                if recent:
                    revision += 1
                    blank = Transcript(uid, revision, "", False, start, part.end)
                    self.emit("source", blank)
                    self.translation_queue.put(blank)
                    recent = None
                windows.clear()
                continue
            if not part.final:
                if not recent or recent.source != combined:
                    send(combined, False, part.end)
                continue
            end = part.end
            stable = combined
            windows.append((len(stable), end))
            soft_pause = pause and (merging() or joinable_pause(stable, end-start))
            if pause and not soft_pause:
                send(stable, True, end)
                stable = ""
            else:
                send(stable, False, end)

    def _claim(self, lane, part):
        uid = part.utterance
        if uid in self.sealed:
            return None
        draft = self.drafts.setdefault(uid, Draft())
        if part.revision <= draft.revision:
            return None
        if not part.source:
            self.drafts[uid] = Draft(revision=part.revision)
            return None
        for other, job in self.active.items():
            if job.utterance == uid and job.source == part.source:
                # Promote an in-flight draft to final without a second request.
                if part.revision > job.revision:
                    self.active[other] = part
                return None
        self.active[lane] = part
        if draft.source == part.source and draft.raw:
            return draft.raw, [], None, ("", "")
        pending = self.pending_turns[lane]
        turns = [pending.pop(i) for i in sorted(pending) if i < uid]
        # Snapshot the last accepted display, not a lane's private last response.
        # A failed or late request must never become the next revision's guide.
        visible = draft.visible if len(self.lanes) > 1 else None
        if visible and visible["revision"] >= part.revision:
            visible = None
        prefix = draft.reusable(part) if len(self.lanes) > 1 else ("", "")
        ja, ko = prefix
        if ja and visible:
            visible = dict(visible, ja=visible["ja"][len(ja):].lstrip(),
                           ko=visible["ko"][len(ko):].lstrip())
            if not visible["ja"] or not visible["ko"]:
                visible = None
        return None, turns, visible, prefix

    def _stream(self, part, prefix, raw):
        ja, ko = prefix
        text, _ = read_translation(raw, part.source[len(ja):], streaming=True)
        if not presentable(part.source[len(ja):], text):
            return  # Wait for the whole answer instead of flashing remarks.
        text = show_kana(text)
        if ko and text.strip():
            text = ko + " " + text.lstrip()
        if not text or not safe_partial(part.source, text) or added_ellipsis(part.source, text):
            return
        with self.publication:
            draft = self.drafts.get(part.utterance)
            if self.stop_event.is_set() or draft is None or draft.revision >= part.revision:
                return
            if draft.visible:
                if draft.visible["revision"] > part.revision:
                    return
                old = draft.visible["ko"]
                # Never clear or retype a visible sentence. Stream extensions
                # immediately; a changed suffix must first catch up in length.
                if text == old or len(text) < len(old):
                    return
                if not text.startswith(old) and not text.startswith(old[:max(4, len(old)*2//3)]):
                    return
            draft.visible = dict(revision=part.revision, ja=part.source, ko=text, incomplete=True)
            self.emit("translation", (part, text, False))

    def _confirm(self, part, text):
        uid = part.utterance
        self.sealed.add(uid)
        self.drafts.pop(uid, None)
        if len(self.lanes) > 1:
            turn = dict(utterance_id=uid, revision=part.revision, ja=part.source, ko=text)
            for pending in self.pending_turns.values():
                pending[uid] = turn

    def _live(self, lane=None):
        lane = lane or self.translator
        while not self.stop_event.is_set():
            part = self.translation_queue.get(self.stop_event)
            if part is None:
                return
            if part.source and not part.final and not getattr(lane, "accepts_draft", lambda _: True)(part):
                continue  # Skip before claiming, so the confirmed text still gets its own request.
            with self.publication:
                claim = self._claim(lane, part)
            if claim is None:
                continue
            raw, turns, visible, prefix = claim
            ja, ko = prefix
            cached = raw is not None
            began = time.monotonic()
            if not cached:
                kwargs = {"confirmed": turns} if turns else {}
                if visible:
                    kwargs["visible_draft"] = visible
                request = part
                if ja:
                    request = replace(part, source=part.source[len(ja):])
                    kwargs["retained"] = {"ja": ja, "ko": ko}
                raw = lane.translate_transcript(request, partial(self._stream, part, prefix),
                                                self.stop_event, **kwargs)
            if self.stop_event.is_set():
                return
            with self.publication:
                part = self.active.pop(lane)
                draft = self.drafts.get(part.utterance)
                if (draft is None or draft.revision >= part.revision or not raw or
                        (draft.visible and draft.visible["revision"] > part.revision)):
                    continue
                original = raw
                raw, problem = clean(part.source[len(ja):], raw)
                if problem:
                    record("cleanup", uid=part.utterance, revision=part.revision, final=part.final,
                           reason=problem, speech={"ja": part.source, "ko": original})
                if not raw and not part.final:
                    continue  # The next revision replaces this draft anyway.
                text, boundaries = read_translation(raw, part.source[len(ja):], allow_clause=part.long_turn)
                if ja and raw:
                    if not text.strip():
                        continue
                    boundaries = [(len(ja), len(ko))] + [
                        (len(ja)+j, len(ko)+1+k) for j, k in boundaries]
                    text = ko + " " + text
                    raw = ko + " " + raw
                elif ja and not problem:
                    raw = text = ko  # Nothing but a drawn-out sound followed.
                outro = unsupported_outro(part.source, text)
                if not outro and not (part.final and problem):
                    self._publish(lane, part, draft, raw, text, boundaries, began, cached)
                    continue
            if not part.final:
                continue
            # Kanji left in an otherwise good translation still beats no subtitle.
            usable = (raw, text, boundaries) if problem == UNTRANSLATED and not outro else None
            # Correct remarks, untranslated words or a suspected invented sign-off on the original connection.
            content = {"phase":"translate", "current":part.source, "utterance_id":part.utterance, "final":True}
            if problem == UNTRANSLATED:
                content["left_in_japanese"] = japanese_words(original)
            raw = lane.request(
                "Translate the complete Japanese input into Korean only. No ellipses, omissions, or invented sign-off. "
                "The words in left_in_japanese were wrongly left untranslated: give their Korean meaning, or their "
                "sound in Hangul if they are names. Use no Japanese or Chinese characters at all. "
                "Reply with the subtitle text alone: no remarks, quotes of the input or line breaks.",
                content, self.settings["model"], lambda _:None, self.stop_event)
            if self.stop_event.is_set():
                continue
            raw, _ = clean(part.source, raw or "")
            text, boundaries = read_translation(raw, part.source)
            if usable and (not text.strip() or unsupported_outro(part.source, text)):
                raw, text, boundaries = usable
            with self.publication:
                if not text.strip() or unsupported_outro(part.source, text):
                    self.emit("context_status", "번역이 올바르지 않아 해당 구간을 미확정으로 남겼습니다.")
                elif part.utterance not in self.sealed:
                    self._publish(lane, part, draft, raw, text, boundaries, began, False)

    def _publish(self, lane, part, draft, raw, text, boundaries, began, cached):
        if added_ellipsis(part.source, text):
            text = re.sub(r"(?:…+|\.{3,})\s*$", "", text).rstrip()
        if not text.strip() or self.stop_event.is_set():
            return
        draft.revision = part.revision
        draft.source, draft.raw = part.source, raw
        draft.visible = dict(revision=part.revision, ja=part.source, ko=text)
        draft.aligned = {ja: ko for ja, ko in draft.aligned.items()
                         if part.source.startswith(ja) and text.startswith(ko)}
        for j, k in boundaries:
            if sentence_ends(text[:k]):
                draft.aligned[part.source[:j]] = text[:k]
        if sentence_ends(text) and re.search(
                r"(?:[。！？!?]|です|ます|でした|ました|ません|だよ|だね)[ねよか]?$", part.source):
            draft.aligned[part.source] = text
        record("live", uid=part.utterance, revision=part.revision, final=part.final,
               lane=getattr(lane, "lane", None), cached=cached, speech={"ja":part.source, "ko":text})
        if not cached:
            self.emit("translation_time", time.monotonic()-began)
        layout = self.settings.get("layout")
        overflow = two_line_overflow(text, layout.measure, layout.width) if layout else (
            two_line_overflow(text, len, self.settings.get("line_capacity", 32)))
        if not part.final and overflow is not None:
            boundaries.extend((len(ja), len(ko)) for ja, ko in draft.earlier.items()
                              if part.source.startswith(ja) and text.startswith(ko)
                              and (part.long_turn or not ko.endswith(",")))
            boundaries = [(j, k) for j, k in boundaries
                          if part.source[j:].strip() and text[k:].strip()]
            if part.block_end and sentence_ends(text):
                boundaries.append((len(part.source), len(text)))
            if boundaries:
                boundaries.sort(key=lambda pair: (text[pair[1]-1] == ",",
                                                  pair[1] > overflow, abs(pair[1]-overflow)))
                split = Rollover(text, boundaries)
                self.segments.put((part, split))
                while not self.stop_event.is_set() and not split.done.wait(.05):
                    pass
                if split.sealed:
                    self._confirm(*split.sealed)
                    if split.preview:
                        # The visible tail belongs to the next ID. Do not retype it.
                        tail_ja, tail_ko = split.preview
                        next_draft = self.drafts.setdefault(part.utterance+1, Draft())
                        next_draft.revision = 0
                        next_draft.visible = dict(revision=0, ja=tail_ja, ko=tail_ko)
                    if len(self.lanes) == 1:
                        lane.commit_prefix(part, split.prefix, bool(split.preview))
                    return
        # Keep only exact bilingual prefixes still present. Avoid growing the
        # lookup table with invalidated ASR/translation hypotheses.
        draft.earlier = {ja: ko for ja, ko in draft.earlier.items()
                         if part.source.startswith(ja) and text.startswith(ko)}
        for j, k in boundaries:
            draft.earlier[part.source[:j]] = text[:k]
        if part.final:
            self._confirm(part, text)
        elif sentence_ends(text):
            # Commit only when a later stable window confirms this exact prefix.
            draft.earlier[part.source] = text
        if not self.stop_event.is_set():
            self.emit("translation", (part, text, True))

    def _summarize(self):
        from .auth import AuthError
        from .translation import TranslationError
        disabled = False
        while not self.stop_event.is_set():
            if not self.summary_ready.wait(.3):
                continue
            self.summary_ready.clear()
            if disabled:
                continue
            job = self.memory.summary_job()
            if job is None:
                continue
            start, end, content = job
            try:
                summary = self.translator.request(SUMMARY_INSTRUCTIONS, content, self.settings["model"],
                                                  lambda _: None, self.stop_event, deadline=40)
                if summary and not self.stop_event.is_set() and self.memory.apply_summary(start, end, summary):
                    self.emit("context_status", f"대화 {end}구간을 요약했습니다.")
            except (AuthError, TranslationError):
                # Keep unsummarized turns intact, and do not send repeated automatic retries.
                disabled = True
                self.emit("context_status", "요약하지 못해 원문을 참고합니다.")

    def stop(self):
        with self.stop_lock:
            if self.stop_event.is_set():
                return
            self.stop_event.set()
            self.asr_queue.clear()
            self.translation_queue.clear()
            self.summary_ready.set()
            record("stop", failed=self.failed)
            for cancel in (self.recognizer.cancel, self.translator.cancel):
                worker = threading.Thread(target=cancel, daemon=True)
                self.threads.append(worker)
                worker.start()

    def alive(self):
        with self.stop_lock:
            return any(thread.is_alive() for thread in self.threads)
