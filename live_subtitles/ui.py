from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

from .audio import list_devices
from .auth import AuthError, ChatGPTAccount
from .captions import Captions, DisplayPacer, to_srt
from .pipeline import LivePipeline
from .recognition import Recognizer
from .storage import ROOT, RUNTIME, atomic_json, read_json
from .diagnostics import record
from .translation import TranslationError, Translator, choose_lightweight, preferred_model, DEFAULT_MODEL
from .conversation import ParallelConversation
from .startup import StartDialog, prepare_together
from .gemini_key import KeyDialog
from . import claude
from . import gemini
from . import theme
from . import update
from .live_text import CaptionLayout, ReadingLines, changed_span
from tkinter.font import Font

BG, CARD, FIELD = theme.CANVAS, theme.SURFACE, theme.INPUT
INK, MUTED, ACCENT = theme.TEXT, theme.SECONDARY, theme.BRAND


class Overlay(tk.Toplevel):
    MIN_WIDTH, MIN_HEIGHT = 600, 340
    MIN_FONT, MAX_FONT = 10, 44

    def __init__(self, parent, font_size, show_source, opacity, on_change=None, bounds_path=None):
        super().__init__(parent)
        self.withdraw()
        self.title("실시간 번역 자막")
        self.configure(bg=theme.CAPTION_BG)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        scale = self.winfo_fpixels("1i") / 96
        self.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)
        width = max(self.MIN_WIDTH, min(round(800 * scale), int(self.winfo_screenwidth() * .78)))
        height = max(self.MIN_HEIGHT, round(340 * scale))
        self.bounds_path = bounds_path
        self._save_job = None
        self._saved_bounds = None
        x = (self.winfo_screenwidth()-width)//2
        y = max(0, self.winfo_screenheight()-height-round(170*scale))
        x, y, width, height = self._restore_bounds((x, y, width, height))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.size, self.show_source = font_size, show_source
        self._layout_job = None
        self.on_change = on_change
        self._offset = 0
        self._overflow = 0
        self._total = 0
        self._items = {}
        self._wrapped = {}
        self._snapshot = ((), "")
        self._captions = None
        self._pacer = DisplayPacer()
        self._pace_job = None
        self.inactive_status = None
        self.opacity = min(10, max(1, int(opacity*10 + .5))) / 10
        self.attributes("-alpha", self.opacity)
        bar = tk.Frame(self, bg=theme.CAPTION_BAR, height=28)
        self.bar = bar
        bar.pack(fill="x", pady=(5, 0))
        self.tag = tk.Label(bar, text="일본어 → 한국어", fg=theme.CAPTION_SECONDARY,
                            bg=theme.CAPTION_BAR, font=("맑은 고딕", 8), anchor="w", padx=12)
        self.close_button = tk.Button(bar, text="×", command=self.withdraw, fg=theme.CAPTION_SECONDARY,
                                      bg=theme.CAPTION_BAR, activebackground=theme.CAPTION_BG,
                                      activeforeground=theme.CAPTION_TEXT, relief="flat", padx=8, pady=0)
        self.close_button.grid(row=0, column=2, padx=(0, 6))
        bar.columnconfigure(0, weight=1)
        self.options = tk.Frame(bar, bg=theme.CAPTION_BAR)
        self.options.grid(row=0, column=1)
        self._stacked = False
        style = ttk.Style(self)
        dark, light = theme.CAPTION_BAR, theme.CAPTION_TEXT
        style.configure("Overlay.TCombobox", padding=(6, 3), arrowsize=13,
                        bordercolor=theme.CAPTION_BG, lightcolor=dark, darkcolor=dark)
        style.map("Overlay.TCombobox", **{
            key: [("readonly", color)] for key, color in (
                ("background", dark), ("fieldbackground", dark), ("foreground", light),
                ("selectbackground", dark), ("selectforeground", light), ("arrowcolor", light),
                ("bordercolor", "#505050"), ("lightcolor", dark), ("darkcolor", dark))})
        def option(label, values, selected):
            box = ttk.Combobox(self.options, style="Overlay.TCombobox", state="readonly", width=5,
                               font=("맑은 고딕", 9), height=10, values=values)
            popdown = self.tk.call("ttk::combobox::PopdownWindow", box)
            self.tk.call(f"{popdown}.f.l", "configure", "-background", dark, "-foreground", light,
                         "-selectbackground", "#484848", "-selectforeground", light,
                         "-highlightbackground", dark, "-highlightcolor", dark)
            box.current(selected)
            box.pack(side="right", padx=(4, 9), pady=3)
            box.bind("<<ComboboxSelected>>", self._choose_options)
            box.bind("<MouseWheel>", lambda _: "break")
            tk.Label(self.options, text=label, fg=theme.CAPTION_SECONDARY, bg=dark,
                     font=("맑은 고딕", 9)).pack(side="right")
            return box

        self.opacity_box = option("불투명도", [f"{n}%" for n in range(10,101,10)], round(self.opacity*10)-1)
        self.font_box = option("글자 크기", [f"{n} pt" for n in range(self.MIN_FONT, self.MAX_FONT+1)],
                               self.size-self.MIN_FONT)
        self.source_var = tk.BooleanVar(self, value=self.show_source)
        self.source_check = tk.Checkbutton(self.options, text="일본어 원문", variable=self.source_var,
                                           command=self._choose_options, font=("맑은 고딕", 9),
                                           bg=dark, fg=light, activebackground=dark, activeforeground=light,
                                           selectcolor=theme.CAPTION_BG, highlightthickness=0, bd=0)
        self.source_check.pack(side="right", padx=6)
        self.tag.grid(row=0, column=0, sticky="ew")
        bar.bind("<Configure>", self._arrange_controls)
        self.viewport = tk.Canvas(self, bg=theme.CAPTION_BG, highlightthickness=0, bd=0,
                                  width=1, height=1)
        self.viewport.pack(fill="both", expand=True, pady=(0, 5))
        self._add_text_layer()
        self._set_fonts(font_size, width-28)
        for widget in (bar, self.tag, self.viewport, self.text):
            widget.bind("<ButtonPress-1>", self._press)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<MouseWheel>", self._wheel)
        self._add_handles()
        self.bind("<Escape>", lambda _: self.withdraw())
        self.bind("<Configure>", self._geometry_changed)
        self.viewport.bind("<Configure>", self._resize)

    def _add_text_layer(self):
        """Draw captions in their own window, so opacity fades only the background.

        Everything but the glyphs is transparent there, including to the mouse.
        """
        self.text_layer = tk.Toplevel(self, bg=theme.CAPTION_BG)
        self.text_layer.withdraw()
        self.text_layer.overrideredirect(True)
        self.text_layer.attributes("-topmost", True, "-transparentcolor", theme.CAPTION_BG)
        self.text = tk.Canvas(self.text_layer, bg=theme.CAPTION_BG, highlightthickness=0, bd=0)
        self.text.pack(fill="both", expand=True)

    def _place_text(self, x=None, y=None):
        """Keep the text exactly over the viewport of the popup at (x, y)."""
        view = self.viewport
        x = view.winfo_rootx() if x is None else x + view.winfo_rootx() - self.winfo_rootx()
        y = view.winfo_rooty() if y is None else y + view.winfo_rooty() - self.winfo_rooty()
        self.text_layer.geometry(f"{view.winfo_width()}x{view.winfo_height()}+{x}+{y}")

    def deiconify(self):
        super().deiconify()
        self.update_idletasks()
        self._place_text()
        self.text_layer.deiconify()
        self._own_text()
        self.text_layer.lift()

    def _own_text(self):
        # An owned window stays above its owner, even after the popup is clicked.
        if os.name == "nt":
            from ctypes import wintypes as wt
            api = ctypes.windll.user32
            api.GetAncestor.restype = wt.HWND
            api.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
            api.SetWindowLongPtrW.restype = ctypes.c_void_p
            text, popup = (api.GetAncestor(wt.HWND(w.winfo_id()), 2) for w in (self.text_layer, self))
            api.SetWindowLongPtrW(text, -8, popup)

    def lift(self, *args):
        super().lift(*args)
        self.text_layer.lift()

    def _arrange_controls(self, event):
        needed = self.options.winfo_reqwidth() + self.close_button.winfo_reqwidth() + 6
        stacked = event.width < needed + round(self.winfo_fpixels("1i") * 1.7)
        if stacked != self._stacked:
            self._stacked = stacked
            if stacked:
                self.tag.grid_configure(columnspan=2)
                self.options.grid_configure(row=1, column=0, columnspan=3)
            else:
                self.options.grid_configure(row=0, column=1, columnspan=1)
                self.tag.grid_configure(columnspan=1)

    def _restore_bounds(self, default):
        if not self.bounds_path:
            return default
        try:
            saved = read_json(self.bounds_path, {})
            x, y, w, h = (int(saved[k]) for k in ("x", "y", "width", "height"))
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return default
        # Keep negative coordinates on secondary monitors. If a monitor was
        # removed, recover the whole popup on the nearest available work area.
        left, top, right, bottom = 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()
        if os.name == "nt":
            from ctypes import wintypes as wt
            class MonitorInfo(ctypes.Structure):
                _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]
            info = MonitorInfo()
            info.size = ctypes.sizeof(info)
            api = ctypes.windll.user32
            api.MonitorFromRect.restype = wt.HANDLE
            rect = wt.RECT(x, y, x+w, y+h)
            monitor = api.MonitorFromRect(ctypes.byref(rect), 2)
            if api.GetMonitorInfoW(wt.HANDLE(monitor), ctypes.byref(info)):
                area = info.work
                left, top, right, bottom = area.left, area.top, area.right, area.bottom
        w = max(self.MIN_WIDTH, min(w, right-left))
        h = max(self.MIN_HEIGHT, min(h, bottom-top))
        return max(left, min(x, right-w)), max(top, min(y, bottom-h)), w, h

    def _geometry_changed(self, event):
        if event.widget is self:
            self._place_text()
        if event.widget is self and self.bounds_path and self.winfo_ismapped():
            if self._save_job is not None:
                self.after_cancel(self._save_job)
            self._save_job = self.after(250, self.save_bounds)

    def save_bounds(self):
        if self._save_job is not None:
            self.after_cancel(self._save_job)
            self._save_job = None
        if not self.bounds_path or not self.winfo_ismapped():
            return
        bounds = dict(x=self.winfo_x(), y=self.winfo_y(), width=self.winfo_width(), height=self.winfo_height())
        if bounds != self._saved_bounds and bounds["width"] >= self.MIN_WIDTH and bounds["height"] >= self.MIN_HEIGHT:
            try:
                atomic_json(self.bounds_path, bounds)
                self._saved_bounds = bounds
            except OSError:
                self.master.status_var.set("팝업 위치와 크기를 저장하지 못했습니다.")

    def withdraw(self):
        if getattr(self, "bounds_path", None):
            self.save_bounds()
        if hasattr(self, "text_layer"):
            self.text_layer.withdraw()
        return super().withdraw()

    def preferences(self):
        return dict(font=self.size, opacity=self.opacity, source=self.show_source)

    def _choose_options(self, _=None):
        size = self.font_box.current() + self.MIN_FONT
        self.opacity = (self.opacity_box.current()+1)/10
        self.appearance(size, self.source_var.get(), self.opacity)
        if self.on_change:
            self.on_change()

    def _add_handles(self):
        self.handles = {}
        for edge in ("n", "s", "w", "e", "nw", "ne", "sw", "se"):
            if len(edge) == 2:
                cursor = "size_nw_se" if edge in ("nw", "se") else "size_ne_sw"
                dims = dict(width=10, height=10)
            elif edge in ("n", "s"):
                cursor, dims = "sb_v_double_arrow", dict(relwidth=1, height=5)
            else:
                cursor, dims = "sb_h_double_arrow", dict(width=5, relheight=1)
            handle = tk.Frame(self, bg=theme.CAPTION_BG, cursor=cursor)
            handle.place(relx=1 if "e" in edge else 0, rely=1 if "s" in edge else 0,
                         anchor=("s" if "s" in edge else "n")+("e" if "e" in edge else "w"), **dims)
            handle.bind("<ButtonPress-1>", self._press)
            handle.bind("<B1-Motion>", self._drag)
            self.handles[edge] = handle

    def _set_fonts(self, size, width):
        self._ko_font = Font(font=("맑은 고딕", size, "bold"))
        self._ja_font = Font(font=("Yu Gothic", size))
        self.layout = CaptionLayout(self._ko_font, width)
        self._korean = ReadingLines(self._ko_font.measure)
        self._japanese = ReadingLines(self._ja_font.measure)
        self._wrapped = {}
        self._pitch = max(f.metrics("linespace") for f in (self._ko_font, self._ja_font)) + 4
        self._gap = round(self._pitch*.4)  # between captions

    def _wheel(self, event):
        steps = (1 if event.delta > 0 else -1) * max(1, abs(event.delta)//120)
        self._offset = min(self._overflow, max(0, self._offset + steps))
        self._schedule_layout()
        return "break"

    def _resize(self, event):
        self.layout.width = max(1, event.width-28)
        self._place_text()
        self._schedule_layout()

    def _schedule_layout(self):
        if self._layout_job is None:
            self._layout_job = self.after_idle(self._fit_content)

    def _lines(self):
        """Every line to show as (text, font, color, starts a caption)."""
        rows, source = self._snapshot
        width, wrapped, lines = self.layout.width, {}, []
        for uid, korean in rows:
            cached = self._wrapped.get(uid)
            if not cached or cached[:2] != (korean, width):
                cached = korean, width, tuple(self._korean.wrap(korean, width))
            wrapped[uid] = cached
            color = theme.CAPTION_TEXT if uid == rows[-1][0] else theme.CAPTION_PREVIOUS
            lines.extend((text, self._ko_font, color, i == 0) for i, text in enumerate(cached[2]))
        self._wrapped = wrapped
        lines.extend((text, self._ja_font, theme.CAPTION_TEXT, False)
                     for text in self._japanese.wrap(source, width))
        return lines

    def _fit_content(self):
        self._layout_job = None
        canvas = self.text
        height = self.viewport.winfo_height()
        if height < 2:
            return
        lines = self._lines()
        total, room = len(lines), height-12

        def step(i):
            """Distance from line i up to the line above it."""
            return self._pitch + (self._gap if lines[i][3] else 0)

        # Lines that fit when scrolled to the very top bound the scrolling.
        fit, used = min(1, total), self._pitch
        while fit < total and used + step(fit) <= room:
            used += step(fit)
            fit += 1
        overflow = total-fit
        if self._offset:
            # Keep the reader's distance from the top while inspecting older lines.
            self._offset = min(overflow, max(0, self._offset + total - self._total))
        self._overflow, self._total = overflow, total
        # Whole lines only, upward from the newest (or scrolled-to) one. Keep
        # canvas objects for unchanged lines.
        placed, y, i = {}, height-8, total-self._offset-1
        while i >= 0:
            placed[i] = y
            y -= step(i)
            i -= 1
            if y - self._pitch < height-8-room:
                break
        for i in self._items.keys() - placed.keys():
            canvas.delete(self._items.pop(i)[0])
        for i, y in placed.items():
            text, font, color, _ = lines[i]
            item, previous = self._items.get(i, (None, None))
            spec = (text, str(font), color, y)
            if item is None:
                item = canvas.create_text(14, y, anchor="sw")
            if previous != spec:
                canvas.itemconfigure(item, text=text, font=font, fill=color)
                canvas.coords(item, 14, y)
                self._items[i] = (item, spec)

    def _press(self, event):
        edge = next((key for key, widget in self.handles.items() if event.widget is widget), "")
        self.drag_origin = (edge, event.x_root, event.y_root, self.winfo_x(), self.winfo_y(),
                            self.winfo_width(), self.winfo_height())

    def _drag(self, event):
        edge, mx, my, x, y, width, height = self.drag_origin
        dx, dy = event.x_root-mx, event.y_root-my
        if not edge:
            self.geometry(f"+{x+dx}+{y+dy}")
            self._place_text(x+dx, y+dy)
            return
        w = max(self.MIN_WIDTH, width + (dx if "e" in edge else -dx if "w" in edge else 0))
        h = max(self.MIN_HEIGHT, height + (dy if "s" in edge else -dy if "n" in edge else 0))
        if "w" in edge:
            x += width-w
        if "n" in edge:
            y += height-h
        self.geometry(f"{w}x{h}+{x}+{y}")

    def render(self, captions):
        if self._pace_job is not None:
            self.after_cancel(self._pace_job)
            self._pace_job = None
        if captions is not self._captions:
            self._offset = 0
            self._pacer = DisplayPacer()
        self._captions = captions
        current, newest = captions.display_current(), captions.current()
        waiting = newest is not None and (not current or newest.utterance > current.utterance)
        status = self.inactive_status or ("번역 중입니다." if waiting else "일본어 → 한국어")
        if self.tag.cget("text") != status:
            self.tag.configure(text=status)
        rows, wait = self._pacer.rows(captions, time.monotonic())
        if wait is not None:
            # Speech may stop before the held wording is due. Show it regardless.
            self._pace_job = self.after(max(1, round(wait*1000)), self._show_held)
        snapshot = (tuple(row[:2] for row in rows), rows[-1][2] if rows and self.show_source else "")
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            self._schedule_layout()

    def _show_held(self):
        self._pace_job = None
        self.render(self._captions)

    def appearance(self, size, show_source, opacity):
        self.show_source = show_source
        if size != self.size:
            self.size = size
            self.font_box.set(f"{size} pt")
            self._set_fonts(size, self.layout.width)
        self.attributes("-alpha", opacity)
        if self._captions is not None:
            self.render(self._captions)
        self._schedule_layout()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("일본어 실시간 자막")
        self.ui_scale = self.winfo_fpixels("1i") / 96
        width = min(round(480 * self.ui_scale), self.winfo_screenwidth()-round(40*self.ui_scale))
        height = min(round(480 * self.ui_scale), self.winfo_screenheight()-round(90*self.ui_scale))
        self.geometry(f"{width}x{height}+{(self.winfo_screenwidth()-width)//2}+{round(25*self.ui_scale)}")
        self.minsize(round(460*self.ui_scale), round(440*self.ui_scale))
        self.configure(bg=BG)
        self.option_add("*Font", ("맑은 고딕", 10))
        self.settings = read_json(RUNTIME / "settings.json", {})
        self.settings.pop("interval", None)
        self.settings["model"] = preferred_model(self.settings.get("model"))
        self.start_dialog = None
        self.key_dialog = None
        self.work_generation = 0
        self.work_local = threading.local()
        self.events = queue.Queue()
        self.account = ChatGPTAccount()
        self.translator = Translator(self.account)
        self.translation_session = None
        self.captions = Captions()
        self.pipeline = None
        self.recognizer = None
        self.recognizer_key = None
        self.busy = False
        self.closed = False
        self.cancel_login = threading.Event()
        self.models = [*claude.CHOICES, *gemini.CHOICES]
        self.devices = []
        self.session = 0
        self.style_setup()
        self.create_widgets()
        self.overlay = Overlay(self, int(self.settings.get("font", 16)), self.settings.get("source", True),
                               self.settings.get("opacity", .9), on_change=self._popup_change,
                               bounds_path=RUNTIME / "overlay.json")
        self.refresh_accounts()
        self.refresh_devices()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.pump_timer = self.after(40, self.pump)
        profile = self.account.active()
        self.show_models([])
        if profile and profile.get("access_token"):
            self.after(200, self.refresh_models)
        threading.Thread(target=self.check_update, daemon=True).start()

    def check_update(self):
        found = update.check()
        if found:
            self.emit("update", found)

    def offer_update(self, found):
        if self.closed:
            return
        if self.translation_session or (self.start_dialog and self.start_dialog.winfo_exists()):
            return  # Translation comes first; the next launch asks again.
        if self.busy:
            self.after(500, self.offer_update, found)
            return
        update.UpdateDialog(self, found, self.install_update, self.ui_scale)

    def install_update(self):
        try:
            update.launch_installer()
        except OSError:
            self.status_var.set("업데이트를 시작하지 못했습니다.")
            self.status_label.configure(foreground=theme.ERROR)
            return
        self.close()

    def style_setup(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=INK)
        style.configure("Card.TLabel", background=CARD, foreground=INK)
        style.configure("Muted.TLabel", background=CARD, foreground=MUTED)
        style.configure("TButton", background=FIELD, foreground=INK, borderwidth=0, padding=(7, 4))
        style.configure("TButton", borderwidth=1, bordercolor=theme.BORDER, lightcolor=theme.BORDER,
                        darkcolor=theme.BORDER, focuscolor=theme.FOCUS)
        style.map("TButton", background=[("disabled", theme.DISABLED_BG), ("pressed", theme.PRESSED), ("active", theme.HOVER)],
                  foreground=[("disabled", theme.DISABLED_TEXT)],
                  bordercolor=[("focus", theme.FOCUS), ("active", theme.BORDER)])
        style.configure("Accent.TButton", background=ACCENT, foreground=theme.ON_BRAND, borderwidth=1,
                        bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT, padding=(12, 5))
        style.map("Accent.TButton", background=[("disabled", theme.DISABLED_BG), ("pressed", theme.BRAND_PRESSED), ("active", theme.BRAND_HOVER)],
                  foreground=[("disabled", theme.DISABLED_TEXT), ("!disabled", theme.ON_BRAND)],
                  bordercolor=[("disabled", theme.DISABLED_BG), ("pressed", theme.BRAND_PRESSED), ("active", theme.BRAND_HOVER)])
        style.configure("Link.TButton", background=CARD, foreground=ACCENT, borderwidth=0, padding=(2, 4))
        style.map("Link.TButton", background=[("active", theme.HOVER)], foreground=[("active", theme.BRAND_HOVER)])
        style.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=INK, arrowcolor=MUTED,
                        bordercolor=theme.BORDER, lightcolor=theme.BORDER, darkcolor=theme.BORDER, padding=4)
        style.map("TCombobox", fieldbackground=[("disabled", theme.DISABLED_BG), ("readonly", FIELD)],
                  foreground=[("disabled", theme.DISABLED_TEXT), ("readonly", INK)],
                  selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", INK)],
                  bordercolor=[("focus", theme.FOCUS), ("!focus", theme.BORDER)])
        style.configure("TCheckbutton", background=CARD, foreground=INK, indicatorbackground=FIELD,
                        indicatorforeground=theme.ON_BRAND)
        style.map("TCheckbutton", background=[("active", CARD)],
                  indicatorbackground=[("selected", ACCENT), ("!selected", FIELD)])
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=theme.PRESSED, borderwidth=0)
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", INK)
        self.option_add("*TCombobox*Listbox.selectBackground", theme.SELECTION)
        self.option_add("*TCombobox*Listbox.selectForeground", INK)

    def create_widgets(self):
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        row = ttk.Frame(outer)
        row.pack(fill="x", pady=(0, 8))
        self.account_box = ttk.Combobox(row, state="readonly", width=12)
        self.account_box.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.account_box.bind("<<ComboboxSelected>>", self.select_account)
        self.login_btn = ttk.Button(row, text="로그인", width=6, command=self.login)
        self.login_btn.pack(side="left", padx=(0, 4))
        self.add_btn = ttk.Button(row, text="계정 추가", width=8, command=lambda: self.login(new=True))
        self.add_btn.pack(side="left", padx=(0, 4))
        self.logout_btn = ttk.Button(row, text="로그아웃", width=8, command=self.logout)
        self.logout_btn.pack(side="left", padx=(0, 4))
        self.key_btn = ttk.Button(row, text="Gemini 키", width=9, command=self.edit_gemini_key)
        self.key_btn.pack(side="left")
        controls = ttk.Frame(outer, style="Card.TFrame", padding=(8, 5))
        controls.pack(fill="x", pady=(0, 6))
        controls.columnconfigure(1, weight=1)
        ttk.Label(controls, text="소리 입력", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 15))
        self.device_box = ttk.Combobox(controls, state="readonly", width=12)
        self.device_box.grid(row=0, column=1, sticky="ew", pady=4)
        self.devices_btn = ttk.Button(controls, text="장치 새로고침", command=self.refresh_devices)
        self.devices_btn.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(controls, text="실시간 번역", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        model_row = ttk.Frame(controls, style="Card.TFrame")
        model_row.grid(row=1, column=1, sticky="ew", pady=4)
        self.model_box = ttk.Combobox(model_row, state="readonly", width=16)
        self.model_box.pack(side="left", fill="x", expand=True)
        self.model_box.bind("<<ComboboxSelected>>", self.select_model)
        self.models_btn = ttk.Button(controls, text="모델 새로고침", command=self.refresh_models)
        self.models_btn.grid(row=1, column=2, padx=(8, 0))
        ttk.Label(controls, text="음성 인식", style="Card.TLabel").grid(row=2, column=0, sticky="w")
        options = ttk.Frame(controls, style="Card.TFrame")
        options.grid(row=2, column=1, columnspan=2, sticky="ew", pady=4)
        self.whisper_box = ttk.Combobox(options, state="readonly", width=14,
                                        values=["large-v3-turbo", "small", "base", "large-v2"])
        self.whisper_box.set(self.settings.get("whisper", "large-v3-turbo"))
        self.whisper_box.pack(side="left", padx=(0, 5), expand=True, fill="x")
        self.compute_box = ttk.Combobox(options, state="readonly", width=11, values=["GPU (CUDA)", "CPU"])
        self.compute_box.set(self.settings.get("compute", "GPU (CUDA)"))
        self.compute_box.pack(side="left", padx=(0, 8))
        self.prepare_btn = ttk.Button(options, text="모델 준비", width=8, command=self.prepare)
        self.prepare_btn.pack(side="left")
        context_card = ttk.Frame(outer, style="Card.TFrame", padding=(8, 4))
        context_card.pack(fill="x", pady=(0, 8))
        self.context_var = tk.StringVar(value="대화 문맥을 유지합니다.")
        ttk.Label(context_card, textvariable=self.context_var, style="Card.TLabel", width=1, wraplength=round(430*self.ui_scale)).pack(side="left", fill="x", expand=True)
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(0, 6))
        self.start_btn = ttk.Button(actions, text="번역 시작", width=9, style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = ttk.Button(actions, text="중지", width=5, command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="자막 창 표시", width=10, command=self.show_overlay).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="자막 저장", width=8, command=self.export).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="진단", width=5, command=self.diagnose).pack(side="right")
        self.status_var = tk.StringVar(value="ChatGPT로 로그인해 주세요.")
        self.status_label = ttk.Label(outer, textvariable=self.status_var, wraplength=round(430*self.ui_scale), foreground=MUTED)
        self.status_label.pack(fill="x", anchor="w")
        self.level = ttk.Progressbar(outer, maximum=1, style="Horizontal.TProgressbar")
        self.level.pack(fill="x", pady=4)
        self.metrics = tk.StringVar(value="")
        ttk.Label(outer, textvariable=self.metrics, foreground=MUTED).pack(anchor="w", pady=(0, 8))
        self.history = tk.Text(outer, width=1, height=7, bg=CARD, fg=INK, selectbackground=theme.SELECTION,
                               selectforeground=INK, borderwidth=0, padx=14, pady=12,
                               relief="flat", wrap="word", state="disabled", font=("맑은 고딕", 11))
        self.history.pack(fill="both", expand=True)
        gutter = Font(font=self.history.cget("font")).measure("✓  ")
        self.history.configure(tabs=(gutter,))
        self.history.tag_configure("ko", lmargin2=gutter)
        self.history.tag_configure("ja", foreground=MUTED, font=("Yu Gothic", 10))
        self.history.tag_configure("pending", foreground=ACCENT)
        self.asr_time = self.translation_time = 0.

    def emit(self, kind, payload):
        generation = getattr(self.work_local, "generation", None)
        if generation is not None:
            self.events.put(("work_event", (generation, kind, payload)))
        else:
            self.events.put((kind, payload))

    def set_busy(self, value):
        self.busy = value
        if value:
            self.status_label.configure(foreground=MUTED)
        running = bool(self.pipeline and self.pipeline.alive())
        for widget in (self.login_btn, self.add_btn, self.logout_btn, self.key_btn, self.devices_btn,
                       self.models_btn, self.prepare_btn, self.start_btn):
            widget.configure(state="disabled" if value or running else "normal")
        for widget in (self.account_box, self.device_box, self.model_box, self.whisper_box,
                       self.compute_box):
            widget.configure(state="disabled" if value or running else "readonly")
        self.stop_btn.configure(state="normal" if running or value else "disabled")

    def work(self, function, done):
        if self.busy:
            return
        self.work_generation += 1
        generation = self.work_generation
        self.set_busy(True)
        def run():
            self.work_local.generation = generation
            try:
                result = function()
                self.emit("done", (done, result))
            except Exception as exc:
                message = str(exc) if isinstance(exc, (AuthError, TranslationError)) else (
                    f"{type(exc).__name__}: 준비 작업에 실패했습니다. 인터넷 연결과 진단 결과를 확인해 주세요.")
                self.emit("work_error", message)
        threading.Thread(target=run, daemon=True).start()

    def refresh_devices(self):
        try:
            self.devices, default = list_devices()
            self.device_box.configure(values=[device["name"].replace(" [Loopback]", "") for device in self.devices])
            selected = next((i for i, d in enumerate(self.devices) if d["name"] == self.settings.get("device")),
                            next((i for i, d in enumerate(self.devices) if d["index"] == default), 0))
            if self.devices:
                self.device_box.current(selected)
            else:
                self.status_var.set("PC 재생음 입력 장치를 찾지 못했습니다.")
        except Exception:
            self.status_var.set("재생음 입력 장치를 열 수 없습니다. 진단 버튼으로 환경을 확인해 주세요.")

    def refresh_accounts(self):
        profiles = self.account.profiles
        active = self.account.active()
        self.account_box.configure(values=[p["email"] + (" · 구독 연결" if p["connected"] and p["sharing"] else " · 로그인 필요")
                                          + f"  [{i+1}]" for i, p in enumerate(profiles)])
        if profiles:
            self.account_box.current(next((i for i, p in enumerate(profiles) if p["id"] == (active or {}).get("client_id")), 0))
        else:
            self.account_box.set("로그인 필요")

    def select_account(self, _=None):
        index = self.account_box.current()
        if index >= 0:
            self.account.select(self.account.profiles[index]["id"])
            self.show_models([])
            self.refresh_models()

    def login(self, new=False):
        self.cancel_login = threading.Event()
        stop = self.cancel_login
        self.work(lambda: self.account.sign_in(stop, lambda msg: self.emit("status", msg), new=new),
                  lambda _: self.logged_in())

    def logged_in(self):
        self.refresh_accounts()
        self.status_var.set("모델을 확인하고 있습니다.")
        self.refresh_models()

    def logout(self):
        def done(confirmed):
            self.refresh_accounts()
            self.show_models([])
            self.status_var.set("로그아웃되었습니다." if confirmed else
                                "로컬에서 로그아웃했습니다. 원격 연결 해제는 확인되지 않았습니다. ChatGPT 설정에서 앱 연결을 해제해 주세요.")
        self.work(self.account.sign_out, done)

    def show_models(self, chatgpt):
        # Claude uses the Claude Code login and Gemini an API key, so both stay available
        # without a ChatGPT login.
        self.models = [*chatgpt, *claude.CHOICES, *gemini.CHOICES]
        self.model_box.configure(values=["자동 · Terra 우선"] + [m.get("display_name", m["slug"]) for m in self.models])
        selected = next((i+1 for i, m in enumerate(self.models) if m["slug"] == self.settings.get("model")), 0)
        self.model_box.current(selected)
        return selected

    def select_model(self, _=None):
        index = self.model_box.current()
        self.settings["model"] = self.models[index-1]["slug"] if index > 0 else DEFAULT_MODEL
        if claude.is_claude(self.settings["model"]):
            self.status_var.set("이 PC의 Claude Code 구독 로그인을 사용합니다. 사용 한도는 Claude Code와 공유합니다.")
        elif gemini.is_gemini(self.settings["model"]):
            if gemini.load_key():
                self.status_var.set("등록한 Gemini API 키를 사용합니다. 무료 한도를 아끼려고 자막을 덜 자주 고칩니다.")
            else:
                self.status_var.set(gemini.NO_KEY)
                self.edit_gemini_key()

    def edit_gemini_key(self):
        if self.key_dialog and self.key_dialog.winfo_exists():
            self.key_dialog.lift()
            return
        chosen = self.settings["model"]
        model = chosen if gemini.is_gemini(chosen) else gemini.MODEL
        self.key_dialog = KeyDialog(self, lambda key: gemini.Service(key).check(model),
                                    lambda: self.gemini_key_saved(model),
                                    lambda: self.status_var.set("Gemini API 키를 삭제했습니다."), self.ui_scale)

    def gemini_key_saved(self, model):
        # Someone who has just registered a key wants to use it.
        self.settings["model"] = model
        name = self.models[self.show_models([m for m in self.models if not (
            claude.is_claude(m["slug"]) or gemini.is_gemini(m["slug"]))])-1]["display_name"]
        self.status_label.configure(foreground=MUTED)
        self.status_var.set(f"키를 등록하고 {name} 모델을 선택했습니다. '번역 시작'을 누르세요.")

    def refresh_models(self):
        def done(models):
            selected = self.show_models(models)
            try:
                chosen = self.chosen_model()
                self.status_var.set("모델을 불러왔습니다." if selected else f"자동 선택: {chosen.get('display_name', chosen['slug'])}")
            except TranslationError as exc:
                self.status_var.set(str(exc))
        self.work(self.translator.models, done)

    def chosen_model(self):
        index = self.model_box.current()
        if index > 0:
            return self.models[index-1]
        chatgpt = [m for m in self.models if not (claude.is_claude(m["slug"]) or gemini.is_gemini(m["slug"]))]
        if not chatgpt:
            raise TranslationError("ChatGPT로 로그인한 뒤 모델 목록을 새로고침하거나, Claude 또는 Gemini 모델을 선택해 주세요.")
        terra = next((m for m in chatgpt if m["slug"] == DEFAULT_MODEL), None)
        return terra or choose_lightweight(chatgpt)

    def recognition_key(self):
        return self.whisper_box.get(), "cuda" if self.compute_box.get().startswith("GPU") else "cpu"

    def get_recognizer(self, key, stop=None, status=None):
        existing = self.recognizer
        if self.recognizer_key == key and existing and existing.alive():
            return existing
        if existing:
            existing.cancel()
        recognizer = Recognizer(key[0], key[1], status=status or (lambda msg: self.emit("status", msg)), cancel=stop)
        if stop and stop.is_set():
            recognizer.cancel()
            return None
        self.recognizer, self.recognizer_key = recognizer, key
        return recognizer

    def prepare(self):
        key = self.recognition_key()
        self.cancel_login = threading.Event()
        stop = self.cancel_login
        self.work(lambda: self.get_recognizer(key, stop), lambda _: self.status_var.set("음성 인식 모델이 준비되었습니다."))

    def start(self):
        if self.pipeline and self.pipeline.alive():
            return
        try:
            model = self.chosen_model()
            index = self.device_box.current()
            if index < 0 or not self.devices:
                raise TranslationError("소리 입력 장치를 선택해 주세요.")
            settings = dict(device=int(self.devices[index]["index"]), model=model["slug"],
                            interval=.5, threshold=.004, silence=.65)
            if gemini.is_gemini(model["slug"]):
                settings["turn_gap"] = gemini.TURN_GAP
                if not gemini.load_key():
                    self.status_var.set(gemini.NO_KEY)
                    self.edit_gemini_key()
                    return
            key = self.recognition_key()
            self.save_settings()
        except (AuthError, TranslationError) as exc:
            self.status_var.set(str(exc))
            return
        if self.start_dialog and self.start_dialog.winfo_exists():
            self.start_dialog.lift()
            return
        self.start_dialog = StartDialog(self, lambda prompt: self.begin(model, settings, key, prompt),
                                        self.settings.get("research_prompt", ""), self.ui_scale,
                                        search=not gemini.is_gemini(model["slug"]))

    def begin(self, model, settings, key, prompt):
        """Prepare the conversation, researching the topic first if there is one, and Whisper together."""
        settings["preferences"] = prompt
        if prompt:
            # Offered again next time. Answering no keeps the earlier topic.
            self.settings["research_prompt"] = prompt
            self.save_settings()
        self.cancel_login = threading.Event()
        stop = self.cancel_login
        def notify(message):
            self.emit("status", message)
        check = lambda: None
        if claude.is_claude(model["slug"]):
            conversation = ParallelConversation(None, model["slug"], notify, claude.Process,
                                                session=claude.ClaudeSession)
            check = claude.check_login
        elif gemini.is_gemini(model["slug"]):
            service = gemini.Service(gemini.load_key())
            conversation = ParallelConversation(None, model["slug"], notify, service, session=gemini.GeminiSession)
            check = lambda: service.check(model["slug"])
        else:
            conversation = ParallelConversation(self.account, model["slug"], notify)
        self.translation_session = conversation
        def ready(prepared):
            if stop.is_set() or prepared is None or not conversation.ready:
                conversation.cancel()
                self.status_var.set("시작 준비를 취소했습니다.")
                return
            note, recognizer = prepared
            settings["reference"] = note or {}
            self.captions = Captions()
            self.overlay.inactive_status = None
            self.session += 1
            session = self.session
            settings["layout"] = self.overlay.layout
            self.pipeline = LivePipeline(conversation, recognizer, settings,
                                         lambda kind, payload: self.emit("pipeline", (session, kind, payload)))
            self.pipeline.start()
            self.set_busy(False)
            self.show_overlay()
            effort = conversation.sessions[0].translation_effort
            effort = f" · {effort.title()}" if effort else ""
            self.context_var.set(f"{model['slug']}{effort} · 병렬 2세션" + (" · 사전 조사 적용" if note else ""))
            self.status_var.set("준비되었습니다.")
        def setup():
            generation = self.work_local.generation
            def load():
                # Status and errors of this thread belong to the same start attempt.
                self.work_local.generation = generation
                return self.get_recognizer(key, stop, status=lambda _: None)
            loading = f"Whisper {key[0]} 모델을 준비하고 있습니다."
            notify(loading)
            return prepare_together(conversation, load, prompt, stop,
                                    check=check,
                                    waiting=lambda: notify(loading))
        self.work(setup, ready)

    def stop(self):
        self.cancel_login.set()
        session, self.translation_session = self.translation_session, None
        if self.pipeline:
            self.pipeline.stop()
        elif session:
            threading.Thread(target=session.cancel, daemon=True).start()
        previous_translator = self.translator
        self.translator = Translator(self.account)
        threading.Thread(target=previous_translator.cancel, daemon=True).start()
        if self.recognizer:
            if not self.pipeline:
                threading.Thread(target=self.recognizer.cancel, daemon=True).start()
            self.recognizer = None
            self.recognizer_key = None
        self.session += 1
        self.work_generation += 1
        self.level["value"] = 0
        self.set_busy(False)
        self.stop_btn.configure(state="disabled")
        self.metrics.set("")
        self.asr_time = self.translation_time = 0.
        self.context_var.set("대화 문맥을 유지합니다.")
        self.status_var.set("중지하고 있습니다." if self.pipeline else "중지되었습니다.")
        self.overlay.inactive_status = self.status_var.get()
        self.overlay.tag.configure(text=self.overlay.inactive_status)
        self.status_label.configure(foreground=MUTED)

    def show_overlay(self):
        self.overlay.render(self.captions)
        self.overlay.deiconify()
        self.overlay.lift()

    def _popup_change(self):
        if self.pipeline:
            self.pipeline.settings["layout"] = self.overlay.layout
        self.settings.update(self.overlay.preferences())
        try:
            atomic_json(RUNTIME / "settings.json", self.settings)
        except OSError:
            self.status_var.set("팝업 설정을 저장하지 못했습니다.")

    def render_history(self):
        rows = []
        spans = []
        position = 0
        for item in self.captions.visible()[-30:]:
            korean = ("✓\t" if item.final else "\t") + (item.korean or "번역하고 있습니다.") + "\n"
            source = (item.translated_source or item.source) + "\n\n"
            spans.append(("ko", position, position+len(korean)))
            if not item.final:
                spans.append(("pending", position, position+len(korean)))
            spans.append(("ja", position+len(korean), position+len(korean)+len(source)))
            rows.extend((korean, source))
            position += len(korean)+len(source)
        current = "".join(rows)
        previous = getattr(self, "_history_snapshot", "")
        if current == previous:
            return
        at_bottom = self.history.yview()[1] >= .995 or not previous
        self.history.configure(state="normal")
        start, end, replacement = changed_span(previous, current)
        self.history.replace(f"1.0+{start}c", f"1.0+{end}c", replacement)
        self._history_snapshot = current
        for tag in ("ko", "ja", "pending"):
            self.history.tag_remove(tag, "1.0", "end")
        for tag, start, end in spans:
            self.history.tag_add(tag, f"1.0+{start}c", f"1.0+{end}c")
        if at_bottom:
            self.history.see("end")
        self.history.configure(state="disabled")

    def pump(self):
        if self.closed:
            return
        changed = False
        for _ in range(500):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "work_event":
                generation, kind, payload = payload
                if generation != self.work_generation:
                    continue
            if kind == "pipeline":
                session, kind, payload = payload
                if session != self.session:
                    continue
            if kind == "done":
                callback, result = payload
                self.set_busy(False)
                callback(result)
            elif kind in ("error", "work_error"):
                self.status_var.set(payload)
                self.status_label.configure(foreground=theme.ERROR)
                if kind == "work_error":
                    self.set_busy(False)
                    self.refresh_accounts()
            elif kind == "status":
                self.status_var.set(payload)
                self.status_label.configure(foreground=MUTED)
            elif kind == "context_status":
                self.context_var.set(payload)
            elif kind == "update":
                # Not from inside this loop: accepting closes the window.
                self.after_idle(self.offer_update, payload)
            elif kind == "level":
                self.level["value"] = payload
            elif kind == "source":
                self.captions.source(payload)
                changed = True
            elif kind == "translation":
                self.captions.translation(*payload)
                changed = True
            elif kind in ("asr_time", "translation_time"):
                if kind == "asr_time":
                    self.asr_time = payload
                else:
                    self.translation_time = payload
                self.metrics.set(f"인식 {self.asr_time:.2f}초 · 번역 {self.translation_time:.2f}초")
        if changed:
            self.overlay.render(self.captions)
            self.render_history()
        if self.pipeline and not self.pipeline.alive() and not self.busy:
            failed = self.pipeline.failed
            record("stopped", failed=failed)
            self.pipeline = None
            self.set_busy(False)
            self.level["value"] = 0
            if not failed:
                self.status_var.set("중지되었습니다.")
            self.overlay.inactive_status = self.status_var.get()
            self.overlay.tag.configure(text=self.overlay.inactive_status)
        self.pump_timer = self.after(40, self.pump)

    def export(self):
        finalized = self.captions.finalized()
        if not finalized:
            self.status_var.set("아직 확정된 자막이 없습니다.")
            return
        path = filedialog.asksaveasfilename(parent=self, title="확정된 자막을 저장합니다.", defaultextension=".srt",
                                          initialfile="일본어_번역_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".srt",
                                          filetypes=[("자막 파일", "*.srt")])
        if path:
            from pathlib import Path
            Path(path).write_text(to_srt(finalized, self.overlay.show_source), encoding="utf-8-sig")
            self.status_var.set("자막을 저장했습니다.")

    def diagnose(self):
        from .diagnostics import recent
        import json
        dialog = tk.Toplevel(self)
        dialog.title("진단 · 최근 150개 이벤트")
        view = tk.Text(dialog, wrap="word", width=95, height=28, bg=CARD, fg=INK)
        view.pack(fill="both", expand=True)
        def refresh():
            view.configure(state="normal")
            view.delete("1.0", "end")
            for event in recent():
                view.insert("end", json.dumps(event, ensure_ascii=False) + "\n\n")
            view.configure(state="disabled")
            view.see("end")
        ttk.Button(dialog, text="새로고침", command=refresh).pack(side="left")
        ttk.Button(dialog, text="환경 진단", command=self.environment_check).pack(side="right")
        refresh()

    def environment_check(self):
        def check():
            from .recognition import enable_cuda_dlls
            enable_cuda_dlls()
            import ctranslate2
            devices, _ = list_devices()
            return (f"GPU: {ctranslate2.get_cuda_device_count()}개\n"
                    f"재생음 입력: {len(devices)}개\n"
                    f"음성 인식: {self.recognizer_key or '준비 전'}")
        self.work(check, lambda msg: messagebox.showinfo("환경 진단", msg, parent=self))

    def save_settings(self):
        index = self.device_box.current()
        settings = dict(whisper=self.whisper_box.get(), compute=self.compute_box.get(),
                        **self.overlay.preferences(),
                        device=self.devices[index]["name"] if index >= 0 and self.devices else None,
                        model=self.settings.get("model"),
                        research_prompt=self.settings.get("research_prompt", ""))
        atomic_json(RUNTIME / "settings.json", settings)
        self.settings = settings

    def close(self):
        self.closed = True
        self.overlay.save_bounds()
        self.after_cancel(self.pump_timer)
        self.cancel_login.set()
        threading.Thread(target=self.translator.cancel, daemon=True).start()
        if self.pipeline:
            self.pipeline.stop()
        else:
            if self.translation_session:
                self.translation_session.cancel()
            if self.recognizer:
                self.recognizer.cancel()
        self.save_settings()
        self.destroy()


def acquire_window_lock(kernel, user, name):
    from ctypes import wintypes
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error != 183:
        return handle
    # A duplicate must not keep the original's named mutex alive.
    kernel.CloseHandle(handle)
    user.FindWindowW.restype = wintypes.HWND
    window = user.FindWindowW("TkTopLevel", "일본어 실시간 자막")
    if window:
        hwnd = wintypes.HWND(window)
        if user.IsIconic(hwnd):
            user.ShowWindowAsync(hwnd, 9)
        user.SetForegroundWindow(hwnd)
    return None


def main():
    os.environ.setdefault("HF_HOME", str(RUNTIME / "huggingface"))
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    mutex = None
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex = acquire_window_lock(kernel, ctypes.windll.user32, "Local\\JapaneseLiveSubtitles-v1")
        if not mutex:
            return
    try:
        app = App()
        app.mainloop()
    except Exception as exc:
        # Do not include exception text: OAuth and network errors can contain secrets.
        messagebox.showerror("실시간 자막", f"프로그램을 열지 못했습니다 ({type(exc).__name__}). 설치 및 진단 안내를 확인해 주세요.")
    finally:
        if mutex:
            kernel.CloseHandle(mutex)
