"""The window where the user enters, replaces or deletes their Gemini API key."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from . import gemini, theme
from .translation import TranslationError

ISSUE = "1. Google 계정으로 로그인해 무료 키를 만들고 복사하세요. 키가 안 보이면 'Create API key'를 누르세요."
ACCOUNT = ("평소 쓰는 계정 대신 서브 계정이나 새 Google 계정을 추천합니다. "
           "원래는 소비자용이 아닌 개발 용도로 발급되는 키라서, 결제를 연결한 프로젝트의 키를 쓰면 "
           "요금이 나올 수 있습니다. 발급 페이지에서 '무료 등급'인지 확인하세요.")
PASTE = "2. 복사한 키를 붙여 넣고 등록하세요. 키는 이 PC에 암호화해 저장하고 Google에만 보냅니다."
POLICY = ("무료 키로 보낸 자막 원문과 번역은 Google이 제품 개선에 쓰고 사람이 검토할 수 있습니다. "
          "개인적인 통화나 비밀 내용에는 쓰지 마세요. 만 18세 이상만 쓸 수 있습니다.")


UNLIMITED = f"하루 {gemini.PER_DAY}회 제한 풀기 (유료 키는 요금이 계속 나올 수 있음)"
CONFIRM = (f"앱은 모델마다 하루 {gemini.PER_DAY}회에서 번역을 멈춰 요금이 계속 나오는 것을 막습니다.\n\n"
           "결제를 연결한 키라면 제한을 푼 뒤 쓰는 만큼 요금이 나올 수 있습니다. 제한을 풀까요?")


class KeyDialog(tk.Toplevel):
    """Lead from creating a key to a stored one. check(key) raises when Google refuses it.

    Calls saved() or deleted() after the stored key has changed. Never shows a stored key.
    """
    def __init__(self, parent, check, saved, deleted, scale=1.):
        super().__init__(parent)
        self.withdraw()
        self.check, self.saved, self.deleted = check, saved, deleted
        self.results = queue.Queue()
        self.title("Gemini API 키")
        self.configure(bg=theme.CANVAS)
        self.resizable(False, False)
        self.transient(parent)
        self.bind("<Escape>", lambda _: self.destroy())
        page = ttk.Frame(self, padding=round(18*scale))
        page.pack(fill="both", expand=True)
        wrap, gap = round(380*scale), round(10*scale)
        has_key = bool(gemini.load_key())
        if has_key:
            ttk.Label(page, text="등록된 키가 있습니다. 새 키를 등록하면 바뀝니다.",
                      foreground=theme.BRAND).pack(anchor="w", pady=(0, gap))
        ttk.Label(page, text=ISSUE, wraplength=wrap, justify="left").pack(anchor="w")
        ttk.Label(page, text=ACCOUNT, wraplength=wrap, justify="left", foreground=theme.ERROR).pack(
            anchor="w", pady=(round(6*scale), 0))
        ttk.Button(page, text="키 발급 페이지 열기", command=self.open_page).pack(anchor="w", pady=gap)
        ttk.Label(page, text=PASTE, wraplength=wrap, justify="left").pack(anchor="w")
        field = ttk.Frame(page)
        field.pack(fill="x", pady=(round(6*scale), 0))
        self.paste_button = ttk.Button(field, text="붙여넣기", width=8, command=self.paste)
        self.paste_button.pack(side="right", padx=(8, 0))
        self.entry = ttk.Entry(field, show="•", width=34)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda _: self.save())
        self.hint = ttk.Label(page, foreground=theme.ERROR, wraplength=wrap, justify="left")
        self.hint.pack(anchor="w")
        ttk.Label(page, text=POLICY, wraplength=wrap, justify="left", foreground=theme.SECONDARY).pack(
            anchor="w", pady=(0, gap))
        self.unlimited = tk.BooleanVar(self, value=gemini.DailyLimit.unlimited())
        self.limit_check = tk.Checkbutton(
            page, text=UNLIMITED, variable=self.unlimited, command=self.change_limit, bg=theme.CANVAS,
            fg=theme.TEXT, activebackground=theme.CANVAS, activeforeground=theme.TEXT,
            selectcolor=theme.INPUT, highlightthickness=0, bd=0, padx=0)
        self.limit_check.pack(anchor="w", pady=(0, gap))
        row = ttk.Frame(page)
        row.pack(fill="x")
        self.save_button = ttk.Button(row, text="등록", width=8, style="Accent.TButton", command=self.save)
        self.save_button.pack(side="right")
        ttk.Button(row, text="취소", width=8, command=self.destroy).pack(side="right", padx=(0, 8))
        self.delete_button = ttk.Button(row, text="키 삭제", width=8, command=self.delete,
                                        state="normal" if has_key else "disabled")
        self.delete_button.pack(side="left")
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width()-self.winfo_reqwidth())//2
        y = parent.winfo_rooty() + round(60*scale)
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.deiconify()
        # The subtitle popup is topmost and must not cover a window that blocks the app.
        self.attributes("-topmost", True)
        self.grab_set()
        self.focus_force()
        self.entry.focus_set()

    def change_limit(self):
        """Applies at once: it does not depend on entering a key."""
        on = self.unlimited.get()
        if on and not messagebox.askyesno("하루 제한 풀기", CONFIRM, icon="warning", default="no", parent=self):
            self.unlimited.set(False)
            return
        try:
            gemini.DailyLimit.set_unlimited(on)
        except TranslationError as exc:
            self.unlimited.set(not on)
            self._say(str(exc))

    def open_page(self):
        # Step aside for the browser, which a topmost window would cover.
        self.attributes("-topmost", False)
        webbrowser.open(gemini.KEY_PAGE)

    def paste(self):
        try:
            text = self.clipboard_get()
        except tk.TclError:
            text = ""
        self.entry.delete(0, "end")
        self.entry.insert(0, text.strip())
        self._say("" if text.strip() else "복사한 내용이 없습니다. 키를 먼저 복사해 주세요.")

    def _say(self, text, color=theme.ERROR):
        self.hint.configure(text=text, foreground=color)

    def _enable(self, on):
        for widget in (self.entry, self.paste_button, self.save_button):
            widget.configure(state="normal" if on else "disabled")

    def save(self):
        if str(self.save_button.cget("state")) == "disabled":
            return
        try:
            key = gemini.clean_key(self.entry.get())
        except TranslationError as exc:
            self._say(str(exc))
            self.entry.focus_set()
            return
        self._enable(False)
        self._say("키를 확인하고 있습니다.", theme.SECONDARY)

        def verify():
            try:
                self.check(key)
                self.results.put(None)
            except TranslationError as exc:
                self.results.put(str(exc))
            except Exception:
                self.results.put(gemini.OFFLINE)
        threading.Thread(target=verify, daemon=True).start()
        self.after(50, self._verified, key)

    def _verified(self, key):
        # Closing the window ends this timer, so a cancelled key is never stored.
        try:
            problem = self.results.get_nowait()
        except queue.Empty:
            self.after(50, self._verified, key)
            return
        if problem is None:
            try:
                gemini.save_key(key)
            except TranslationError as exc:
                problem = str(exc)
        if problem:
            self._enable(True)
            self._say(problem)
            self.entry.focus_set()
            return
        self.destroy()
        self.saved()

    def delete(self):
        if not messagebox.askyesno("Gemini API 키", "이 PC에 저장한 Gemini API 키를 삭제할까요?", parent=self):
            return
        try:
            gemini.delete_key()
        except TranslationError as exc:
            self._say(str(exc))
            return
        self.destroy()
        self.deleted()
