"""What happens between pressing Start and the first subtitle: one question, then two preparations."""
from __future__ import annotations

import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import ttk

from . import theme

QUESTION = "번역 품질 향상을 위해\n사전 조사를 진행하시겠습니까?"
NO_SEARCH = "Gemini는 웹 검색을 지원하지 않아\n사전 조사를 할 수 없습니다."
PLACEHOLDER = "번역하려는 주제를 간단히 설명해 주세요."
MAX_PROMPT = 6000


def prepare_together(conversation, load, prompt, stop, *, check=lambda: None, waiting=lambda: None):
    """Research (if asked) and load speech recognition at the same time.

    Return (note, recognizer), or None when stopped. If one side fails, stop the
    other at once and raise the original error, not the cancellation it caused.
    """
    load_errors = []

    def loading():
        try:
            return load()
        except BaseException as exc:
            if not stop.is_set():
                load_errors.append(exc)
                stop.set()
                conversation.cancel()
            raise

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="recognizer-ready") as pool:
        recognizer = pool.submit(loading)
        try:
            check()
            # Nothing from an earlier broadcast is carried over.
            note = conversation.prepare(prompt, {}, stop)
            if not stop.is_set() and conversation.ready:
                if not recognizer.done():
                    waiting()
                loaded = recognizer.result()
                if loaded is not None and not stop.is_set():
                    return note, loaded
        except BaseException:
            stop.set()
            conversation.cancel()
            if load_errors:
                raise load_errors[0] from None
            raise
        stop.set()
        conversation.cancel()
    if load_errors:
        raise load_errors[0]
    return None


class StartDialog(tk.Toplevel):
    """Ask whether to research first. Calls submit("") for no, submit(topic) for yes.

    Without search there is nothing to choose: explain it, and yes starts right away.
    Closing the window cancels the start.
    """
    def __init__(self, parent, submit, previous="", scale=1., search=True):
        super().__init__(parent)
        self.withdraw()
        self.submit, self.previous, self.scale, self.search = submit, previous, scale, search
        self.title("번역 시작")
        self.configure(bg=theme.CANVAS)
        self.resizable(False, False)
        self.transient(parent)
        self.bind("<Escape>", lambda _: self.destroy())
        self.page = None
        self.ask()
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width()-self.winfo_reqwidth())//2
        y = parent.winfo_rooty() + round(90*scale)
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.deiconify()
        # The subtitle popup is topmost and must not cover a window that blocks the app.
        self.attributes("-topmost", True)
        self.grab_set()
        self.focus_force()

    def _new_page(self):
        if self.page is not None:
            self.page.destroy()
        self.page = ttk.Frame(self, padding=round(20*self.scale))
        self.page.pack(fill="both", expand=True)
        return self.page

    def _finish(self, prompt):
        self.destroy()
        self.submit(prompt)

    def ask(self):
        page = self._new_page()
        ttk.Label(page, text=QUESTION if self.search else NO_SEARCH, font=("맑은 고딕", 12, "bold"), justify="center").pack(
            padx=round(24*self.scale), pady=(0, round(18*self.scale)))
        row = ttk.Frame(page)
        row.pack()
        self.yes = ttk.Button(row, text="예", width=9, style="Accent.TButton",
                              command=self.write_topic if self.search else lambda: self._finish(""))
        self.yes.pack(side="left")
        if not self.search:
            return
        self.no = ttk.Button(row, text="아니요", width=9, command=lambda: self._finish(""))
        self.no.pack(side="left", padx=(8, 0))

    def write_topic(self):
        page = self._new_page()
        self.topic = tk.Text(page, width=44, height=5, wrap="word", bg=theme.INPUT, fg=theme.TEXT,
                             insertbackground=theme.TEXT, selectbackground=theme.SELECTION,
                             selectforeground=theme.TEXT, relief="flat", padx=10, pady=10,
                             highlightthickness=1, highlightbackground=theme.BORDER,
                             highlightcolor=theme.FOCUS, font=("맑은 고딕", 11))
        self.topic.pack(fill="both", expand=True)
        self.placeholder = tk.Label(self.topic, text=PLACEHOLDER, bg=theme.INPUT, fg=theme.SECONDARY,
                                    font=("맑은 고딕", 11), bd=0, padx=0, pady=0, cursor="xterm")
        self.placeholder.bind("<Button-1>", lambda _: self.topic.focus_set())
        self.topic.insert("1.0", self.previous)
        self._show_placeholder()
        # The placeholder shows whenever the box is empty. Korean input reaches the
        # widget only once a syllable is complete, so also hide on the key itself.
        self.topic.bind("<KeyPress>", self._typing)
        self.topic.bind("<KeyRelease>", self._erased)
        self.topic.bind("<FocusOut>", lambda _: self._show_placeholder())
        self.topic.bind("<<Modified>>", self._changed)
        row = ttk.Frame(page)
        row.pack(fill="x", pady=(round(12*self.scale), 0))
        # No Tk variable: it could be garbage collected in the thread that prepares Whisper.
        self.hint = ttk.Label(row, foreground=theme.ERROR)
        self.hint.pack(side="left")
        ttk.Button(row, text="조사 시작", style="Accent.TButton", command=self.send_topic).pack(side="right")
        ttk.Button(row, text="이전", width=6, command=self.go_back).pack(side="right", padx=(0, 8))
        self.topic.focus_set()

    def go_back(self):
        self.previous = self._text()
        self.ask()

    def _text(self):
        return self.topic.get("1.0", "end-1c")

    def _show_placeholder(self):
        if not self._text():
            self.placeholder.place(x=0, y=0)

    def _typing(self, event):
        if event.keysym not in ("Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
                                "BackSpace", "Delete", "Left", "Right", "Up", "Down", "Escape"):
            self.placeholder.place_forget()

    def _erased(self, event):
        if event.keysym in ("BackSpace", "Delete"):
            self._show_placeholder()

    def _changed(self, _):
        if not self.topic.edit_modified():
            return
        self.topic.edit_modified(False)
        if self._text():
            self.placeholder.place_forget()
            self.hint.configure(text="")
        else:
            self._show_placeholder()

    def send_topic(self):
        topic = self._text().strip()
        if not topic:
            self.hint.configure(text="주제를 입력해 주세요.")
            self.topic.focus_set()
        elif len(topic) > MAX_PROMPT:
            self.hint.configure(text=f"{MAX_PROMPT:,}자 이내로 입력해 주세요.")
        else:
            self._finish(topic)
