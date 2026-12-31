"""Claude models through the installed, unmodified Claude Code and its own subscription login.

The app only starts `claude -p`. It never reads, stores or forwards the login.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .conversation import SESSION_GUIDE, ConversationSession
from .diagnostics import record
from .storage import RUNTIME
from .translation import TranslationError

MODEL = "claude-haiku-5-5"
CHOICES = ({"slug": MODEL, "display_name": "Claude Haiku 5.5 (구독)"},
           {"slug": "claude-sonnet-5-6", "display_name": "Claude Sonnet 5.6 (구독)"})
WORKDIR = RUNTIME / "claude"
EFFORT = "medium"
# A process keeps every draft it has seen. Replace it before that history
# makes each request slow and heavy on the subscription allowance.
CONTEXT_TOKENS = 50_000
KEPT_CHARS = 12_000
CITING = ("\nThe current date is {}. Cite each fact inline as a markdown link whose URL is copied exactly "
          "from the search results. Add no separate source list and no closing remarks.")
LOGIN = "Claude Code에 구독으로 로그인되어 있지 않습니다. 터미널에서 'claude auth login'을 실행해 주세요."


def is_claude(model):
    return bool(model) and model.startswith("claude-")


def executable():
    found = shutil.which("claude")
    local = Path.home() / ".local/bin/claude.exe"
    if not found and local.exists():
        found = str(local)
    if not found:
        raise TranslationError("Claude Code를 찾지 못했습니다. 설치하고 로그인한 뒤 다시 시작해 주세요.")
    return found


def environment():
    """Drop API keys and provider switches, so this can only use the subscription login."""
    kept = {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH"}
    env = {k: v for k, v in os.environ.items()
           if k.upper() in kept or not k.upper().startswith(("ANTHROPIC_", "CLAUDE"))}
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def launch(arguments, **options):
    WORKDIR.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([executable(), *arguments], cwd=WORKDIR, env=environment(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)


def check_login():
    try:
        process = launch(["auth", "status"], stdin=subprocess.DEVNULL)
        try:
            output, _ = process.communicate(timeout=15)
        finally:
            process.kill()
        status = json.loads(output)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise TranslationError("Claude Code의 로그인 상태를 확인하지 못했습니다.") from None
    if not status.get("loggedIn") or status.get("authMethod") != "claude.ai":
        raise TranslationError(LOGIN)


class Process:
    """One Claude Code conversation, exchanging JSON lines."""
    def __init__(self, model, system, effort, tools=""):
        WORKDIR.mkdir(parents=True, exist_ok=True)
        # A file avoids command-line length and quoting limits.
        prompt = WORKDIR / f"{'research' if tools else 'translate'}.txt"
        if not prompt.exists() or prompt.read_text(encoding="utf-8") != system:
            prompt.write_text(system, encoding="utf-8")
        arguments = ["-p", "--model", model, "--effort", effort, "--tools", tools,
                     "--system-prompt-file", str(prompt), "--setting-sources", "", "--strict-mcp-config",
                     "--disable-slash-commands", "--no-session-persistence", "--input-format", "stream-json",
                     "--output-format", "stream-json", "--include-partial-messages", "--verbose"]
        if tools:
            arguments += ["--allowedTools", tools]
        self.events = queue.Queue()
        self.child = launch(arguments, stdin=subprocess.PIPE)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.child.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    self.events.put(event)
        except (OSError, ValueError):
            pass
        self.events.put(None)

    def send(self, text):
        self.child.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}},
                                          ensure_ascii=False) + "\n")
        self.child.stdin.flush()

    def close(self):
        try:
            self.child.kill()
        except OSError:
            pass


def failure(result, limit):
    """Fixed Korean messages only: CLI errors may quote request content."""
    detail = str(result.get("result") or "").lower()
    status = result.get("api_error_status")
    if limit.get("status") == "rejected" or status == 429 or "limit reached" in detail or "hit your" in detail:
        reset = limit.get("resetsAt")
        when = time.strftime(" %m월 %d일 %H:%M에 초기화됩니다.", time.localtime(reset)) if reset else ""
        return TranslationError(f"Claude 구독 사용 한도에 도달해 번역을 중지했습니다.{when}")
    if status in (401, 403) or "login" in detail or "authenticat" in detail:
        return TranslationError(LOGIN)
    return TranslationError(f"Claude 요청을 완료하지 못했습니다 ({status or '실행 오류'}). 다시 시작해 주세요.")


def search_links(event):
    """Title and URL pairs from a WebSearch tool result, never from the model's own text."""
    links = {}
    content = event.get("message", {}).get("content")
    for block in content if isinstance(content, list) else ():
        if block.get("type") != "tool_result" or block.get("is_error"):
            continue
        body = block.get("content")
        if isinstance(body, list):
            body = "\n".join(part.get("text", "") for part in body)
        for match in re.finditer(r"Links: (?=\[)", body or ""):
            try:
                found, _ = json.JSONDecoder().raw_decode(body, match.end())
            except ValueError:
                continue
            links.update((link["url"], link.get("title")) for link in found if link.get("url"))
    return links


class ClaudeSession(ConversationSession):
    """Same contract as the ChatGPT session; the ongoing chain lives in a Claude Code process."""
    def __init__(self, account, model, notify=lambda _: None, connector=Process, *, lane=None):
        super().__init__(account, model, notify, connector, lane=lane)
        self.translation_effort = EFFORT
        self.briefing = {}
        self.confirmed = []
        self.spare = None
        self.fresh = True

    def _spawn(self, *arguments):
        try:
            process = self.connector(self.model, *arguments)
        except OSError:
            raise TranslationError("Claude Code를 실행하지 못했습니다. 설치 상태를 확인해 주세요.") from None
        with self.guard:
            if not self.cancelled.is_set():
                return process
        process.close()
        return None

    def _open(self, stop):
        if stop.is_set() or self.cancelled.is_set():
            return False
        self.briefing = json.loads(self.initial_input[1]["content"])
        self.socket = self._spawn(SESSION_GUIDE, self.translation_effort)
        return self.socket is not None

    def cancel(self):
        self.cancelled.set()
        self.ready = False
        with self.guard:
            processes, self.socket, self.spare = (self.socket, self.spare), None, None
        for process in processes:
            if process is not None:
                process.close()

    def _renew(self, size):
        """Boot the replacement early, then switch between two requests."""
        if size > CONTEXT_TOKENS*.8 and self.spare is None:
            self.spare = self._spawn(SESSION_GUIDE, self.translation_effort)
        if size > CONTEXT_TOKENS and self.spare is not None:
            with self.guard:
                old, self.socket, self.spare = self.socket, self.spare, None
            if old is not None:
                old.close()
            self.fresh = True
            record("context.renew", lane=self.lane, input_tokens=size)

    def _message(self, content, instructions):
        content = dict(content)
        turns = content.get("confirmed_turns") or ()
        self.confirmed.extend(turns)
        while len(self.confirmed) > 1 and sum(len(t["ja"])+len(t["ko"]) for t in self.confirmed) > KEPT_CHARS:
            self.confirmed.pop(0)
        if self.fresh:
            content = {"briefing": self.briefing, **content}
            if self.confirmed:
                content["confirmed_turns"] = self.confirmed
        text = json.dumps(content, ensure_ascii=False)
        return f"{text}\n\n{instructions}" if instructions else text

    def _roundtrip(self, content, stop, *, instructions=None, tools=None,
                   on_text=lambda _: None, on_event=lambda _: None, deadline=25):
        if stop.is_set() or self.cancelled.is_set():
            return None, None
        phase = content.get("phase", "research")
        researching = phase == "research"
        if researching:
            # Search results stay out of the translation conversation; only the briefing is carried over.
            process = self._spawn(instructions + CITING.format(time.strftime("%Y-%m-%d")), "medium",
                                  "WebSearch" if tools else "")
            message = json.dumps(content, ensure_ascii=False)
        else:
            process = self.socket
            if process is None and not self.cancelled.is_set():
                raise TranslationError("Claude 대화 연결이 없습니다. 다시 시작해 주세요.")
            message = self._message(content, instructions)
        if process is None:
            return None, None
        begin = time.monotonic()
        first_ms = None
        output, usage, limit, links = "", {}, {}, {}

        def report(status):
            record("request", model=self.model, phase=phase, status=status, lane=self.lane,
                   effort="medium" if researching else self.translation_effort,
                   reasoning_tokens=(usage.get("output_tokens_details") or {}).get("thinking_tokens"),
                   draft_revision=(content.get("visible_draft") or {}).get("revision"),
                   reused_chars=len((content.get("retained_prefix") or {}).get("ja", "")),
                   current_chars=len(content.get("current", "")) if phase == "translate" else None,
                   shared=len(content.get("confirmed_turns", ())),
                   input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                   cached_tokens=usage.get("cache_read_input_tokens"),
                   cache_write_tokens=usage.get("cache_creation_input_tokens"),
                   limit_used=((limit.get("unifiedWindows") or {}).get("five_hour") or {}).get("utilization"),
                   first_ms=first_ms, total_ms=round((time.monotonic()-begin)*1000),
                   uid=content.get("utterance_id"), revision=content.get("revision"))

        try:
            process.send(message)
            self.requests_sent += 1
            while not stop.is_set() and not self.cancelled.is_set():
                if time.monotonic()-begin > deadline:
                    report("timeout")
                    self.cancel()
                    raise TranslationError("Claude 응답이 지연되어 중지했습니다. 다시 시작해 주세요.")
                try:
                    event = process.events.get(timeout=.1)
                except queue.Empty:
                    continue
                if event is None:
                    raise OSError
                kind = event.get("type")
                if kind == "stream_event":
                    event = event.get("event", {})
                    delta = event.get("delta", {})
                    if event.get("type") == "message_start":
                        output = ""  # a retry, or the answer after a search
                    elif event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                        if first_ms is None:
                            first_ms = round((time.monotonic()-begin)*1000)
                        output += delta.get("text", "")
                        on_text(output)
                elif kind == "user" and researching:
                    links.update(search_links(event))
                elif kind == "rate_limit_event":
                    limit = event.get("rate_limit_info") or {}
                    if limit.get("isUsingOverage"):
                        report("overage")
                        raise TranslationError("구독에 포함된 사용량을 넘어 추가 요금이 생길 수 있어 번역을 중지했습니다.")
                elif kind == "result":
                    usage = event.get("usage") or {}
                    if event.get("is_error"):
                        report(event.get("api_error_status") or event.get("subtype") or "error")
                        raise failure(event, limit)
                    return self._finish(phase, event, links, usage, report, on_event)
            report("cancelled")
            return None, None
        except (OSError, ValueError):
            if stop.is_set() or self.cancelled.is_set():
                report("cancelled")
                return None, None
            report("disconnected")
            raise TranslationError("Claude Code가 예기치 않게 종료되었습니다. 다시 시작해 주세요.") from None
        finally:
            if researching:
                process.close()

    def _finish(self, phase, result, links, usage, report, on_event):
        text = str(result.get("result") or "").strip()
        reason = result.get("stop_reason")
        identifier = result.get("session_id")
        if phase != "research":
            self.fresh = False
        if reason not in (None, "end_turn", "stop_sequence") or not text:
            report(reason if text else "empty")
            if phase == "translate":
                # One declined or cut-off line stays unconfirmed; the broadcast goes on.
                self.notify("Claude가 번역하지 못한 구간이 있어 미확정으로 남겼습니다.")
                return None, None
            raise TranslationError("Claude가 이 요청을 완료하지 않았습니다. 조사 프롬프트를 확인해 주세요.")
        report("completed")
        if phase == "ready":
            # Any completed answer proves the login, the allowance and the conversation work.
            return "준비되었습니다.", identifier
        if phase == "research":
            if links:
                on_event({"type": "response.web_search_call.completed"})
            for match in re.finditer(r"\[[^\]]*\]\((https?://[^\s)]+)\)", text):
                if match[1] in links:
                    on_event({"annotation": dict(type="url_citation", url=match[1], title=links[match[1]],
                                                 start_index=match.start(), end_index=match.end())})
            self.briefing["completed_research"] = text
            return text, identifier
        self._renew(sum(usage.get(name) or 0 for name in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
        return text, identifier
