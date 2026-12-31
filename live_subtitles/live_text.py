"""A caption text surface that edits only the changed span, without clearing the widget."""
from __future__ import annotations

import tkinter as tk
import re
from bisect import bisect_right
from functools import lru_cache
from tkinter.font import Font


STOP = re.compile(r'(?:[。！？!?]+|(?<!\.)\.(?![.\dA-Za-z]))[”’」』")\]]*')


def sentence_ends(text):
    return any(m.end() == len(text) for m in STOP.finditer(text))


class ReadingLines:
    """Reflow only the changed end of the continuous text, including its previous word."""
    def __init__(self, measure):
        self.measure = lru_cache(maxsize=4096)(measure)
        self.text = ""
        self.width = 0
        self.starts = []
        self.lines = []

    def wrap(self, text, width):
        if width == self.width and text == self.text:
            return self.lines
        keep = start = 0
        if self.starts and width == self.width:
            match = 0
            limit = min(len(text), len(self.text))
            while match < limit and text[match] == self.text[match]:
                match += 1
            keep = max(0, bisect_right(self.starts, match) - 2)
            # Never skip edited leading whitespace or restart mid-token when
            # an unspaced Japanese word was split over several visual lines.
            while keep and not self.text[self.starts[keep]-1].isspace():
                keep -= 1
            start = self.starts[keep] if keep else 0
        del self.lines[keep:]
        del self.starts[keep:]
        self.text, self.width = text, width
        line = ""
        offset = start
        for token in re.finditer(r"\S+|[^\S\n]+|\n", text[start:]):
            word = token.group()
            pos = start + token.start()
            if word == "\n" or (line.strip() and not word.isspace()
                                and self.measure(line + word) > width):
                self.lines.append(line.rstrip())
                self.starts.append(offset if line else pos)
                line = ""
            if not line:
                if word.isspace():
                    continue
                offset = pos
            # Japanese and long words may have no spaces. Never truncate them.
            if not line and self.measure(word) > width:
                for i, char in enumerate(word):
                    if line and self.measure(line + char) > width:
                        self.lines.append(line)
                        self.starts.append(offset)
                        line, offset = "", pos+i
                    line += char
            else:
                line += word
        if line.strip():
            self.lines.append(line.rstrip())
            self.starts.append(offset)
        return self.lines


_ANCHOR = re.compile(r"\[\[(.*?)\]\]", re.DOTALL)


def read_translation(raw, source, streaming=False, *, allow_clause=False):
    """Strip alignment metadata even when a streaming delta bisects a marker."""
    pieces, boundaries = [], []
    pos = size = last_source = 0
    for marker in _ANCHOR.finditer(raw):
        chunk = raw[pos:marker.start()]
        pos = marker.end()
        pieces.append(chunk)
        size += len(chunk)
        if streaming:
            continue
        anchor = marker[1].strip()
        start = source.find(anchor)
        end = start + len(anchor)
        if (4 <= len(anchor) <= 24 and start >= 0 and source.rfind(anchor) == start
                and last_source < end < len(source)):
            boundaries.append((end, size - len(chunk) + len(chunk.rstrip())))
            last_source = end
    tail = raw[pos:]
    if streaming:
        tail = tail.partition("[[")[0].removesuffix("[")
    pieces.append(tail)
    text = "".join(pieces)
    if boundaries:
        # Check punctuation after removing all markers, so e.g. Vol.[[...]]22
        # and decimal points cannot become sentence breaks.
        stops = {match.end() for match in STOP.finditer(text)}
        sentences = [(j, k) for j, k in boundaries if k in stops]
        clauses = []
        if allow_clause:
            # Only model-aligned clauses, never arbitrary commas or numbers.
            clauses = [(j, k) for j, k in boundaries if k >= 2 and text[k-1] == ","
                       and not text[k-2].isdigit() and text[k:k+1].isspace()]
        boundaries = sentences + clauses
    return text, boundaries


def two_line_overflow(text, measure, width):
    lines = 1
    line = ""
    for word in re.finditer(r'\S+\s*', text):
        chunk = word.group()
        if line and measure((line + chunk).rstrip()) > width:
            lines += 1
            line = ""
        line += chunk
        if lines > 2 or measure(line.rstrip()) > width*2:
            return word.start()
        lines += chunk.count("\n")
        if "\n" in chunk:
            line = ""
    return None


class CaptionLayout:
    """Snapshot Tk glyph widths on the UI thread. Workers never call Tcl."""
    def __init__(self, font, width):
        self.width = width
        self.hangul = max(1, font.measure("한"))
        self.widths = {chr(i): font.measure(chr(i)) for i in range(32, 127)}

    @property
    def capacity(self):
        return max(1, self.width // self.hangul)

    def measure(self, text):
        return sum(self.widths.get(c, self.hangul) for c in text)


def caption_pages(text, font, width):
    """Keep short dialogue together; only roll over after two lines overflow."""
    pages = []
    while text:
        overflow = two_line_overflow(text, font.measure, width)
        if overflow is None:
            break
        stops = [m.end() for m in STOP.finditer(text) if text[m.end():].strip()]
        if not stops:
            break
        # Prefer the last complete sentence that fits, not each short sentence.
        pos = max((n for n in stops if n <= overflow), default=stops[0])
        pages.append(text[:pos])
        text = text[pos:].lstrip()
    return pages + [text]


def changed_span(previous: str, current: str):
    prefix = 0
    while prefix < min(len(previous), len(current)) and previous[prefix] == current[prefix]:
        prefix += 1
    suffix = 0
    while (suffix < len(previous)-prefix and suffix < len(current)-prefix
           and previous[len(previous)-1-suffix] == current[len(current)-1-suffix]):
        suffix += 1
    old_end = len(previous)-suffix
    new_end = len(current)-suffix
    return prefix, old_end, current[prefix:new_end]


class LiveCaptionText(tk.Text):
    def __init__(self, parent, **kwargs):
        self._caption = ""
        super().__init__(parent, width=1, height=1, wrap="word", relief="flat", borderwidth=0,
                         highlightthickness=0, padx=0, pady=0, state="disabled",
                         takefocus=False, insertwidth=0, cursor="arrow", **kwargs)

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = dict(cnf, **kwargs)
            cnf = None
        text = kwargs.pop("text", None)
        kwargs.pop("wraplength", None)  # Text wraps using its actual width, unlike Label.
        result = super().configure(cnf, **kwargs) if kwargs or cnf is not None else None
        if text is not None and text != self._caption:
            prefix, old_end, replacement = changed_span(self._caption, text)
            super().configure(state="normal")
            # Text's +Nc movement counts Unicode characters, even when its displayed
            # line.column indexes use two column units for a non-BMP character.
            self.replace(f"1.0+{prefix}c", f"1.0+{old_end}c", replacement)
            super().configure(state="disabled")
            self._caption = text
        return result

    config = configure

    def cget(self, key):
        return self._caption if key == "text" else super().cget(key)

    def fit_lines(self):
        count = self.count("1.0", "end-1c", "displaylines")
        lines = max(1, (count[0] if count else 0)+1)
        if int(super().cget("height")) != lines:
            super().configure(height=lines)
