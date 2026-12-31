from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Caption:
    utterance: int
    source: str = ""
    korean: str = ""
    source_revision: int = 0
    translation_revision: int = 0
    final: bool = False
    start: float = 0.
    end: float = 0.
    translated_source: str = ""


class Captions:
    def __init__(self):
        self.items = {}

    def source(self, transcript):
        item = self.items.setdefault(transcript.utterance, Caption(transcript.utterance))
        if transcript.revision >= item.source_revision:
            if not transcript.source and not item.final:
                # Retracted hypothesis: also refuse its late translations.
                item.korean = item.translated_source = ""
                item.translation_revision = transcript.revision
            item.source = transcript.source
            item.source_revision = transcript.revision
            item.start, item.end = transcript.start, transcript.end
        return item

    def translation(self, transcript, korean, completed):
        item = self.items.setdefault(transcript.utterance, Caption(transcript.utterance))
        if transcript.revision < item.translation_revision or item.final:
            return item
        item.translation_revision = transcript.revision
        item.korean = korean
        item.translated_source = transcript.source
        item.final = transcript.final and completed
        return item

    def current(self):
        rows = self.visible()
        return rows[-1] if rows else None

    def visible(self):
        return [self.items[k] for k in sorted(self.items) if self.items[k].source or self.items[k].korean]

    def display_current(self):
        rows = self.display_rows()
        return rows[-1] if rows else None

    def display_rows(self):
        return [self.items[k] for k in sorted(self.items) if self.items[k].korean.strip()]

    def previous(self):
        if not self.items:
            return None
        current = max(self.items)
        earlier = [key for key, item in self.items.items() if key < current and item.final]
        return self.items[max(earlier)] if earlier else None

    def finalized(self):
        return [self.items[key] for key in sorted(self.items) if self.items[key].final]


class DisplayPacer:
    """Hold back changed wording briefly, so words are not replaced while being read.

    New captions, text that only grows, confirmations and retractions appear at
    once. Holding a growing text would freeze a half-received translation.
    """
    INTERVAL = 1.

    def __init__(self, interval=INTERVAL):
        self.interval = interval
        self.shown = {}
        self.changed = {}

    def rows(self, captions, now):
        """Return [(utterance, korean, source)] and seconds until held text is due."""
        shown, changed, waits = {}, {}, []
        for item in captions.display_rows():
            uid = item.utterance
            text = item.korean.strip(), item.translated_source or item.source
            previous, since = self.shown.get(uid), self.changed.get(uid, now)
            if previous and not text[0].startswith(previous[0]):
                due = since + self.interval - now
                if due > 0 and not item.final:
                    text = previous
                    waits.append(due)
                else:
                    since = now
            shown[uid], changed[uid] = text, since
        self.shown, self.changed = shown, changed
        return [(uid, *shown[uid]) for uid in sorted(shown)], min(waits, default=None)


def srt_timestamp(seconds):
    millis = max(0, round(seconds * 1000))
    hours, rem = divmod(millis, 3600000)
    minutes, rem = divmod(rem, 60000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def to_srt(items, bilingual=False):
    lines = []
    for i, item in enumerate(items, 1):
        text = item.korean + ("\n" + item.source if bilingual else "")
        lines.append(f"{i}\n{srt_timestamp(item.start)} --> {srt_timestamp(item.end)}\n{text}\n")
    return "\n".join(lines)
