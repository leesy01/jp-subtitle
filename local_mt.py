"""내 컴퓨터로 번역 (무료, 한도 없음): Tencent Hy-MT3 7B 번역 모델을 llama.cpp 로 이 컴퓨터 그래픽카드에서 돌린다.

- 처음 쓸 때 번역 프로그램(llama.cpp, 약 0.8GB)과 모델(약 5.1GB)을 %LOCALAPPDATA%\\JPSubtitle\\local-mt 에 받는다.
- 번역할 때만 번역 서버를 띄우고, 끝나면 끈다 (그래픽카드 메모리를 받아쓰기·게임에 돌려줌).
- 한 줄씩 번역한다 (2026-12-21 비교: 앞 줄을 맥락으로 줘도 나아지지 않음). 4줄을 동시에.
2026-12-21 비교 (같은 493줄 블라인드 채점): Claude 4.43 · Hy-MT3 7B 4.28 · 1줄 0.16초 (2시간 영상 3~4분).
"""
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import engine
from engine import Cancelled, TranslateError

HOME = Path(os.environ.get("JPSUB_LOCALMT_DIR") or
            Path(os.environ.get("LOCALAPPDATA", Path.home())) / "JPSubtitle" / "local-mt")
LLAMA_DIR = HOME / "llama"
SERVER = LLAMA_DIR / "llama-server.exe"
MODEL = HOME / "Hy-MT3-7B-Q4_K_M.gguf"
LLAMA_TAG = "b13559"
DOWNLOADS = [   # (주소, 크기, 풀 곳 — None 이면 모델 파일)
    (f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}/llama-{LLAMA_TAG}-bin-win-cuda-12.4-x64.zip",
     407620643, LLAMA_DIR),
    (f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}/cudart-llama-bin-win-cuda-12.4-x64.zip",
     391443627, LLAMA_DIR),
    ("https://huggingface.co/tencent/Hy-MT3-7B-GGUF/resolve/main/Hy-MT3-7B-Q4_K_M.gguf", 5145531232, None),
]
TOTAL_BYTES = sum(d[1] for d in DOWNLOADS)
PROMPT = ("Translate the following text into Korean. Note that you should only output the translated result "
          "without any additional explanation:{text}")
TERMS_PROMPT = "Reference the following translations:{pairs}"
SAMPLING = {"temperature": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05}   # 모델 안내 그대로
PARALLEL = 4
_LOCK = threading.Lock()          # 번역 서버는 한 번에 하나 (링크 작업과 크롬 작업이 겹쳐도 그래픽카드 메모리 한 벌)


def installed():
    return SERVER.exists() and MODEL.exists() and MODEL.stat().st_size == DOWNLOADS[2][1]


def _download(url, dest, size, done_before, progress, cancel):
    """.part 에 받는다. 끊겼다가 다시 하면 받은 데까지 이어서 (Range)."""
    part = dest.with_name(dest.name + ".part")
    got = part.stat().st_size if part.exists() else 0
    if got > size:
        part.unlink()
        got = 0
    for attempt in range(4):        # 중간에 끊기면 잠깐 쉬고 이어서
        if got < size:
            req = urllib.request.Request(url, headers={"User-Agent": "jp-subtitle", "Range": f"bytes={got}-"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    if got and r.status != 206:     # 이어받기를 안 해 주면 처음부터
                        got = 0
                    with open(part, "ab" if got else "wb") as f:
                        while True:
                            if cancel is not None and cancel.is_set():
                                raise Cancelled()
                            buf = r.read(1 << 20)
                            if not buf:
                                break
                            f.write(buf)
                            got += len(buf)
                            if progress:
                                p = (done_before + got) / TOTAL_BYTES
                                progress("translate", 0.0,
                                         f"번역 모델 처음 받는 중… {p * 100:.0f}% "
                                         f"({(done_before + got) / 1e9:.1f} / {TOTAL_BYTES / 1e9:.1f}GB, 한 번만)")
            except (OSError, ValueError):
                if attempt == 3:
                    raise
                time.sleep(3 * (attempt + 1))
                continue
        if got == size:
            break
        if got > size:
            part.unlink(missing_ok=True)
            got = 0
    if got != size:
        raise TranslateError("번역 모델을 다 받지 못했어요. 인터넷을 확인하고 다시 해 주세요 (받은 데까지는 남아 있어요).",
                             retry=True)
    os.replace(part, dest)


def install(progress=None, cancel=None):
    """없으면 받는다. 이미 있는 건 건너뜀 (중간에 끊겨도 다음에 이어서)."""
    HOME.mkdir(parents=True, exist_ok=True)
    done = 0
    try:
        for url, size, unzip_to in DOWNLOADS:
            if unzip_to is None:
                if not (MODEL.exists() and MODEL.stat().st_size == size):
                    _download(url, MODEL, size, done, progress, cancel)
            else:
                mark = unzip_to / (Path(url).name + ".ok")
                if not mark.exists():
                    z = HOME / Path(url).name
                    _download(url, z, size, done, progress, cancel)
                    unzip_to.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(z) as zf:
                        zf.extractall(unzip_to)
                    z.unlink(missing_ok=True)
                    mark.write_text("ok")
            done += size
    except (TranslateError, Cancelled):
        raise
    except OSError as e:
        raise TranslateError(f"번역 모델을 받지 못했어요 ({e}). 인터넷과 디스크 공간(약 6GB)을 확인해 주세요.",
                             retry=True) from None


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    """llama-server 를 잠깐 띄운다. with 블록이 끝나면 끈다."""

    def __init__(self):
        self.port = _free_port()
        self.proc = self.log = None

    def __enter__(self):
        self.log = log = open(HOME / "server.log", "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            [str(SERVER), "-m", str(MODEL), "--host", "127.0.0.1", "--port", str(self.port),
             "-c", str(2048 * PARALLEL), "-np", str(PARALLEL), "--jinja", "--no-webui"],
            stdout=log, stderr=subprocess.STDOUT, cwd=str(LLAMA_DIR), creationflags=engine.CREATE_NO_WINDOW)
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                raise TranslateError("내 컴퓨터 번역 프로그램이 켜지지 않았어요. 그래픽카드 메모리가 부족할 수 있어요 "
                                     "(게임을 끄고 다시 해 보세요).", retry=True)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if r.status == 200:
                        return self
            except Exception:       # noqa: BLE001 — 아직 불러오는 중
                pass
            if time.time() - t0 > 300:
                self.__exit__()
                raise TranslateError("내 컴퓨터 번역 프로그램이 너무 오래 켜지지 않아요.", retry=True)
            time.sleep(0.5)

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if getattr(self, "log", None):
            self.log.close()

    def ask(self, content):
        body = {"messages": [{"role": "user", "content": content}], "max_tokens": 256, **SAMPLING}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/chat/completions",
                                     json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.load(r)
        return (d["choices"][0]["message"].get("content") or "").strip()


def _clean(text):
    """첫 줄만 (가끔 설명을 덧붙이거나 줄을 바꿔 둘을 냄)."""
    for ln in text.splitlines():
        if ln.strip():
            return ln.strip()
    return ""


class LocalTranslator:
    """engine 의 번역기와 같은 모양: translate(lines, progress, cancel, only_missing), failed, fail_reasons."""
    name = "내 컴퓨터(Hy-MT3)"

    def __init__(self, title=""):
        self.title = title
        self.failed, self.fail_reasons = 0, {}

    def check(self, progress=None):
        """받기(없으면) + 한 줄 시험 번역. 모델 표시 이름을 돌려준다."""
        with _LOCK:
            install(progress)
            with _Server() as srv:
                out = _clean(srv.ask(PROMPT.format(text="こんにちは。今日はよろしくお願いします。")))
        if not out:
            raise TranslateError("시험 번역이 비어 있어요.")
        return f"Hy-MT3 7B · 시험 번역: {out}"

    def _content(self, text, mem):
        if mem is not None:     # 용어집 이름이 이 줄에 있으면 같이 알려 줌 (사용자가 정한 것 먼저)
            try:
                terms, _fixes = mem.hints(text)
                pairs = [f"{a} translates to {b}" for a, b, _user in terms if a in text][:10]
            except Exception:       # noqa: BLE001
                pairs = []
            if pairs:
                return TERMS_PROMPT.format(pairs="\n".join(pairs)) + "\n\n" + PROMPT.format(text=text)
        return PROMPT.format(text=text)

    def translate(self, lines, progress=None, cancel=None, only_missing=False):
        self.failed, self.fail_reasons = 0, {}
        todo = [j for j, l in enumerate(lines) if not only_missing or not (l.ko or "").strip()]
        if not todo:
            return
        mem = engine.memory()
        if mem is not None:         # [고치기]에서 고친 줄과 똑같은 줄은 고친 대로
            with mem.lock:
                fixed = {x["ja"]: x["ko"] for x in mem.fixes}
            for j in list(todo):
                ko = fixed.get(lines[j].ja.strip())
                if ko:
                    lines[j].ko = ko
                    todo.remove(j)
            if not todo:
                return
        with _LOCK:
            install(progress, cancel)
            if progress:
                progress("translate", 0.0, "내 컴퓨터 번역 준비 중… (모델 불러오는 중)")
            with _Server() as srv:
                done = [0]
                lock = threading.Lock()
                stop = threading.Event()

                def one(j):
                    if stop.is_set() or (cancel is not None and cancel.is_set()):
                        return
                    text = lines[j].ja
                    out = ""
                    for attempt in range(2):
                        try:
                            out = _clean(srv.ask(self._content(text, mem)))
                            break
                        except Exception:       # noqa: BLE001
                            if srv.proc.poll() is not None:
                                stop.set()
                                return
                            time.sleep(1)
                    if out:
                        lines[j].ko = out
                    with lock:
                        done[0] += 1
                        n = done[0]
                    if progress and (n % 4 == 0 or n == len(todo)):
                        progress("translate", n / len(todo), out)

                with ThreadPoolExecutor(PARALLEL) as ex:
                    list(ex.map(one, todo))
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                if stop.is_set():
                    left = sum(1 for j in todo if not (lines[j].ko or "").strip())
                    raise TranslateError(f"내 컴퓨터 번역 프로그램이 도중에 멈췄어요 ({left}줄 남음). "
                                         "그래픽카드 메모리가 부족했을 수 있어요.", retry=True)
        left = sum(1 for j in todo if not (lines[j].ko or "").strip())
        if left:
            self.failed = left
            self.fail_reasons = {"missing": left}
