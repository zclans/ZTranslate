"""Gemini models through the user's own Google AI Studio API key.

The free allowance is small, so both sessions share one Budget: confirmed speech always
gets a turn, and provisional translations only use what is left.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

from .conversation import SESSION_GUIDE, ConversationSession
from .diagnostics import record
from .storage import RUNTIME, atomic_json, load_secret, read_json, save_secret
from .translation import TranslationError, sse_data

API = "https://generativelanguage.googleapis.com/v1beta/models/"
KEY_PAGE = "https://aistudio.google.com/apikey"
KEY_FILE = RUNTIME / "gemini.dpapi"
USAGE_FILE = RUNTIME / "gemini_usage.json"
MODEL = "gemini-3.5-flash-lite"
CHOICES = ({"slug": MODEL, "display_name": "Gemini 3.5 Flash-Lite (API 키)"},
           {"slug": "gemini-3.1-flash-lite", "display_name": "Gemini 3.1 Flash-Lite (API 키)"})
EFFORT = "minimal"
KEPT_CHARS = 6_000  # every request repeats this much confirmed conversation
ATTEMPTS = 3
# Google shows free limits only inside AI Studio. Stay below the 10 to 15 requests
# a minute that projects report for Flash-Lite, and make the daily allowance last.
PER_MINUTE = 10
# A key with billing has no free daily stop, and the API does not tell which kind a key is.
PER_DAY = 500
DRAFTS_PER_MINUTE = 8
DRAFT_GAP = 7.
TURN_GAP = 6.  # seconds between confirmed subtitles, so they alone never exceed PER_MINUTE

NO_KEY = "Gemini API 키가 없습니다. 'Gemini 키' 버튼을 눌러 등록해 주세요."
BAD_KEY = "Gemini API 키가 올바르지 않습니다. 키를 다시 확인해 주세요. 방금 만든 키라면 1분쯤 뒤에 다시 시도해 주세요."
OFFLINE = "Gemini에 연결하지 못했습니다. 인터넷 연결을 확인한 뒤 다시 시작해 주세요."
DAILY = ("오늘 쓸 수 있는 Gemini 요청 한도를 모두 썼습니다. 한도는 한국 시간으로 오후 5시(여름에는 4시)에 "
         "초기화됩니다. 그때까지 다른 모델을 선택해 주세요.")
CAPPED = (f"요금이 나오지 않도록 이 모델의 번역을 하루 {PER_DAY}회에서 멈췄습니다. 한국 시간으로 오후 5시(여름에는 4시)에 "
          "초기화됩니다. 더 쓰려면 'Gemini 키' 창에서 제한을 풀거나 다른 모델을 선택해 주세요.")
LIMITED = "Gemini 요청 한도에 도달해 번역을 중지했습니다. 1분쯤 뒤에 다시 시작하거나 다른 모델을 선택해 주세요."


def is_gemini(model):
    return bool(model) and model.startswith("gemini-")


def load_key():
    if not KEY_FILE.exists():
        return None
    try:
        return load_secret(KEY_FILE).get("key") or None
    except (OSError, ValueError, RuntimeError):
        # Sealed by another Windows account or damaged.
        return None


def clean_key(text):
    key = text.strip()
    if not re.fullmatch(r"[A-Za-z0-9._\-]{20,300}", key):
        raise TranslationError("API 키 형식이 아닙니다. Google AI Studio에서 키 전체를 복사해 붙여 넣어 주세요.")
    return key


def save_key(text):
    key = clean_key(text)
    try:
        save_secret(KEY_FILE, {"key": key})
    except (OSError, RuntimeError):
        raise TranslationError("API 키를 저장하지 못했습니다. 앱 폴더에 쓸 수 있는지 확인해 주세요.") from None


def delete_key():
    try:
        KEY_FILE.unlink(missing_ok=True)
    except OSError:
        raise TranslationError("API 키를 삭제하지 못했습니다. 잠시 뒤 다시 시도해 주세요.") from None


def parse_error(body):
    """Reduce Google's error to (daily limit?, seconds to wait, invalid key?). Its text is never shown."""
    if isinstance(body, list):
        body = body[0] if body else {}
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    daily, wait, bad_key = False, None, False
    for detail in details if isinstance(details, list) else ():
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("violations") or ():
            daily |= "PerDay" in str(violation.get("quotaId"))
        match = re.fullmatch(r"(\d+(?:\.\d+)?)s", str(detail.get("retryDelay")))
        if match:
            wait = float(match[1])
        bad_key |= detail.get("reason") in ("API_KEY_INVALID", "API_KEY_EXPIRED")
    return daily, wait, bad_key


def failure(status, body=None):
    """Fixed Korean messages only: Google's text may quote the request or the key's project."""
    daily, _, bad_key = parse_error(body)
    if status == 401 or bad_key:
        return TranslationError(BAD_KEY)
    if status == 429:
        return TranslationError(DAILY if daily else LIMITED)
    if status == 402:
        return TranslationError("Google AI Studio의 선불 잔액이 부족합니다. 결제 상태를 확인하거나 다른 모델을 선택해 주세요.")
    if status == 403:
        return TranslationError("이 키로는 Gemini를 쓸 수 없습니다. Google AI Studio에서 프로젝트 인증이나 무료 등급 상태를 확인해 주세요.")
    if status == 404:
        return TranslationError("이 키로는 선택한 Gemini 모델을 쓸 수 없습니다. 다른 모델을 선택해 주세요.")
    if status in (408, 500, 502, 503, 504):
        return TranslationError("Gemini 서버가 혼잡해 응답하지 않습니다. 잠시 뒤 다시 시작해 주세요.")
    return TranslationError(f"Gemini 요청을 완료하지 못했습니다 ({status}). 다시 시작해 주세요.")


def quota_day(now=None):
    """The current date in US Pacific time, where Google resets the daily allowance."""
    local = (now or datetime.now(timezone.utc)) - timedelta(hours=8)
    def sunday(month, nth):
        first = datetime(local.year, month, 1, tzinfo=timezone.utc)
        return first + timedelta(days=(6-first.weekday()) % 7 + 7*(nth-1))
    # Windows has no time zone database for Python, so apply the US daylight saving rule here.
    if sunday(3, 2) + timedelta(hours=2) <= local < sunday(11, 1) + timedelta(hours=1):
        local += timedelta(hours=1)
    return local.date().isoformat()


class DailyLimit:
    """Counts today's requests per model on disk and stops at PER_DAY unless the user lifted it."""
    lock = threading.Lock()
    memory = {}  # keeps the limit working when the file cannot be written

    @classmethod
    def _load(cls):
        try:
            data = read_json(USAGE_FILE, {})
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        today = quota_day()
        counts = {}
        for source in (data, cls.memory.get(USAGE_FILE, {})):
            saved = source.get("models")
            if source.get("day") == today and isinstance(saved, dict):
                for model, count in saved.items():
                    if isinstance(count, int):
                        counts[model] = max(count, counts.get(model, 0))
        return {"day": today, "models": counts, "unlimited": data.get("unlimited") is True}

    @classmethod
    def unlimited(cls):
        with cls.lock:
            return cls._load()["unlimited"]

    @classmethod
    def set_unlimited(cls, value):
        with cls.lock:
            try:
                atomic_json(USAGE_FILE, cls._load() | {"unlimited": bool(value)})
            except OSError:
                raise TranslationError("설정을 저장하지 못했습니다. 앱 폴더에 쓸 수 있는지 확인해 주세요.") from None

    @classmethod
    def use(cls, model):
        """Count one request before it is sent, or raise when today's are used up."""
        with cls.lock:
            data = cls._load()
            used = data["models"].get(model, 0)
            if used >= PER_DAY and not data["unlimited"]:
                raise TranslationError(CAPPED)
            data["models"][model] = used + 1
            cls.memory[USAGE_FILE] = data
            try:
                atomic_json(USAGE_FILE, data)
            except OSError:
                pass


class Budget:
    """Requests of the last minute, shared by both sessions."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.sent = deque()
        self.blocked = 0.

    def _recent(self):
        now = self.clock()
        while self.sent and now - self.sent[0] >= 60:
            self.sent.popleft()
        return now

    def spare(self):
        """Whether a provisional translation may be sent now."""
        with self.lock:
            now = self._recent()
            return (now >= self.blocked and len(self.sent) < DRAFTS_PER_MINUTE
                    and (not self.sent or now - self.sent[-1] >= DRAFT_GAP))

    def take(self):
        """Use one request and return 0, or return how long to wait first."""
        with self.lock:
            now = self._recent()
            if now < self.blocked:
                return self.blocked - now
            if len(self.sent) >= PER_MINUTE:
                return 60 - (now - self.sent[0])
            self.sent.append(now)
            return 0

    def pause(self, seconds):
        with self.lock:
            self.blocked = max(self.blocked, self.clock() + seconds)


class Reply:
    """One streamed answer, read on its own thread so Stop never waits for the network."""
    def __init__(self, http, url, headers, body, timeout):
        self.events = queue.Queue()
        self.closed = False
        threading.Thread(target=self._read, args=(http, url, headers, body, timeout), daemon=True).start()

    def _read(self, http, url, headers, body, timeout):
        try:
            # A redirect would carry the key header to another address.
            with http.post(url, headers=headers, json=body, stream=True, timeout=(8, timeout),
                           allow_redirects=False) as response:
                if response.status_code != 200:
                    try:
                        detail = response.json()
                    except ValueError:
                        detail = None
                    self.events.put(("error", response.status_code, detail))
                    return
                for payload in sse_data(response.iter_lines(chunk_size=1)):
                    if self.closed:
                        return
                    self.events.put(("data", json.loads(payload), None))
            self.events.put(("end", None, None))
        except Exception:
            # Exceptions can contain headers. Only the fact of the failure leaves here.
            self.events.put(("lost", None, None))


class Service:
    """The key, the connection pool and the request budget of one translation."""
    def __init__(self, key):
        self._key = key
        self.http = requests.Session()
        self.budget = Budget()

    def headers(self):
        return {"x-goog-api-key": self._key}

    def check(self, model):
        """Validate the key and the model without using the generation allowance."""
        if not self._key:
            raise TranslationError(NO_KEY)
        try:
            with self.http.get(API + quote(model), headers=self.headers(), timeout=(8, 15),
                               allow_redirects=False) as response:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
        except requests.RequestException:
            raise TranslationError(OFFLINE) from None
        if status != 200:
            raise failure(status, body)

    def stream(self, model, body, timeout):
        return Reply(self.http, API + quote(model) + ":streamGenerateContent?alt=sse", self.headers(), body, timeout)


class GeminiSession(ConversationSession):
    """Same contract as the ChatGPT session. The API keeps nothing, so each request carries the context.

    There is no research: the free tier has no Google Search.
    """
    def __init__(self, account, model, notify=lambda _: None, connector=None, *, lane=None):
        super().__init__(account, model, notify, connector, lane=lane)
        self.translation_effort = EFFORT
        self.briefing = {}
        self.confirmed = []

    def accepts_draft(self, part):
        """Spend spare requests on text that speech recognition will not change any more."""
        return part.block_end and self.connector.budget.spare()

    def _open(self, stop):
        if stop.is_set() or self.cancelled.is_set():
            return False
        self.briefing = json.loads(self.initial_input[1]["content"])
        return True

    def _message(self, content, instructions):
        content = dict(content)
        self.confirmed.extend(content.pop("confirmed_turns", ()))
        while len(self.confirmed) > 1 and sum(len(t["ja"])+len(t["ko"]) for t in self.confirmed) > KEPT_CHARS:
            self.confirmed.pop(0)
        context = {"briefing": self.briefing}
        if self.confirmed:
            context["confirmed_turns"] = self.confirmed
        text = json.dumps({**context, **content}, ensure_ascii=False)
        return f"{text}\n\n{instructions}" if instructions else text

    def _wait(self, seconds, stop):
        until = time.monotonic() + seconds
        while time.monotonic() < until and not stop.is_set() and not self.cancelled.is_set():
            time.sleep(min(.1, max(0., until-time.monotonic())))

    def _roundtrip(self, content, stop, *, instructions=None, tools=None,
                   on_text=lambda _: None, on_event=lambda _: None, deadline=25):
        phase = content["phase"]
        if phase == "ready" and self.lane == "B":
            return "준비되었습니다.", None  # Session A has just proved the same key and allowance.
        if phase == "translate":
            deadline = min(deadline, 12)
        body = {"generationConfig": {"thinkingConfig": {"thinkingLevel": EFFORT}},
                "systemInstruction": {"parts": [{"text": SESSION_GUIDE}]},
                "contents": [{"role": "user", "parts": [{"text": self._message(content, instructions)}]}]}
        for attempt in range(1, ATTEMPTS+1):
            while not stop.is_set() and not self.cancelled.is_set():
                wait = self.connector.budget.take()
                if not wait:
                    break
                self._wait(min(wait, .5), stop)
            if stop.is_set() or self.cancelled.is_set():
                return None, None
            DailyLimit.use(self.model)
            outcome, value, detail = self._attempt(content, body, stop, on_text, deadline)
            if outcome == "cancelled":
                return None, None
            if outcome == "done":
                return self._finish(phase, value)
            # No status means the connection failed or the answer took too long.
            daily, wait, _ = parse_error(detail)
            retry = value in (None, 408, 500, 502, 503, 504) or value == 429 and not daily
            if not retry or attempt == ATTEMPTS:
                raise TranslationError(OFFLINE) if value is None else failure(value, detail)
            self.connector.budget.pause(min(60., max(wait or 0., 2.**(attempt-1))))

    def _attempt(self, content, body, stop, on_text, deadline):
        """Return ("done", text, None), ("failed", HTTP status, error) or ("cancelled", ...)."""
        phase = content["phase"]
        begin = time.monotonic()
        first_ms = None
        output, usage, candidate, blocked = "", {}, {}, False

        def report(status):
            record("request", model=self.model, phase=phase, status=status, lane=self.lane,
                   effort=self.translation_effort,
                   reasoning_tokens=usage.get("thoughtsTokenCount"),
                   draft_revision=(content.get("visible_draft") or {}).get("revision"),
                   reused_chars=len((content.get("retained_prefix") or {}).get("ja", "")),
                   current_chars=len(content.get("current", "")) if phase == "translate" else None,
                   shared=len(content.get("confirmed_turns", ())),
                   input_tokens=usage.get("promptTokenCount"), output_tokens=usage.get("candidatesTokenCount"),
                   cached_tokens=usage.get("cachedContentTokenCount"),
                   first_ms=first_ms, total_ms=round((time.monotonic()-begin)*1000),
                   uid=content.get("utterance_id"), revision=content.get("revision"))

        reply = self.connector.stream(self.model, body, deadline)
        self.requests_sent += 1
        try:
            while not stop.is_set() and not self.cancelled.is_set():
                if time.monotonic()-begin > deadline:
                    report("timeout")
                    return "failed", None, None
                try:
                    kind, value, detail = reply.events.get(timeout=.1)
                except queue.Empty:
                    continue
                if kind == "error" or kind == "data" and "error" in value:
                    if kind == "data":
                        value, detail = value["error"].get("code"), value
                    report(value)
                    return "failed", value, detail
                if kind == "data":
                    usage = value.get("usageMetadata") or usage
                    blocked = blocked or bool((value.get("promptFeedback") or {}).get("blockReason"))
                    current = (value.get("candidates") or [{}])[0]
                    candidate = {**candidate, **current}
                    text = "".join(part.get("text", "") for part in (current.get("content") or {}).get("parts", ())
                                   if not part.get("thought"))
                    if text:
                        if first_ms is None:
                            first_ms = round((time.monotonic()-begin)*1000)
                        output += text
                        on_text(output)
                elif kind == "lost" or not (candidate.get("finishReason") or blocked):
                    report("disconnected")
                    return "failed", None, None
                else:
                    reason = "BLOCKED" if blocked else candidate["finishReason"]
                    report("completed" if reason == "STOP" and output.strip() else reason)
                    return "done", output.strip() if reason == "STOP" else "", None
            report("cancelled")
            return "cancelled", None, None
        finally:
            reply.closed = True

    def _finish(self, phase, text):
        if phase == "ready":
            return "준비되었습니다.", None  # Any completed answer proves the key and allowance work.
        if not text:
            # One declined or cut-off line stays unconfirmed; the broadcast goes on.
            self.notify("Gemini가 번역하지 못한 구간이 있어 미확정으로 남겼습니다.")
            return None, None
        return text, None
