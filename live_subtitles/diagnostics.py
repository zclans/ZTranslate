"""Bounded local event history. Only speech fields are sealed with Windows DPAPI."""
import base64
import json
import logging
import multiprocessing
from logging.handlers import RotatingFileHandler
from datetime import datetime
from uuid import uuid4
from collections import deque

from .storage import RUNTIME, _dpapi

PATH = RUNTIME / ("diagnostics.jsonl" if multiprocessing.current_process().name == "MainProcess"
                  else "recognition.jsonl")
RUN = uuid4().hex[:8]
logger = logging.Logger("captions")
try:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    logger.addHandler(RotatingFileHandler(PATH, maxBytes=2_000_000, backupCount=2,
                                          encoding="utf-8", delay=True))
except OSError:
    logger.addHandler(logging.NullHandler())


def record(stage, *, speech=None, **fields):
    event = dict(time=datetime.now().isoformat(timespec="milliseconds"), run=RUN, stage=stage, **fields)
    if speech:
        try:
            data = json.dumps(speech, ensure_ascii=False).encode()
            event["sealed"] = base64.b64encode(_dpapi(data, True)).decode()
        except OSError:
            event["speech_unavailable"] = True
    logger.info(json.dumps(event, ensure_ascii=False))


def recent(limit=150):
    lines = deque(maxlen=limit)
    merged = []
    for base in (PATH, RUNTIME / "recognition.jsonl"):
        lines.clear()
        for path in (base.with_suffix(".jsonl.2"), base.with_suffix(".jsonl.1"), base):
            if path.exists():
                with path.open(encoding="utf-8") as file:
                    lines.extend(file)
        merged.extend(lines)
    for line in sorted(merged, key=lambda row: row.partition(",")[0])[-limit:]:
        try:
            event = json.loads(line)
            sealed = event.pop("sealed", None)
            if sealed:
                event.update(json.loads(_dpapi(base64.b64decode(sealed), False)))
            yield event
        except (OSError, ValueError):
            continue
