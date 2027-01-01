"""자막 메이커 — 일본어 영상 링크를 붙여 넣거나 영상 파일을 넣으면 한국어 자막을 만들어 팟플레이어로 열어 준다."""
import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from ctypes import wintypes as wt
from pathlib import Path
from tkinter import filedialog

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("JPSubtitle.App")
except Exception:
    pass

import customtkinter as ctk  # noqa: E402

import engine  # noqa: E402

try:                                    # 영상 파일 끌어다 놓기 (없으면 [파일] 버튼만)
    from tkinterdnd2 import DND_FILES, TkinterDnD
except Exception:                       # noqa: BLE001
    TkinterDnD = None


class Root(ctk.CTk, *( (TkinterDnD.DnDWrapper,) if TkinterDnD else () )):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.dnd = False
        if TkinterDnD:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd = True
            except Exception:           # noqa: BLE001
                pass

APP_NAME = "자막 메이커"
APP_VERSION = "1.0.0"
APP_DIR = Path(__file__).resolve().parent
APP_ICON = APP_DIR / "icon.ico"
DATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "JPSubtitle"
CONFIG_PATH = DATA_DIR / "config.json"
HISTORY_PATH = DATA_DIR / "history.json"
JOBS_DIR = DATA_DIR / "jobs"
POLISH_DIR = DATA_DIR / "polish"       # 다듬기에서 고친 줄의 전·후 (되돌리기용)
ERROR_LOG = DATA_DIR / "errors.txt"

DEFAULT_CONFIG = {
    "out_dir": r"D:\Videos\자막영상" if os.path.isdir("D:\\") else str(Path.home() / "Videos" / "자막영상"),
    "srt_mode": "ko",          # ko = 한국어만, both = 한국어 + 일본어 원문
    "auto_open": True,
}

FONT = "Malgun Gothic"
C = {
    "bg": "#16181d", "card": "#1f2228", "line": "#2c3038", "fg": "#e8e8e8", "sub": "#9aa0a6",
    "accent": "#5b8def", "accent_h": "#4a7ad6", "ok": "#4caf7a", "warn": "#e0b84f", "bad": "#e05d5d",
    "btn": "#2c3038", "btn_h": "#3a3f49",
}
URL_RE = re.compile(r"https?://\S+")

# 단계: (이름, 전체 진행에서 차지하는 구간)
STAGES = {
    "probe": ("확인", 0.00, 0.03),
    "audio": ("소리 받기", 0.03, 0.12),
    "asr": ("받아쓰기", 0.12, 0.72),
    "translate": ("번역", 0.72, 0.92),
    "video": ("영상 받기", 0.92, 1.00),
    "done": ("완료", 1.00, 1.00),
}
STEP_ORDER = ["audio", "asr", "translate", "video"]


# ---------------------------------------------------------------- 저장
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    try:
        engine.save_json_file(path, data, indent=1, wait=1.0)
    except Exception:
        log_error("save_json")


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    data = load_json(CONFIG_PATH, {})
    for k in DEFAULT_CONFIG:
        if k in data:
            cfg[k] = data[k]
    if data and any(k not in DEFAULT_CONFIG for k in data):     # 예전 번역 설정(Claude·DeepL 키 등)은 지움
        save_json(CONFIG_PATH, cfg)
    return cfg


def log_error(where):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if ERROR_LOG.exists() and ERROR_LOG.stat().st_size > 512 * 1024:
            ERROR_LOG.unlink()
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {where}\n{traceback.format_exc()}\n")
    except Exception:
        pass


def save_lines(video_id, lines):
    save_json(JOBS_DIR / f"{video_id}.json", [l.__dict__ for l in lines])


def read_lines(video_id):
    return [engine.Line(**d) for d in load_json(JOBS_DIR / f"{video_id}.json", [])]


# ---------------------------------------------------------------- 작업 표시줄 이름·아이콘
class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("ptr", ctypes.c_void_p), ("pad", ctypes.c_void_p)]


class _PropKey(ctypes.Structure):
    _fields_ = [("fmtid", ctypes.c_byte * 16), ("pid", ctypes.c_ulong)]


def set_taskbar_identity(hwnd):
    """작업 표시줄 버튼이 "Python" 대신 자막 메이커 이름·아이콘으로 보이게 창 속성을 붙인다."""
    try:
        import uuid
        if not APP_ICON.exists():
            return
        cmd = f'"{Path(sys.executable).resolve()}" "{Path(__file__).resolve()}"'
        iid = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99").bytes_le)
        store = ctypes.c_void_p()
        if ctypes.windll.shell32.SHGetPropertyStoreForWindow(wt.HWND(hwnd), ctypes.byref(iid), ctypes.byref(store)):
            return
        vtbl = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PropKey),
                                       ctypes.POINTER(_PropVariant))(vtbl[6])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
        fmtid = uuid.UUID("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3").bytes_le
        keep = []
        for pid, text in ((5, "JPSubtitle.App"), (2, cmd), (3, f"{APP_ICON},0"), (4, APP_NAME)):
            key = _PropKey((ctypes.c_byte * 16).from_buffer_copy(fmtid), pid)
            buf = ctypes.create_unicode_buffer(text)
            keep.append(buf)
            set_value(store, ctypes.byref(key), ctypes.byref(_PropVariant(31, 0, 0, 0, ctypes.cast(buf, ctypes.c_void_p))))
        release(store)
    except Exception:
        pass


def _use_app_icon(win):
    """customtkinter 가 창마다 붙이는 파란 기본 아이콘 대신 앱 아이콘 + 작업 표시줄 이름."""
    try:
        if APP_ICON.exists():
            win.iconbitmap(str(APP_ICON))
    except Exception:
        pass

    def apply(_e=None):
        try:
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            if hwnd and getattr(win, "_identity_hwnd", None) != hwnd:
                win._identity_hwnd = hwnd
                set_taskbar_identity(hwnd)
        except Exception:
            pass
    if not getattr(win, "_identity_bound", False):
        win._identity_bound = True
        win.bind("<Map>", apply, add="+")
    apply()


ctk.CTk._windows_set_titlebar_icon = _use_app_icon
ctk.CTkToplevel._windows_set_titlebar_icon = _use_app_icon


# ---------------------------------------------------------------- 꾸미기
def fmt_dur(sec):
    sec = int(sec or 0)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}시간 {m}분" if h else (f"{m}분 {s}초" if m else f"{s}초")


def elide(s, n):
    return s if len(s) <= n else s[:n - 1] + "…"


def fmt_size(b):
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:,.1f}GB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:,.0f}MB"
    return f"{max(b, 0) / 1024:,.0f}KB"


def fixed_drives():
    """내장 디스크 드라이브 글자 목록 (USB·CD·네트워크 드라이브 제외)."""
    out = []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        if mask & (1 << i):
            letter = chr(65 + i)
            if ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\") == 3:   # DRIVE_FIXED
                out.append(letter)
    return out


def drive_dir(letter):
    """드라이브를 고르면 쓸 기본 폴더."""
    if letter == "C":
        return str(Path.home() / "자막영상")
    if os.path.isdir(f"{letter}:\\Videos"):
        return f"{letter}:\\Videos\\자막영상"
    return f"{letter}:\\자막영상"


def drive_free(letter):
    import shutil
    try:
        return shutil.disk_usage(f"{letter}:\\").free
    except OSError:
        return 0


def find_chrome():
    """크롬 실행 파일 (레지스트리 App Paths → 흔한 설치 위치)."""
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                p = winreg.QueryValue(k, None)
                if p and os.path.exists(p.strip('"')):
                    return p.strip('"')
        except OSError:
            pass
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        p = os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
        if base and os.path.exists(p):
            return p
    return None


def open_in_chrome(url):
    """크롬으로 주소 열기. 크롬이 없으면 False."""
    import subprocess
    chrome = find_chrome()
    if not chrome:
        return False
    subprocess.Popen([chrome, url])
    return True


def keep_awake(on):
    """만드는 동안 화면이 꺼지거나 절전에 들어가지 않게 (부른 스레드가 살아 있는 동안).
    화면이 꺼지면 크롬이 모든 창을 '안 보임'으로 쳐서 영상을 불러오지 않아, 자리를 비우면 나눠 듣기가 실패했다."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(0x80000003 if on else 0x80000000))
    except Exception:       # noqa: BLE001
        pass


def is_youtube(url):
    return bool(re.search(r"(^|\.)(youtube\.com|youtu\.be)/", re.sub(r"^https?://", "", url)))


WEB_DIR = DATA_DIR / "web"


def load_web_items():
    """크롬으로 만든 자막 (주소만 넣기 · 크롬에서 직접) — 확장 프로그램이 쓰는 자막 파일에서 바로 읽는다."""
    out = []
    for p in WEB_DIR.glob("*.json"):
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        out.append({"web": True, "id": "web-" + p.stem, "path": str(p), "url": d.get("url", ""),
                    "title": d.get("title") or d.get("url") or "크롬 영상", "duration": d.get("duration", 0),
                    "translated": d.get("translated", False), "partial": d.get("partial", False),
                    "nlines": len(d.get("lines", [])), "created": d.get("created", p.stat().st_mtime),
                    "missing": sum(1 for l in d.get("lines", []) if not (l.get("ko") or "").strip())})
    return out


def item_files(item):
    """목록 한 줄에 딸린, 지워도 되는 파일들. 내 컴퓨터 영상으로 만든 건 자막만 (원래 영상은 절대 안 지움)."""
    if item.get("web"):
        paths = (item.get("path"),)
    else:
        paths = (item.get("srt_path"),) if item.get("local") else (item.get("video_path"), item.get("srt_path"))
    return [p for p in paths if p and os.path.exists(p)]


def item_size(item):
    total = 0
    for p in item_files(item):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


# ---------------------------------------------------------------- 앱
class App:
    def __init__(self):
        ctk.set_appearance_mode("dark")
        self.cfg = load_config()
        self.history = load_json(HISTORY_PATH, [])
        self.q = queue.Queue()
        self.busy = False
        self.cancel = None
        self.started_at = 0.0
        self.pending = []           # 기다리는 차례: ("file", 경로) · ("url", 링크) — 여러 개 넣으면 하나씩
        self.local_job = False
        self.auto_job = False       # 크롬에서 알아서 나눠 듣는 중

        r = self.root = Root(fg_color=C["bg"])
        r.title(APP_NAME)
        r.geometry("620x720")
        r.minsize(520, 520)
        f = lambda size, bold=False: ctk.CTkFont(FONT, size, "bold" if bold else "normal")
        self.f = f

        # 머리
        head = ctk.CTkFrame(r, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(18, 6))
        ctk.CTkLabel(head, text="자막 메이커", font=f(20, True), text_color=C["fg"]).pack(side="left")
        ctk.CTkLabel(head, text="  일본어 영상 → 한국어 자막", font=f(12), text_color=C["sub"]).pack(side="left", pady=(6, 0))
        ctk.CTkButton(head, text="⚙ 설정", width=70, height=30, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=self.open_settings).pack(side="right")
        ctk.CTkButton(head, text="📖 용어집", width=80, height=30, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=self.open_glossary).pack(side="right", padx=(0, 6))
        self.head = head

        # 링크 입력
        card = ctk.CTkFrame(r, fg_color=C["card"], corner_radius=12)
        card.pack(fill="x", padx=20, pady=6)
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=(14, 6))
        self.url = ctk.CTkEntry(row, height=38, font=f(13), fg_color=C["bg"], border_color=C["line"],
                                placeholder_text="유튜브 링크, 또는 영상 파일을 여기로 끌어다 놓기")
        self.url.pack(side="left", fill="x", expand=True)
        self.url.bind("<Return>", lambda e: self.start())
        ctk.CTkButton(row, text="붙여넣기", width=78, height=38, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=self.paste).pack(side="left", padx=(8, 0))
        ctk.CTkButton(row, text="영상 파일", width=78, height=38, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=self.pick_files).pack(side="left", padx=(6, 0))
        self.go_btn = ctk.CTkButton(card, text="자막 만들기", height=42, font=f(14, True), fg_color=C["accent"],
                                    hover_color=C["accent_h"], command=self.start)
        self.go_btn.pack(fill="x", padx=14, pady=(4, 8))

        # 저장 위치 (드라이브 고르기)
        srow = ctk.CTkFrame(card, fg_color="transparent")
        srow.pack(fill="x", padx=14, pady=(0, 6))
        ctk.CTkLabel(srow, text="저장 위치", font=f(12), text_color=C["sub"]).pack(side="left", padx=(2, 10))
        self.drives = fixed_drives()
        self.drive_seg = ctk.CTkSegmentedButton(
            srow, values=[" "], font=f(11), height=28, command=self.pick_drive,
            selected_color=C["accent"], selected_hover_color=C["accent_h"],
            unselected_color=C["bg"], unselected_hover_color=C["btn_h"], fg_color=C["bg"])
        self.drive_seg.pack(side="left")
        drow = ctk.CTkFrame(card, fg_color="transparent")
        drow.pack(fill="x", padx=14, pady=(0, 6))
        self.dir_lbl = ctk.CTkLabel(drow, text="", font=f(11), text_color=C["sub"], anchor="w")
        self.dir_lbl.pack(side="left", fill="x", expand=True, padx=(4, 0))
        sbtn = dict(height=24, font=f(11), fg_color=C["btn"], hover_color=C["btn_h"])
        ctk.CTkButton(drow, text="열기", width=44, command=self.open_out_dir, **sbtn).pack(side="right")
        ctk.CTkButton(drow, text="바꾸기", width=54, command=self.choose_out_dir, **sbtn).pack(side="right", padx=(0, 4))

        # 진행
        self.prog_card = ctk.CTkFrame(r, fg_color=C["card"], corner_radius=12)
        pc = self.prog_card
        self.p_title = ctk.CTkLabel(pc, text="", font=f(13, True), text_color=C["fg"], anchor="w")
        self.p_title.pack(fill="x", padx=16, pady=(14, 4))
        steps = ctk.CTkFrame(pc, fg_color="transparent")
        steps.pack(fill="x", padx=12)
        self.step_lbl = {}
        for k in STEP_ORDER:
            lb = ctk.CTkLabel(steps, text=STAGES[k][0], font=f(11), text_color=C["sub"], fg_color=C["bg"],
                              corner_radius=10, width=80, height=24)
            lb.pack(side="left", padx=4)
            self.step_lbl[k] = lb
        self.bar = ctk.CTkProgressBar(pc, height=10, progress_color=C["accent"], fg_color=C["bg"])
        self.bar.set(0)
        self.bar.pack(fill="x", padx=16, pady=(12, 6))
        prow = ctk.CTkFrame(pc, fg_color="transparent")
        prow.pack(fill="x", padx=16, pady=(0, 12))
        self.p_text = ctk.CTkLabel(prow, text="", font=f(11), text_color=C["sub"], anchor="w", justify="left",
                                   wraplength=430)
        self.p_text.pack(side="left", fill="x", expand=True)
        self.cancel_btn = ctk.CTkButton(prow, text="취소", width=60, height=28, font=f(11), fg_color=C["btn"],
                                        hover_color=C["btn_h"], command=self.do_cancel)
        self.cancel_btn.pack(side="right")
        self.queue_lbl = ctk.CTkLabel(pc, text="", font=f(11), text_color=C["accent"], anchor="w")

        # 최근
        lhead = ctk.CTkFrame(r, fg_color="transparent")
        lhead.pack(fill="x", padx=22, pady=(12, 2))
        ctk.CTkLabel(lhead, text="최근 만든 자막", font=f(13, True), text_color=C["fg"]).pack(side="left")
        self.total_lbl = ctk.CTkLabel(lhead, text="", font=f(11), text_color=C["sub"])
        self.total_lbl.pack(side="right")
        self.list = ctk.CTkScrollableFrame(r, fg_color=C["card"], corner_radius=12)
        self.list.pack(fill="both", expand=True, padx=20, pady=(4, 18))

        if r.dnd:                   # 창 어디에 놓아도 됨
            r.drop_target_register(DND_FILES)
            r.dnd_bind("<<Drop>>", self.on_drop)

        _use_app_icon(r)
        self.refresh_drive()
        self.refresh_list()

        # 크롬 확장 프로그램 연결 창구 (127.0.0.1:47321)
        import web_server
        self.web = web_server.WebSubServer(
            DATA_DIR / "web", get_translator=self.translator, get_srt_mode=lambda: self.cfg["srt_mode"],
            notify=lambda kind, data: self.q.put((kind, data)))
        if not self.web.start():
            log_error("web_server: " + str(self.web.error))
        r.bind("<FocusIn>", self.on_focus, add="+")
        r.after(100, self.poll)
        r.after(5000, self.check_update)        # GitHub 에 새 버전이 있으면 받아서 다시 켬
        if os.environ.pop("JPSUB_RESTART", "") == "min":      # 업데이트로 다시 켰는데 원래 내려 둔 창이었음
            r.after(300, r.iconify)
        if self.version_changed():
            self.show_updated()

    def version_changed(self):
        """프로그램 파일이 지난번 켰을 때와 다르면 True (자동 업데이트·ZIP 덮어쓰기 모두). 처음 켤 때는 False."""
        import hashlib
        here = Path(__file__).resolve().parent
        h = hashlib.sha256()
        for p in sorted(list(here.glob("*.py")) + list((here / "chrome-ext").glob("*"))):
            try:
                h.update(p.name.encode() + p.read_bytes())
            except OSError:
                pass
        now = h.hexdigest()
        mark = DATA_DIR / "version.txt"
        try:
            old = mark.read_text(encoding="utf-8").strip()
        except OSError:
            old = ""
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            mark.write_text(now, encoding="utf-8")
        except OSError:
            pass
        return bool(old) and old != now

    def show_updated(self):
        """자동 업데이트로 다시 켜졌다는 안내 (창을 내려 뒀으면 다시 열었을 때 보이게 조금 길게)."""
        bar = ctk.CTkLabel(self.root, text="✔ 새 버전으로 업데이트했어요", font=self.f(12, True),
                           text_color="#0f2a17", fg_color="#7bd88f", corner_radius=8, height=30)
        bar.pack(fill="x", padx=20, pady=(0, 6), after=self.head)
        self.root.after(15000, bar.destroy)

    # ---------- 입력
    def paste(self):
        try:
            text = self.root.clipboard_get()
        except Exception:
            text = ""
        m = URL_RE.search(text or "")
        self.url.delete(0, "end")
        if m:
            self.url.insert(0, m.group(0))
        elif engine.is_media_file((text or "").strip().strip('"')):    # 탐색기 '경로로 복사'
            self.url.insert(0, text.strip().strip('"'))

    def pick_files(self):
        paths = filedialog.askopenfilenames(
            parent=self.root, title="자막을 만들 영상 고르기 (여러 개 가능)",
            filetypes=[("영상·소리 파일", " ".join("*" + e for e in sorted(engine.MEDIA_EXTS))), ("모든 파일", "*.*")])
        if paths:
            self.add_files(list(paths))

    def on_drop(self, event):
        self.add_files(list(self.root.tk.splitlist(event.data)))

    def add_files(self, paths):
        """영상 파일들을 줄 세우고, 쉬고 있으면 바로 시작."""
        good = [os.path.abspath(p) for p in paths if engine.is_media_file(p)]
        bad = len(paths) - len(good)
        known = {os.path.normcase(v) for _k, v in self.pending}
        for p in good:
            if os.path.normcase(p) not in known:
                self.pending.append(("file", p))
                known.add(os.path.normcase(p))
        if not good:
            self.show_progress_card()
            self.set_progress_text("영상 파일이 아니에요. mp4·mkv·avi 같은 영상(또는 mp3 같은 소리) 파일을 넣어 주세요.", C["bad"])
            return
        if self.busy:
            self.show_queue(f" (영상이 아닌 파일 {bad}개는 뺐어요)" if bad else "")
            return
        self.next_file()

    def add_urls(self, urls):
        """링크 여러 개를 줄 세운다 (만드는 중에 넣어도 됨). 새로 넣은 개수를 돌려준다."""
        known = {v for _k, v in self.pending}
        n = 0
        for u in urls:
            if u not in known:
                self.pending.append(("url", u))
                known.add(u)
                n += 1
        return n

    def show_queue(self, extra=""):
        """만드는 중에 차례를 넣었을 때 알려 줌 (진행 글 아래 따로)."""
        if self.pending:
            self.queue_lbl.configure(text=f"다음 차례 {len(self.pending)}개 기다리는 중{extra}  (취소하면 같이 빠져요)")
            if not self.queue_lbl.winfo_manager():
                self.queue_lbl.pack(fill="x", padx=16, pady=(0, 10))
        elif self.queue_lbl.winfo_manager():
            self.queue_lbl.pack_forget()

    def next_file(self):
        if self.busy or not self.pending:
            self.show_queue()
            return
        kind, v = self.pending.pop(0)
        self.show_queue()
        if kind == "url":
            job = engine.Job(url=v, out_dir=self.cfg["out_dir"])
            self.local_job = self.auto_job = False
            self.run_worker(lambda cancel: self.work_new(job, cancel), "영상 정보를 확인하고 있어요…")
            return
        job = engine.Job(url="", out_dir=os.path.dirname(v), video_path=v)
        self.local_job = True
        self.auto_job = False
        self.run_worker(lambda cancel: self.work_file(job, cancel), elide(os.path.basename(v), 46))

    def on_focus(self, _e=None):
        """링크를 복사해 두고 앱을 누르면 저절로 들어가게 (칸이 비어 있을 때만)."""
        if self.busy or self.url.get().strip():
            return
        try:
            text = self.root.clipboard_get()
        except Exception:
            return
        m = URL_RE.search(text or "")
        if m and m.group(0) != getattr(self, "_last_auto", None):
            self._last_auto = m.group(0)
            self.url.insert(0, m.group(0))

    # ---------- 저장 위치
    def drive_label(self, letter):
        return f"{letter} 드라이브 · {fmt_size(drive_free(letter))} 남음"

    def refresh_drive(self):
        """드라이브 버튼(남은 용량 포함)과 지금 폴더를 다시 보여 준다."""
        self._seg_map = {self.drive_label(d): d for d in self.drives}
        self.drive_seg.configure(values=list(self._seg_map))
        cur = os.path.splitdrive(self.cfg["out_dir"])[0][:1].upper()
        for label, d in self._seg_map.items():
            if d == cur:
                self.drive_seg.set(label)
                break
        else:
            self.drive_seg.set("")
        p = self.cfg["out_dir"]
        if len(p) > 48:                     # 긴 경로는 가운데를 줄임
            p = p[:16] + "…" + p[-30:]
        self.dir_lbl.configure(text=f"📁 {p}")

    def pick_drive(self, label):
        d = self._seg_map.get(label)
        if not d:
            return
        if os.path.splitdrive(self.cfg["out_dir"])[0][:1].upper() != d:
            self.cfg["out_dir"] = drive_dir(d)
            save_json(CONFIG_PATH, self.cfg)
        self.refresh_drive()

    def choose_out_dir(self):
        start = self.cfg["out_dir"] if os.path.isdir(self.cfg["out_dir"]) else os.path.dirname(self.cfg["out_dir"])
        d = filedialog.askdirectory(parent=self.root, initialdir=start, title="자막 영상을 저장할 폴더")
        if d:
            self.cfg["out_dir"] = os.path.normpath(d)
            save_json(CONFIG_PATH, self.cfg)
            self.refresh_drive()

    def open_out_dir(self):
        import subprocess
        try:
            os.makedirs(self.cfg["out_dir"], exist_ok=True)
            subprocess.Popen(["explorer", os.path.normpath(self.cfg["out_dir"])])
        except Exception:
            log_error("open_out_dir")

    @staticmethod
    def translator():
        """번역은 이 컴퓨터에서 (Hy-MT3 7B · 무료 · 한도 없음). 처음 번역할 때 모델을 받는다."""
        import local_mt
        return local_mt.LocalTranslator()

    # ---------- 작업
    def start(self):
        url = self.url.get().strip()
        urls = list(dict.fromkeys(URL_RE.findall(url)))
        if self.busy or len(urls) > 1:          # 만드는 중이거나 링크 여러 개 → 차례로
            if engine.is_media_file(url.strip('"')):
                self.url.delete(0, "end")
                self.add_files([url.strip('"')])
                return
            if not urls:
                return
            n = self.add_urls(urls)
            self.url.delete(0, "end")
            if self.busy:
                self.show_queue(f" (방금 {n}개 넣음)" if n else " (이미 넣은 링크예요)")
            else:
                self.next_file()
            return
        if engine.is_media_file(url.strip('"')):
            self.url.delete(0, "end")
            self.add_files([url.strip('"')])
            return
        if not URL_RE.match(url):
            self.show_progress_card()
            self.set_progress_text("링크가 아니에요. 유튜브 주소(https://…)를 붙여 넣어 주세요.", C["bad"])
            self.p_title.configure(text="")
            self.bar.set(0)
            self.cancel_btn.configure(state="disabled")
            return
        job = engine.Job(url=url, out_dir=self.cfg["out_dir"])
        self.local_job = False
        self.auto_job = False
        self.run_worker(lambda cancel: self.work_new(job, cancel), "영상 정보를 확인하고 있어요…")

    def run_worker(self, fn, title):
        self.busy = True
        self.cancel = threading.Event()
        self.started_at = time.time()
        self.go_btn.configure(text="만드는 중… (링크를 넣고 누르면 다음 차례로)")
        self.cancel_btn.configure(state="normal")
        self.show_progress_card()
        self.p_title.configure(text=title)
        self.bar.set(0)
        self.set_steps(None)
        self.set_progress_text("")
        cancel = self.cancel

        def run():
            try:
                keep_awake(True)
                fn(cancel)
            except engine.Cancelled:
                self.q.put(("error", "취소했어요."))
            except engine.TranslateError as e:
                self.q.put(("error", str(e)))
            except Exception as e:      # noqa: BLE001
                log_error("worker")
                self.q.put(("error", str(e) or e.__class__.__name__))
            finally:
                keep_awake(False)
                self.q.put(("finished", None))
        threading.Thread(target=run, daemon=True).start()

    def work_new(self, job, cancel):
        def prog(stage, p, msg):
            self.q.put(("progress", (stage, p, msg, job.title)))
        try:
            engine.run_job(job, translator=self.translator(), srt_mode=self.cfg["srt_mode"],
                           progress=prog, cancel=cancel)
        except (engine.Cancelled, engine.TranslateError):
            raise
        except Exception:
            # 받을 수 없는 사이트(유튜브 말고) → 크롬에서 알아서 나눠 듣기로
            if job.lines or is_youtube(job.url) or cancel.is_set():
                raise
            return self.work_auto(job.url, cancel)
        save_lines(job.video_id or str(int(job.created)), job.lines)
        self.q.put(("done", job))

    def work_auto(self, url, cancel):
        """주소를 크롬에 넘겨 최소화된 창에서 여러 구간으로 나눠 동시에 듣게 하고, 다 되면 자막 완성."""
        self.q.put(("mode", "auto"))
        job = self.web.create_auto(url)
        if not open_in_chrome(self.web.claim_url(job)):
            self.web.cancel_auto(job, "error", "")
            raise RuntimeError("크롬을 찾지 못했어요. 이 사이트는 크롬에서 영상을 열고 [자막 만들기]를 눌러 주세요.")
        title = elide(re.sub(r"^https?://(www\.)?", "", url), 40)
        t0 = time.time()
        listen_t0 = None
        while True:
            if cancel.is_set():
                self.web.cancel_auto(job)
                raise engine.Cancelled()
            st = job.status
            if st == "waiting":
                if time.time() - t0 > 30:
                    self.web.cancel_auto(job, "error", "")
                    raise RuntimeError("크롬의 자막 메이커 확장 프로그램이 응답하지 않아요. chrome://extensions 에서 "
                                       "자막 메이커를 켜고 새로 고침(↻)을 한 번 눌러 주세요.")
                self.q.put(("progress", ("audio", 0, "크롬에 넘기는 중…", title)))
            elif st == "probing":
                self.q.put(("progress", ("audio", 0, "크롬에서 영상을 찾는 중…", title)))
            elif st == "listening":
                title = job.title or title
                p = job.progress
                listen_t0 = listen_t0 or time.time()
                el = time.time() - listen_t0
                left = f" · 약 {max(1, int(el / p * (1 - p) / 60 + 0.5))}분 남음" if p > 0.03 else ""
                self.q.put(("progress", ("audio", p, f"크롬에서 {len(job.segs)}곳 나눠 듣는 중 {int(p * 100)}%{left}",
                                         title)))
            elif st in ("queued", "asr"):
                self.q.put(("progress", ("asr", job.progress, job.message or "받아쓰기 준비 중…", title)))
            elif st == "translate":
                self.q.put(("progress", ("translate", job.progress, job.message or "번역 중…", title)))
            elif st == "ready":
                self.q.put(("auto_done", {"url": url, "lines": job.nlines, "translated": job.translated,
                                          "warn": job.message, "title": title}))
                return
            elif st in ("error", "cancelled"):
                raise RuntimeError(job.message or "크롬에서 듣지 못했어요.")
            time.sleep(0.5)

    def work_file(self, job, cancel):
        def prog(stage, p, msg):
            self.q.put(("progress", (stage, p, msg, job.title)))
        ours = [h.get("srt_path", "") for h in self.history]
        engine.run_file_job(job, translator=self.translator(), srt_mode=self.cfg["srt_mode"],
                            progress=prog, cancel=cancel, ours=ours)
        save_lines(job.video_id, job.lines)
        self.q.put(("done", job))

    def work_translate(self, item, cancel):
        lines = read_lines(item["id"])
        if not lines:
            raise RuntimeError("받아쓴 기록을 찾지 못했어요. 다시 만들어 주세요.")
        tr = self.translator()
        if tr is None:
            raise RuntimeError("번역 키가 없어요. ⚙ 설정에서 키를 넣어 주세요.")
        tr.title = item.get("title", "")

        def prog(stage, p, msg):
            self.q.put(("progress", (stage, p, msg, item["title"])))
        some = any((l.ko or "").strip() for l in lines)       # 지난번에 중간까지 번역됐으면 남은 줄만
        try:
            tr.translate(lines, prog, cancel, only_missing=some)
        finally:                                              # 또 멈춰도 이번에 번역한 만큼은 남긴다
            engine.write_srt(item["srt_path"], lines, self.cfg["srt_mode"] if any(l.ko for l in lines) else "ja")
            save_lines(item["id"], lines)
            item["missing"] = sum(1 for l in lines if not (l.ko or "").strip())
            item["nlines"] = len(lines)
            save_json(HISTORY_PATH, self.history)
        self.q.put(("translated", item))

    def do_cancel(self):
        if self.cancel:
            self.cancel.set()
            self.set_progress_text("취소하는 중…")

    # ---------- 진행 화면
    def show_progress_card(self):
        if not self.prog_card.winfo_manager():          # 링크 입력 칸 바로 아래에 한 번만
            self.prog_card.pack(fill="x", padx=20, pady=6, after=self.go_btn.master)

    def set_steps(self, current):
        idx = STEP_ORDER.index(current) if current in STEP_ORDER else (len(STEP_ORDER) if current == "done" else -1)
        for i, k in enumerate(STEP_ORDER):
            lb = self.step_lbl[k]
            name = STAGES[k][0]
            if self.local_job:      # 내 영상: 받을 게 없음
                name = {"audio": "소리 꺼내기", "video": "자막 저장"}.get(k, name)
            elif self.auto_job:     # 크롬에서 나눠 듣기
                name = {"audio": "크롬에서 듣기", "video": "자막 저장"}.get(k, name)
            lb.configure(text=name, width=80)
            if i < idx:
                lb.configure(fg_color="#24382c", text_color=C["ok"])
            elif i == idx:
                lb.configure(fg_color=C["accent"], text_color="white")
            else:
                lb.configure(fg_color=C["bg"], text_color=C["sub"])

    def set_progress_text(self, text, color=None):
        self.p_text.configure(text=text, text_color=color or C["sub"])

    def poll(self):
        """작업 소식 받기. 일하는 중엔 0.1초마다, 쉬는 중엔 0.3초마다 (켜 둔 채 쉴 때 CPU 덜 쓰게)."""
        got = False
        try:
            while True:
                kind, data = self.q.get_nowait()
                got = True
                getattr(self, "on_" + kind)(data)
        except queue.Empty:
            pass
        self.root.after(100 if self.busy or got else 300, self.poll)

    def on_mode(self, mode):
        self.auto_job = mode == "auto"
        self.set_steps("audio")

    def on_progress(self, data):
        stage, p, msg, title = data
        if title:
            self.p_title.configure(text=elide(title, 46))
        _name, a, b = STAGES.get(stage, ("", 0, 0))
        if self.auto_job:       # 듣기가 대부분의 시간
            a, b = {"audio": (0.0, 0.8), "asr": (0.8, 0.9), "translate": (0.9, 1.0)}.get(stage, (a, b))
        self.bar.set(a + (b - a) * p)
        self.set_steps(stage)
        el = int(time.time() - self.started_at)
        if stage == "asr" and msg and p > 0:
            if engine.DEVICE == "cpu":      # 그래픽카드 없이 받아쓰면 15배쯤 느림 → 까닭을 보여 줌
                self.note_cpu()
                self.set_progress_text(f"받아쓰기 {int(p * 100)}%  ·  {el}초  ·  CPU 로 받아쓰는 중 (느림)\n"
                                       f"{elide(engine.DEVICE_WHY, 70)}")
            else:
                self.set_progress_text(f"받아쓰기 {int(p * 100)}%  ·  {el}초\n「{elide(msg, 60)}」")
        elif stage == "translate" and msg and p > 0:
            self.set_progress_text(f"번역 {int(p * 100)}%  ·  {el}초{self.eta_text(p)}\n「{elide(msg, 60)}」")
        elif stage == "audio" and self.auto_job:
            self.set_progress_text(f"{msg}  ·  {el // 60}분 {el % 60}초\n최소화된 크롬 창에서 듣고 있어요. 다른 걸 하셔도 돼요.")
        elif stage == "audio" and self.local_job:
            self.set_progress_text(f"영상에서 소리를 꺼내는 중…  ·  {el}초")
        elif stage == "audio":
            self.set_progress_text(f"소리 받는 중… {int(p * 100)}%  ·  {el}초")
        elif msg:
            self.set_progress_text(f"{msg}  ·  {el}초")

    def eta_text(self, p):
        """번역 남은 시간 (번역이 시작된 뒤 속도로 어림). 처음 몇 %는 들쭉날쭉해서 안 보여 줌."""
        now = time.time()
        st = getattr(self, "_eta", None)
        if st is None or p < st[1]:         # 새 번역 시작
            self._eta = st = (now, p)
        t0, p0 = st
        if p - p0 < 0.05 or now - t0 < 3:
            return ""
        left = (now - t0) / (p - p0) * (1 - p)
        if left < 1:
            return ""
        return f"  ·  약 {int(left)}초 남음" if left < 60 else f"  ·  약 {int(left // 60) + 1}분 남음"

    def note_cpu(self):
        """CPU 로 돈다는 걸 errors.txt 에 한 번 남김 (친구 PC 에서 왜 느린지 알 수 있게)."""
        if getattr(self, "_cpu_noted", False):
            return
        self._cpu_noted = True
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(ERROR_LOG, "a", encoding="utf-8") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} 받아쓰기를 CPU 로 함 (느림)\n{engine.DEVICE_WHY}\n\n")
        except Exception:
            pass

    def on_done(self, job):
        vid = job.video_id or str(int(job.created))
        self.history = [h for h in self.history if h.get("id") != vid]
        self.history.insert(0, {
            "id": vid, "title": job.title, "url": job.url, "duration": job.duration,
            "video_path": job.video_path, "srt_path": job.srt_path,
            "translated": job.translated, "created": time.time(), "local": not job.url,
            "missing": sum(1 for l in job.lines if not (l.ko or "").strip()), "nlines": len(job.lines),
            "warn": job.warn,
        })
        save_json(HISTORY_PATH, self.history[:200])
        self.refresh_list()
        self.refresh_drive()
        el = int(time.time() - self.started_at)
        self.bar.set(1)
        self.set_steps("done")
        what = "한국어 자막" if job.translated else "원문 자막"
        left = f"\n다음 차례 {len(self.pending)}개 이어서 만들게요" if self.pending else ""
        if job.warn and any(l.ko for l in job.lines) and not job.translated:
            n = sum(1 for l in job.lines if not (l.ko or "").strip())
            self.set_progress_text(f"⚠ 자막은 만들었지만 번역이 중간에 멈췄어요 — 뒤쪽 {n}줄은 원문 그대로예요.\n"
                                   f"까닭: {job.warn}\n목록에서 [번역] 을 누르면 남은 줄만 이어서 번역해요.{left}", C["warn"])
        elif job.warn:
            self.set_progress_text(f"⚠ {what} 완성 ({len(job.lines)}줄) — {job.warn}\n"
                                   f"목록에서 [번역] 을 누르면 남은 줄만 다시 해요.{left}", C["warn"])
        else:
            self.set_progress_text(f"✔ {what} 완성 ({len(job.lines)}줄, {el}초 걸림){left}", C["ok"])
        if job.url and self.url.get().strip() == job.url:
            self.url.delete(0, "end")
        if self.cfg["auto_open"] and not self.pending:      # 여러 개면 다 끝난 뒤에 직접 고르게
            self.play(job.video_path)

    def on_auto_done(self, d):
        self.refresh_list()
        self.bar.set(1)
        self.set_steps("done")
        el = int(time.time() - self.started_at)
        what = "한국어 자막" if d["translated"] else "원문 자막"
        extra = f"\n({d['warn']})" if d.get("warn") else ""
        self.set_progress_text(f"✔ {what} 완성 ({d['lines']}줄, {el // 60}분 {el % 60}초 걸림)\n"
                               f"크롬에서 그 페이지를 열고 재생하면 자막이 나와요{extra}", C["ok"])
        self.url.delete(0, "end")
        if self.cfg["auto_open"]:
            try:
                if not open_in_chrome(d["url"]):
                    os.startfile(d["url"])
            except Exception:
                log_error("auto open")

    def on_translated(self, item):
        item["translated"] = True
        save_json(HISTORY_PATH, self.history)
        self.refresh_list()
        self.bar.set(1)
        self.set_steps("done")
        self.set_progress_text("✔ 한국어로 번역했어요", C["ok"])

    # ---------- 브라우저(크롬 확장) 작업 — 링크 작업 중이 아닐 때만 진행 칸에 보여 줌
    def on_web(self, d):
        if self.busy:
            return
        self.show_progress_card()
        self.cancel_btn.configure(state="disabled")
        self.set_steps(None)
        self.p_title.configure(text="🌐 " + elide(d.get("title") or "브라우저 영상", 44))
        p = d.get("p", 0)
        if d["stage"] == "listen":
            self.bar.set(0.6 * p)
            self.set_progress_text(f"크롬에서 미리 듣는 중… {int(p * 100)}%")
        elif d["stage"] == "asr":
            self.bar.set(0.6 + 0.3 * p)
            msg = d.get("msg") or ""
            self.set_progress_text(f"받아쓰기 {int(p * 100)}%" + (f"\n「{elide(msg, 60)}」" if msg and p > 0 else ""))
        elif d["stage"] == "translate":
            self.bar.set(0.9 + 0.1 * p)
            self.set_progress_text(d.get("msg") if p == 0 and d.get("msg") else f"번역 {int(p * 100)}%{self.eta_text(p)}")

    def on_web_done(self, d):
        self.refresh_list()
        if self.busy:
            return
        self.bar.set(1)
        what = "한국어 자막" if d.get("translated") else "원문 자막"
        self.set_progress_text(f"✔ 크롬 영상 {what} 완성 ({d.get('lines')}줄) — 크롬에서 재생하세요", C["ok"])

    def on_web_error(self, d):
        if not self.busy:
            self.set_progress_text("✖ " + d.get("msg", ""), C["bad"])

    def on_error(self, msg):
        if msg == "취소했어요." and self.pending:
            self.pending.clear()
            self.show_queue()
            msg += " (기다리던 차례도 모두 뺐어요)"
        self.set_progress_text("✖ " + msg, C["bad"])

    def on_finished(self, _):
        self.busy = False
        if getattr(self, "polishing", False):       # 취소해도 [되돌리기] 가 보이게
            self.polishing = False
            self.refresh_list()
        self.cancel = None
        self.go_btn.configure(text="자막 만들기")
        self.cancel_btn.configure(state="disabled")
        if self.pending:            # 앞 영상이 실패해도 다음 영상은 계속
            self.root.after(1500, self.next_file)

    # ---------- 최근 목록
    def refresh_list(self):
        for w in self.list.winfo_children():
            w.destroy()
        f = self.f
        web_items = load_web_items()
        web = getattr(self, "web", None)
        for h in web_items:             # 만들다 멈춘 자막(오류·앱 종료)이 영영 '번역 중' 으로 남지 않게 → [번역] 으로 이어서
            if h["partial"] and not (web and web.is_working(h["path"])):
                h["partial"] = False
        items = [h for h in self.history if os.path.exists(h.get("video_path", ""))] + web_items
        items.sort(key=lambda h: h.get("created", 0), reverse=True)
        sizes = {h["id"]: item_size(h) for h in items}
        total = sum(sizes.values())
        self.total_lbl.configure(text=(f"{len(items)}개 · {fmt_size(total)}" if total > 1024 * 1024 else f"{len(items)}개")
                                 if items else "")
        if not items:
            ctk.CTkLabel(self.list, text="아직 만든 자막이 없어요.\n영상 주소를 붙여 넣거나, 영상 파일을 이 창에 끌어다 놓아 보세요.",
                         font=f(12), text_color=C["sub"]).pack(pady=30)
            return
        for h in items[:50]:
            row = ctk.CTkFrame(self.list, fg_color="transparent")
            row.pack(fill="x", padx=4, pady=4)
            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(left, text=elide(h["title"], 30), font=f(12, True), text_color=C["fg"],
                         anchor="w").pack(fill="x")
            lang = "한국어" if h.get("translated") else "원문만"
            if not h.get("translated") and h.get("missing") and h.get("missing") < h.get("nlines", 10 ** 9):
                lang = f"번역 중간에 멈춤 ({h['missing']}줄 남음)"
            when = time.strftime("%m/%d %H:%M", time.localtime(h.get("created", 0)))
            bkw = dict(height=30, font=f(11), fg_color=C["btn"], hover_color=C["btn_h"])
            if h.get("web"):        # 크롬으로 만든 자막: 영상은 사이트에 있음 → 주소로 열기
                lang = "번역 중" if h.get("partial") else lang
                part_miss = h.get("translated") and not h.get("partial") and h.get("missing")
                if part_miss:
                    lang = f"한국어 ({h['missing']}줄은 원문)"
                site = re.sub(r"^https?://(www\.)?", "", h["url"]).split("/")[0] or "크롬"
                ctk.CTkLabel(left, text=f"{fmt_dur(h.get('duration'))} · 크롬 ({elide(site, 22)}) · {when} · {lang}",
                             font=f(11), text_color=C["sub"] if h.get("translated") and not part_miss else C["warn"],
                             anchor="w").pack(fill="x")
                ctk.CTkButton(row, text="삭제", width=44, height=30, font=f(11), fg_color=C["btn"],
                              hover_color="#5a2a2a", text_color="#f0a0a0",
                              command=lambda it=h: self.confirm_delete(it)).pack(side="right", padx=(4, 0))
                ctk.CTkButton(row, text="▶ 열기", width=64, command=lambda u=h["url"]: self.open_url(u),
                              state="normal" if h["url"] else "disabled", **bkw).pack(side="right", padx=(4, 0))
                if not h.get("partial") and h.get("translated"):
                    ctk.CTkButton(row, text="고치기", width=52, command=lambda it=h: self.open_editor(it),
                                  **bkw).pack(side="right", padx=(4, 0))
                    self.polish_button(row, h, bkw)
                if not h.get("partial") and h.get("missing"):     # 빠진 줄만 다시 번역
                    ctk.CTkButton(row, text="번역", width=48, fg_color=C["accent"], hover_color=C["accent_h"],
                                  height=30, font=f(11),
                                  command=lambda it=h: self.translate_web(it)).pack(side="right", padx=(4, 0))
                ctk.CTkFrame(self.list, fg_color=C["line"], height=1).pack(fill="x", padx=4)
                continue
            drive = os.path.splitdrive(h["video_path"])[0]
            where = f"내 영상 ({drive})" if h.get("local") else f"{fmt_size(sizes[h['id']])} ({drive})"
            ctk.CTkLabel(left, text=f"{fmt_dur(h.get('duration'))} · {where} · {when} · {lang}",
                         font=f(11), text_color=C["sub"] if h.get("translated") else C["warn"],
                         anchor="w").pack(fill="x")
            ctk.CTkButton(row, text="삭제", width=44, height=30, font=f(11), fg_color=C["btn"],
                          hover_color="#5a2a2a", text_color="#f0a0a0",
                          command=lambda it=h: self.confirm_delete(it)).pack(side="right", padx=(4, 0))
            ctk.CTkButton(row, text="▶ 보기", width=64, command=lambda p=h["video_path"]: self.play(p),
                          **bkw).pack(side="right", padx=(4, 0))
            ctk.CTkButton(row, text="폴더", width=48, command=lambda p=h["video_path"]: self.show_in_folder(p),
                          **bkw).pack(side="right", padx=(4, 0))
            if h.get("translated") and (JOBS_DIR / f"{h['id']}.json").exists():
                ctk.CTkButton(row, text="고치기", width=52, command=lambda it=h: self.open_editor(it),
                              **bkw).pack(side="right", padx=(4, 0))
                self.polish_button(row, h, bkw)
            if not h.get("translated"):
                ctk.CTkButton(row, text="번역", width=48, fg_color=C["accent"], hover_color=C["accent_h"],
                              height=30, font=f(11),
                              command=lambda it=h: self.translate_item(it)).pack(side="right", padx=(4, 0))
            ctk.CTkFrame(self.list, fg_color=C["line"], height=1).pack(fill="x", padx=4)

    def confirm_delete(self, item):
        """지우기 전에 한 번 묻는다. 영상·자막·받아쓴 기록을 바로 지움 (휴지통 안 거침 — 공간 확보가 목적)."""
        f = self.f
        if getattr(self, "del_win", None) and self.del_win.winfo_exists():
            self.del_win.destroy()
        w = self.del_win = ctk.CTkToplevel(self.root, fg_color=C["bg"])
        w.title("삭제")
        w.resizable(False, False)
        w.transient(self.root)
        x = self.root.winfo_rootx() + self.root.winfo_width() // 2 - 200
        y = self.root.winfo_rooty() + self.root.winfo_height() // 2 - 100
        w.geometry(f"400x200+{x}+{y}")
        ctk.CTkLabel(w, text="이 자막을 지울까요?" if item.get("local") or item.get("web") else "이 영상을 지울까요?", font=f(15, True), text_color=C["fg"], anchor="w").pack(
            fill="x", padx=20, pady=(18, 4))
        ctk.CTkLabel(w, text=elide(item["title"], 44), font=f(12), text_color=C["sub"], anchor="w").pack(
            fill="x", padx=20)
        text = ("만든 자막을 지워요. 그 페이지에서 자막이 더 안 나와요.\n영상은 사이트에 그대로 있어요." if item.get("web") else
                "만든 자막 파일만 지워요.\n원래 영상은 그대로 남아요." if item.get("local") else
                f"영상과 자막({fmt_size(item_size(item))})이 바로 지워져요.\n휴지통으로 가지 않아서 되돌릴 수 없어요.")
        msg = ctk.CTkLabel(w, text=text,
                           font=f(12), text_color=C["warn"], anchor="w", justify="left")
        msg.pack(fill="x", padx=20, pady=(10, 0))

        def do():
            left = self.delete_item(item)
            if left:
                msg.configure(text="재생 중이라 못 지운 파일이 있어요.\n플레이어를 닫고 다시 눌러 주세요.", text_color=C["bad"])
            else:
                w.destroy()

        brow = ctk.CTkFrame(w, fg_color="transparent")
        brow.pack(fill="x", padx=20, pady=16, side="bottom")
        ctk.CTkButton(brow, text="삭제", width=90, height=34, font=f(13, True), fg_color="#b94a4a",
                      hover_color="#9c3c3c", command=do).pack(side="right")
        ctk.CTkButton(brow, text="취소", width=80, height=34, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=w.destroy).pack(side="right", padx=8)
        w.after(150, lambda: (w.lift(), w.focus_force()))

    def delete_item(self, item):
        """파일을 지우고 목록에서 뺀다. 못 지운 파일 수를 돌려준다 (재생 중이면 잠겨 있음)."""
        left = 0
        for p in item_files(item):
            try:
                os.remove(p)
            except OSError:
                left += 1
        if not left:
            try:
                (POLISH_DIR / f"{item['id']}.json").unlink(missing_ok=True)
            except OSError:
                pass
        if not left and not item.get("web"):
            try:
                (JOBS_DIR / f"{item['id']}.json").unlink(missing_ok=True)
            except OSError:
                pass
            self.history = [h for h in self.history if h.get("id") != item.get("id")]
            save_json(HISTORY_PATH, self.history)
        self.refresh_list()
        self.refresh_drive()        # 남은 용량 다시
        return left

    def translate_web(self, item):
        if self.busy:
            return
        self.local_job = self.auto_job = False
        self.run_worker(lambda cancel: self.work_translate_web(item, cancel), elide(item["title"], 46))

    def work_translate_web(self, item, cancel):
        """크롬으로 만든 자막에서 한국어가 빠진 줄만 다시 번역해 같은 파일에 저장."""
        tr = self.translator()
        if tr is None:
            raise RuntimeError("번역 방법이 설정돼 있지 않아요. ⚙ 설정에서 골라 주세요.")
        with open(item["path"], encoding="utf-8") as fh:
            d = json.load(fh)
        lines = [engine.Line(l["s"], l["e"], l["ja"], l.get("ko", "")) for l in d["lines"]]

        def prog(stage, p, msg):
            self.q.put(("progress", (stage, p, msg, item["title"])))
        ok = False
        try:
            tr.translate(lines, prog, cancel, only_missing=True)
            ok = True
        finally:                                              # 또 멈춰도 이번에 번역한 만큼은 남긴다
            d["lines"] = [{"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in lines]
            d["partial"], d["note"] = False, ""
            if ok:
                d["translated"], d["warn"] = True, ""
            engine.save_json_file(item["path"], d)
        self.q.put(("web_translated", {"left": getattr(tr, "failed", 0), "reasons": getattr(tr, "fail_reasons", {})}))

    def on_web_translated(self, d):
        self.refresh_list()
        self.bar.set(1)
        self.set_steps("done")
        if not d["left"]:
            self.set_progress_text("✔ 빠진 줄을 모두 한국어로 채웠어요. 페이지를 새로 고침하면 반영돼요.", C["ok"])
        else:
            self.set_progress_text(f"{d['left']}줄은 아직 번역이 안 됐어요. 잠시 뒤 [번역] 을 다시 눌러 주세요.", C["warn"])

    # ---------- 대사 다듬기 (앞뒤 대사를 읽고 상황에 안 맞는 줄만 고침)
    def read_subs(self, item):
        """목록 한 줄의 자막 → (줄들, 저장 함수)."""
        if not item.get("web"):
            def save(lines):
                save_lines(item["id"], lines)
                engine.write_srt(item["srt_path"], lines, self.cfg["srt_mode"])
            return read_lines(item["id"]), save
        with open(item["path"], encoding="utf-8") as fh:
            d = json.load(fh)

        def save(lines):
            d["lines"] = [{"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in lines]
            engine.save_json_file(item["path"], d)
        return [engine.Line(l["s"], l["e"], l["ja"], l.get("ko", "")) for l in d["lines"]], save

    def polish_button(self, row, item, bkw):
        done = (POLISH_DIR / f"{item['id']}.json").exists()
        ctk.CTkButton(row, text="되돌리기" if done else "다듬기", width=60 if done else 52,
                      command=lambda: self.undo_polish(item) if done else self.polish_item(item),
                      **bkw).pack(side="right", padx=(4, 0))

    def polish_ready(self):
        """지금 해도 되면 True. 아니면 까닭을 진행 칸에 보여 준다."""
        if self.busy:
            return False
        msg = ""
        if getattr(self, "edit_win", None) and self.edit_win.exists():
            msg = "고치기 창을 닫고 다시 눌러 주세요."
        elif getattr(self, "web", None) and not self.web.is_idle():
            msg = "크롬 자막을 만드는 중이에요. 끝난 뒤에 눌러 주세요."
        if msg:
            self.show_progress_card()
            self.p_title.configure(text="대사 다듬기")
            self.set_progress_text(msg, C["warn"])
        return not msg

    def polish_item(self, item):
        if not self.polish_ready():
            return
        import polish
        from tkinter import messagebox
        if not polish.installed() and not messagebox.askokcancel(
                "대사 다듬기", "처음 한 번만 다듬기 모델(6.4GB)을 받아요.\n"
                "다듬는 동안 그래픽카드를 거의 다 쓰니 게임은 꺼 주세요.\n\n받을까요?", parent=self.root):
            return
        self.local_job = self.auto_job = False
        self.polishing = True
        self.run_worker(lambda cancel: self.work_polish(item, cancel), elide(item["title"], 46))

    def work_polish(self, item, cancel):
        import polish
        lines, _ = self.read_subs(item)
        changes, n = [], 0
        try:
            polish.run(lines, lambda p, msg: self.q.put(("polish", (p, msg))), cancel, changes)
        finally:                        # 취소하거나 멈춰도 고친 데까지는 남긴다
            if changes and (os.path.exists(item["path"]) if item.get("web") else (JOBS_DIR / f"{item['id']}.json").exists()):
                now, save = self.read_subs(item)        # 그새 바뀌었을 수 있으니 다시 읽어서 고친 줄만 넣음
                POLISH_DIR.mkdir(parents=True, exist_ok=True)
                engine.save_json_file(POLISH_DIR / f"{item['id']}.json", changes)       # 되돌릴 기록부터
                n = polish.apply(now, changes)
                save(now)
        self.q.put(("polished", n))

    def undo_polish(self, item):
        if not self.polish_ready():
            return
        import polish
        path = POLISH_DIR / f"{item['id']}.json"
        try:
            lines, save = self.read_subs(item)
            n = polish.apply(lines, load_json(path, []), undo=True)
            save(lines)
            path.unlink(missing_ok=True)
        except (OSError, ValueError):
            log_error("undo_polish")
            n = -1
        self.show_progress_card()
        self.p_title.configure(text=elide(item["title"], 46))
        if n < 0:
            self.set_progress_text("✖ 되돌리지 못했어요. 잠시 뒤 다시 눌러 주세요.", C["bad"])
        else:
            self.set_progress_text(f"✔ 다듬기 전으로 되돌렸어요 ({n}줄)", C["ok"])
        self.refresh_list()

    def on_polish(self, data):
        p, msg = data
        self.bar.set(p)
        el = int(time.time() - self.started_at)
        if p <= 0:
            self._eta = None            # 모델 받기·준비 시간은 남은 시간 계산에서 뺌
            self.set_progress_text(f"{msg}  ·  {el}초")
        else:
            self.set_progress_text(f"다듬기 {int(p * 100)}%  ·  {el}초{self.eta_text(p)}"
                                   + (f"\n「{elide(msg, 60)}」" if msg else ""))

    def on_polished(self, n):
        self.bar.set(1)
        self.set_progress_text(f"✔ 상황에 안 맞던 {n}줄을 고쳤어요. 크롬 페이지는 새로 고침하면 바뀌어요.\n"
                               "마음에 안 들면 목록에서 [되돌리기] 를 누르세요." if n
                               else "✔ 다 읽어 봤는데 고칠 줄이 없었어요.", C["ok"])

    def open_glossary(self):
        import editor
        if getattr(self, "gloss_win", None) and self.gloss_win.exists():
            self.gloss_win.win.lift()
            return
        def on_term(ja, ko):        # 고치기 창이 열려 있으면 그 이름이 나온 줄을 바로 다시 번역
            ed = getattr(self, "edit_win", None)
            return ed.apply_term(ja, ko) if ed is not None and ed.exists() else 0
        self.gloss_win = editor.GlossaryWindow(self.root, C, FONT, on_term)

    def open_editor(self, item):
        """자막 고치기: 고친 줄은 자막 파일에 바로 쓰고 번역 기억에 남긴다."""
        import editor
        if self.busy and getattr(self, "polishing", False):     # 고치기 창이 다듬은 줄을 옛 번역으로 덮어쓰지 않게
            self.set_progress_text("다듬기가 끝난 뒤에 고치기를 눌러 주세요.", C["warn"])
            return
        if getattr(self, "edit_win", None) and self.edit_win.exists():
            self.edit_win.win.destroy()
        if item.get("web"):
            with open(item["path"], encoding="utf-8") as fh:
                d = json.load(fh)
            lines = [engine.Line(l["s"], l["e"], l["ja"], l.get("ko", "")) for l in d["lines"]]

            def save(lines):
                with open(item["path"], encoding="utf-8") as fh:
                    d = json.load(fh)
                d["lines"] = [{"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in lines]
                engine.save_json_file(item["path"], d, wait=1.0)
                self.refresh_list()
        else:
            lines = read_lines(item["id"])

            def save(lines):
                save_lines(item["id"], lines)
                engine.write_srt(item["srt_path"], lines, self.cfg["srt_mode"])
        if not lines:
            return
        self.edit_win = editor.EditorWindow(self.root, C, FONT, item.get("title", ""), lines, save,
                                            self.open_glossary)

    def translate_item(self, item):
        if self.busy:
            return
        self.run_worker(lambda cancel: self.work_translate(item, cancel), elide(item["title"], 46))

    def play(self, path):
        try:
            os.startfile(path)      # mp4 기본 앱(팟플레이어)이 같은 이름 .srt 를 같이 연다
        except Exception:
            log_error("play")

    def open_url(self, url):
        """크롬으로 만든 자막의 영상 페이지 열기 (열면 확장 프로그램이 자막을 띄움)."""
        try:
            if not open_in_chrome(url):
                os.startfile(url)
        except Exception:
            log_error("open url")

    def show_in_folder(self, path):
        import subprocess
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        except Exception:
            log_error("folder")

    # ---------- 설정
    def open_settings(self):
        if getattr(self, "set_win", None) and self.set_win.winfo_exists():
            self.set_win.focus()
            return
        f = self.f
        w = self.set_win = ctk.CTkToplevel(self.root, fg_color=C["bg"])
        w.title("설정")
        w.geometry("560x500")
        w.transient(self.root)
        w.after(100, w.focus)

        def section(text):
            ctk.CTkLabel(w, text=text, font=f(13, True), text_color=C["fg"], anchor="w").pack(
                fill="x", padx=20, pady=(16, 4))

        section("번역")
        ctk.CTkLabel(w, text="이 컴퓨터 그래픽카드로 번역해요 (Hy-MT3 7B · 무료 · 한도 없음 · 인터넷 필요 없음).\n"
                             "처음 번역할 때 한 번 약 6GB 를 받아요. 미리 받아 두려면 [미리 받기] 를 누르세요.",
                     font=f(11), text_color=C["sub"], anchor="w", justify="left").pack(fill="x", padx=22)
        krow = ctk.CTkFrame(w, fg_color="transparent")
        krow.pack(fill="x", padx=20, pady=(6, 0))
        key_status = ctk.CTkLabel(krow, text="", font=f(11), text_color=C["sub"], anchor="w", justify="left")

        def check_local():
            key_status.configure(text="확인 중…", text_color=C["sub"])
            check_btn.configure(state="disabled")

            def run():
                import local_mt

                def prog(_st, _p, m):
                    try:                    # 창을 닫아도 받기는 계속 (다 받아 두면 다음 번역이 바로 시작)
                        w.after(0, lambda: w.winfo_exists() and key_status.configure(text=m, text_color=C["sub"]))
                    except Exception:       # noqa: BLE001
                        pass
                try:
                    msg = (f"✔ 돼요. {local_mt.LocalTranslator().check(prog)}", C["ok"])
                except Exception as e:      # noqa: BLE001
                    msg = (f"✖ {e}", C["bad"])

                def done():
                    if w.winfo_exists():
                        key_status.configure(text=msg[0], text_color=msg[1])
                        check_btn.configure(state="normal")
                try:
                    w.after(0, done)
                except Exception:       # noqa: BLE001 — 창을 이미 닫음
                    pass
            threading.Thread(target=run, daemon=True).start()

        import local_mt
        check_btn = ctk.CTkButton(krow, text="시험 번역" if local_mt.installed() else "미리 받기", width=80, height=30,
                                  font=f(12), fg_color=C["btn"], hover_color=C["btn_h"], command=check_local)
        check_btn.pack(side="left")
        key_status.pack(side="left", fill="x", expand=True, padx=(10, 0))
        if local_mt.installed():
            key_status.configure(text="✔ 번역 모델 받아 둠")

        section("저장 폴더")
        drow = ctk.CTkFrame(w, fg_color="transparent")
        drow.pack(fill="x", padx=20)
        dir_lbl = ctk.CTkLabel(drow, text=self.cfg["out_dir"], font=f(12), text_color=C["fg"], anchor="w")
        dir_lbl.pack(side="left", fill="x", expand=True)
        out_dir = {"v": self.cfg["out_dir"]}

        def pick_dir():
            d = filedialog.askdirectory(parent=w, initialdir=out_dir["v"])
            if d:
                out_dir["v"] = os.path.normpath(d)
                dir_lbl.configure(text=out_dir["v"])
        ctk.CTkButton(drow, text="바꾸기", width=60, height=30, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=pick_dir).pack(side="right")

        section("자막 모양")
        mode = ctk.StringVar(value=self.cfg["srt_mode"])
        for val, text in (("ko", "한국어만"), ("both", "한국어 + 아래에 작게 일본어 원문")):
            ctk.CTkRadioButton(w, text=text, variable=mode, value=val, font=f(12),
                               fg_color=C["accent"]).pack(anchor="w", padx=24, pady=3)

        section("기타")
        auto = ctk.BooleanVar(value=self.cfg["auto_open"])
        ctk.CTkCheckBox(w, text="다 만들면 바로 재생", variable=auto, font=f(12),
                        fg_color=C["accent"]).pack(anchor="w", padx=24, pady=3)

        def save():
            self.cfg.update(out_dir=out_dir["v"], srt_mode=mode.get(),
                            auto_open=bool(auto.get()))
            save_json(CONFIG_PATH, self.cfg)
            self.refresh_drive()
            self.refresh_list()
            w.destroy()

        brow = ctk.CTkFrame(w, fg_color="transparent")
        brow.pack(fill="x", padx=20, pady=20, side="bottom")
        ctk.CTkButton(brow, text="저장", width=100, height=36, font=f(13, True), fg_color=C["accent"],
                      hover_color=C["accent_h"], command=save).pack(side="right")
        ctk.CTkButton(brow, text="닫기", width=80, height=36, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=w.destroy).pack(side="right", padx=8)

    # ---------- 자동 업데이트 (설치.bat 이 이 폴더를 GitHub 와 연결해 둔 경우)
    UPDATE_EVERY = 2 * 60 * 1000          # 2분마다 (GitHub 에 올리면 곧 받음. 번호만 물어봐서 가벼움)

    def check_update(self):
        import updater

        def work():
            files = updater.check_and_update()
            if files:
                self.q.put(("updated", files))
        threading.Thread(target=work, daemon=True).start()
        self.root.after(self.UPDATE_EVERY, self.check_update)

    def on_updated(self, files):
        self.update_ready = True
        self.restart_when_idle()

    def restart_when_idle(self):
        """새 버전 파일은 이미 받아 둠 → 하던 일이 끝나면 다시 켠다."""
        if self.busy or not self.web.is_idle():
            self.root.after(30000, self.restart_when_idle)
            return
        import subprocess
        os.environ["JPSUB_RESTART"] = "min" if self.root.state() == "iconic" else "1"
        self.web.stop()
        exe = sys.executable
        if os.path.basename(exe).lower() == "python.exe":
            exe = os.path.join(os.path.dirname(exe), "pythonw.exe")
        subprocess.Popen([exe, os.path.abspath(__file__)], cwd=os.path.dirname(os.path.abspath(__file__)))
        self.root.destroy()
        os._exit(0)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
