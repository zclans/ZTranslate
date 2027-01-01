"""Tell the user about a newer public version, and install it when they agree.

The version is the top heading of CHANGELOG.md, so a release is a push to main
that adds an entry there. Other pushes do not notify anyone.

The installer runs as its own process after the app has closed, because Windows
cannot replace packages in use. Keep this module free of third-party imports.
"""
from __future__ import annotations

import ctypes
import importlib.metadata
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import urllib.request
import zipfile
from pathlib import Path
from tkinter import messagebox, ttk
from typing import NamedTuple

from . import theme
from .storage import ROOT, RUNTIME

REPO = "https://github.com/zclans/ZTranslate"
GIT_URL = REPO + ".git"
ZIP_URL = REPO + "/archive/refs/heads/main.zip"
CHANGELOG_URL = "https://raw.githubusercontent.com/zclans/ZTranslate/main/CHANGELOG.md"
CHANGELOG = "CHANGELOG.md"
REQUIREMENTS = ("requirements.txt", "requirements-gpu.txt")
KEEP = {".git", ".venv", ".runtime", "models"}  # never written by an update
HEADING = re.compile(r"^##[ \t]+v?(\d+(?:\.\d+)*)\b.*$", re.MULTILINE)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class UpdateError(Exception):
    """A message that can be shown to the user as it is."""


class Update(NamedTuple):
    current: str
    latest: str
    notes: str


def _key(version):
    parts = [int(part) for part in version.split(".")]
    while parts and not parts[-1]:
        parts.pop()
    return tuple(parts)


def releases(text):
    """Return [(version, notes)] in file order."""
    found = list(HEADING.finditer(text))
    ends = [match.start() for match in found[1:]] + [len(text)]
    return [(match[1], text[match.end():end].strip()) for match, end in zip(found, ends)]


def compare(local, remote):
    """Describe every release newer than the local one, or None if there is none."""
    installed, published = releases(local), releases(remote)
    if not installed or not published:
        return None
    current = max((version for version, _ in installed), key=_key)
    newer = sorted((entry for entry in published if _key(entry[0]) > _key(current)),
                   key=lambda entry: _key(entry[0]), reverse=True)
    if not newer:
        return None
    notes = "\n\n".join(f"{version}\n{body}" if len(newer) > 1 else body for version, body in newer)
    notes = re.sub(r"^[-*][ \t]+", "• ", notes, flags=re.MULTILINE).replace("**", "").replace("`", "")
    return Update(current, newer[0][0], notes)


def check():
    """Ask GitHub once. Being offline must never get in the way of using the app."""
    try:
        local = (ROOT / CHANGELOG).read_text(encoding="utf-8")
        with urllib.request.urlopen(CHANGELOG_URL, timeout=8) as response:
            remote = response.read(1_000_000).decode("utf-8")
        return compare(local, remote)
    except Exception:
        return None


class UpdateDialog(tk.Toplevel):
    """Show what is new and ask. Calls accept() for yes; no or closing does nothing."""
    def __init__(self, parent, update, accept, scale=1.):
        super().__init__(parent)
        self.withdraw()
        self.accept = accept
        self.title("업데이트")
        self.configure(bg=theme.CANVAS)
        self.resizable(False, False)
        self.transient(parent)
        self.bind("<Escape>", lambda _: self.destroy())
        page = ttk.Frame(self, padding=round(20*scale))
        page.pack(fill="both", expand=True)
        ttk.Label(page, text="새로운 업데이트가 있습니다.\n업데이트를 진행하시겠습니까?",
                  font=("맑은 고딕", 12, "bold"), justify="center").pack()
        ttk.Label(page, text=f"현재 {update.current}  →  새 버전 {update.latest}",
                  foreground=theme.SECONDARY).pack(pady=(round(6*scale), round(12*scale)))
        if update.notes:
            ttk.Label(page, text="새로 바뀐 점").pack(anchor="w", pady=(0, 4))
            box = ttk.Frame(page)
            box.pack(fill="both", expand=True)
            self.notes = tk.Text(box, width=46, height=9, wrap="word", bg=theme.INPUT, fg=theme.TEXT,
                                 relief="flat", padx=10, pady=8, spacing3=3, highlightthickness=1,
                                 highlightbackground=theme.BORDER, highlightcolor=theme.BORDER,
                                 font=("맑은 고딕", 10))
            scroll = ttk.Scrollbar(box, command=self.notes.yview)
            self.notes.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            self.notes.pack(side="left", fill="both", expand=True)
            self.notes.insert("1.0", update.notes)
            self.notes.configure(state="disabled")
        row = ttk.Frame(page)
        row.pack(pady=(round(16*scale), 0))
        self.yes = ttk.Button(row, text="예", width=9, style="Accent.TButton", command=self._accept)
        self.yes.pack(side="left", padx=(0, 8))
        self.no = ttk.Button(row, text="아니요", width=9, command=self.destroy)
        self.no.pack(side="left")
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width()-self.winfo_reqwidth())//2
        y = parent.winfo_rooty() + round(40*scale)
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.deiconify()
        self.attributes("-topmost", True)
        self.grab_set()
        self.focus_force()

    def _accept(self):
        self.destroy()
        self.accept()


def launch_installer():
    """Start the installer, which waits for this process to end."""
    subprocess.Popen([sys.executable, "-m", "live_subtitles.update", str(os.getpid())], cwd=ROOT)


# --- Everything below runs in the installer process. ---

def _wait_for_exit(pid, seconds=60):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return  # already gone
    try:
        if kernel.WaitForSingleObject(handle, seconds*1000):
            raise UpdateError("앱이 아직 종료되지 않아 업데이트하지 않았습니다. 잠시 후 다시 실행해 주세요.")
    finally:
        kernel.CloseHandle(handle)


def _git(*args, timeout=180):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def _install_packages(source):
    """Install packages for the new version before its files go in, if its lists differ."""
    def lines(path):
        return path.read_text(encoding="utf-8").split() if path.exists() else []
    try:
        importlib.metadata.version("nvidia-cublas-cu12")
        names = REQUIREMENTS
    except importlib.metadata.PackageNotFoundError:
        names = REQUIREMENTS[:1]
    if all(lines(source / name) == lines(ROOT / name) for name in names):
        return
    python = Path(sys.executable).with_name("python.exe")
    result = subprocess.run([str(python if python.exists() else sys.executable), "-m", "pip", "install",
                             "--disable-pip-version-check", "--no-input", "-r", str(source / names[-1])],
                            cwd=ROOT, capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if result.returncode:
        raise UpdateError("새 버전에 필요한 패키지를 설치하지 못했습니다. 인터넷 연결을 확인해 주세요.")


def _update_git(work, status):
    """Fast-forward a clone. Never discards local commits or edits."""
    if not shutil.which("git"):
        raise UpdateError("Git으로 설치한 폴더인데 Git을 찾지 못했습니다. Git을 설치한 뒤 다시 시도해 주세요.")
    if _git("fetch", GIT_URL, "main").returncode:
        raise UpdateError("새 버전을 내려받지 못했습니다. 인터넷 연결을 확인해 주세요.")
    target = _git("rev-parse", "FETCH_HEAD").stdout.decode().strip()
    if _git("merge-base", "--is-ancestor", "HEAD", target).returncode:
        raise UpdateError("이 폴더에는 공개 버전에 없는 커밋이 있어 자동으로 업데이트할 수 없습니다. 직접 병합해 주세요.")
    for name in REQUIREMENTS:
        content = _git("show", f"{target}:{name}")
        if not content.returncode:
            (work / name).write_bytes(content.stdout)
    status("필요한 패키지를 확인하고 있습니다.")
    _install_packages(work)
    status("새 버전을 적용하고 있습니다.")
    if _git("merge", "--ff-only", target).returncode:
        raise UpdateError("직접 수정한 파일이 새 버전과 겹쳐 업데이트하지 않았습니다. 수정한 내용을 정리한 뒤 다시 시도해 주세요.")


def _update_zip(work, status):
    """Update a folder that was downloaded as a ZIP."""
    archive, unpacked = work / "main.zip", work / "new"
    try:
        with urllib.request.urlopen(ZIP_URL, timeout=30) as response, archive.open("wb") as file:
            shutil.copyfileobj(response, file)
        with zipfile.ZipFile(archive) as content:
            content.extractall(unpacked)
    except (OSError, zipfile.BadZipFile):
        raise UpdateError("새 버전을 내려받지 못했습니다. 인터넷 연결을 확인해 주세요.") from None
    folders = list(unpacked.iterdir())
    if len(folders) != 1 or not (folders[0] / "app.py").is_file():
        raise UpdateError("내려받은 새 버전이 올바르지 않습니다. 잠시 후 다시 시도해 주세요.")
    status("필요한 패키지를 확인하고 있습니다.")
    _install_packages(folders[0])
    status("새 버전을 적용하고 있습니다.")
    _replace_files(folders[0], work / "old")


def _replace_files(source, backup):
    """Copy the new files in; if any of them fails, put every old one back."""
    done = []
    try:
        for path in sorted(source.rglob("*")):
            name = path.relative_to(source)
            if path.is_dir() or name.parts[0] in KEEP:
                continue
            target, saved = ROOT / name, backup / name
            existed = target.exists()
            if existed:
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)
            target.parent.mkdir(parents=True, exist_ok=True)
            done.append((target, saved if existed else None))
            shutil.copyfile(path, target)
    except OSError:
        for target, saved in reversed(done):
            if saved:
                shutil.copyfile(saved, target)
            else:
                target.unlink(missing_ok=True)
        raise UpdateError("파일을 바꾸지 못해 이전 버전으로 되돌렸습니다. 열려 있는 파일을 닫고 다시 시도해 주세요.") from None


def install(status=lambda _: None):
    RUNTIME.mkdir(parents=True, exist_ok=True)
    status("새 버전을 내려받고 있습니다.")
    with tempfile.TemporaryDirectory(prefix="update-", dir=RUNTIME, ignore_cleanup_errors=True) as work:
        (_update_git if (ROOT / ".git").exists() else _update_zip)(Path(work), status)


def main(pid):
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    root.title("업데이트")
    root.configure(bg=theme.CANVAS)
    root.resizable(False, False)
    root.protocol("WM_DELETE_WINDOW", lambda: None)  # not halfway through replacing files
    label = tk.Label(root, text="앱을 종료하고 있습니다.", bg=theme.CANVAS, fg=theme.TEXT,
                     font=("맑은 고딕", 11), width=36)
    label.pack(padx=24, pady=(24, 12))
    bar = ttk.Progressbar(root, mode="indeterminate")
    bar.pack(fill="x", padx=24, pady=(0, 24))
    bar.start(15)
    root.update_idletasks()
    root.geometry(f"+{(root.winfo_screenwidth()-root.winfo_reqwidth())//2}+{root.winfo_screenheight()//3}")
    events = queue.Queue()

    def run():
        error = None
        try:
            _wait_for_exit(pid)
            install(lambda message: events.put(("status", message)))
        except UpdateError as exc:
            error = str(exc)
        except Exception as exc:
            error = f"업데이트하지 못했습니다 ({type(exc).__name__}). 잠시 후 다시 시도해 주세요."
        events.put(("done", error))

    def poll():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "status":
                    label.configure(text=value)
                    continue
                bar.stop()
                if value:
                    messagebox.showerror("업데이트", value, parent=root)
                root.destroy()
                return
        except queue.Empty:
            root.after(50, poll)

    threading.Thread(target=run, daemon=True).start()
    poll()
    root.mainloop()
    # Open the app again either way: the new version, or the untouched old one.
    subprocess.Popen([sys.executable, str(ROOT / "app.py")], cwd=ROOT)


if __name__ == "__main__":
    main(int(sys.argv[1]))
