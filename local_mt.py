"""내 컴퓨터로 번역 (무료, 한도 없음): Tencent Hy-MT3 7B 번역 모델을 llama.cpp 로 이 컴퓨터 그래픽카드에서 돌린다.

- 처음 쓸 때 번역 프로그램(llama.cpp, 약 0.8GB)과 모델(약 5.1GB)을 %LOCALAPPDATA%\\JPSubtitle\\local-mt 에 받는다.
- 번역할 때만 번역 서버를 띄우고, 다 쓰고 90초 동안 안 쓰면 끈다 (그래픽카드 메모리를 받아쓰기·게임에 돌려줌).
  앱이 꺼지면 Windows 작업 개체로 같이 꺼진다.
- 한 줄씩 번역한다 (2026-12-21 비교: 앞 줄을 맥락으로 줘도 나아지지 않음). 16줄을 동시에.
2026-12-21 비교 (같은 493줄 블라인드 채점): Claude 4.43 · Hy-MT3 7B 4.28 · 1줄 0.08~0.1초 (2시간 영상 2~3분).
"""
import json
import os
import re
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
# 원문은 존댓말인데 반말로 나온 줄만 이걸로 다시 (2026-12-23: 그냥 다시 뽑으면 3/18, 이 지시로는 18/18 고쳐짐)
POLITE_PROMPT = ("Translate the following text into Korean. Use plain polite speech (해요체 or 합니다체){me}, without adding "
                 "the honorific -시-. Note that you should only output the translated result without any additional "
                 "explanation:{text}")
TERMS_PROMPT = "Reference the following translations:{pairs}"
SAMPLING = {"temperature": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05}   # 모델 안내 그대로
# 동시에 16줄. 전체 문맥(16×512=8192)은 예전(4×2048)과 같게 — 더 키우면 8GB 그래픽카드에 다 안 들어가
# 모델 일부가 CPU 로 넘어가 오히려 느려짐 (2026-12-21 3060 Ti: 4줄 68~85초 → 16줄 40~48초 / 493줄, 12288 이면 97~122초)
PARALLEL = 16
CTX_PER_SLOT = 512
# 그래픽카드에 올린 모델을 램에도 한 벌 더 쥐고 있지 않게 (기본값 mmap), 프롬프트 캐시도 끔 (기본 최대 8GB, 한 줄씩 번역이라 쓸모없음)
# → 램 6.5GB → 1.2GB, 속도 같음. 게임을 켜 두면 남은 램이 0.1GB 아래까지 떨어졌었다
EXTRA_ARGS = ["--load-mode", "none", "--cache-ram", "0"]
_LOCK = threading.Lock()          # 받기·번역 서버 켜기는 한 번에 하나 (링크 작업과 크롬 작업이 겹쳐도 서버는 한 벌을 같이 씀)


def installed():
    return SERVER.exists() and MODEL.exists() and MODEL.stat().st_size == DOWNLOADS[2][1]


def _download(url, dest, size, done_before, progress, cancel, total=TOTAL_BYTES, what="번역 모델"):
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
                                p = (done_before + got) / total
                                progress("translate", 0.0,
                                         f"{what} 처음 받는 중… {p * 100:.0f}% "
                                         f"({(done_before + got) / 1e9:.1f} / {total / 1e9:.1f}GB, 한 번만)")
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
        raise TranslateError(f"{what}을 다 받지 못했어요. 인터넷을 확인하고 다시 해 주세요 (받은 데까지는 남아 있어요).",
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


def _kill_with_us(proc):
    """앱이 어떻게 꺼지든(업데이트 뒤 os._exit 포함) 번역 프로그램도 같이 꺼지게 Windows 작업 개체에 묶는다."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.OpenProcess.restype = wintypes.HANDLE

        class _Limit(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _Io(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Limit), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]
        job = k32.CreateJobObjectW(None, None)
        info = _Ext()
        info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        h = k32.OpenProcess(0x0101, False, proc.pid)        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        k32.AssignProcessToJobObject(job, h)
        k32.CloseHandle(h)
        return job              # 핸들을 닫지 않고 쥐고 있음 → 우리 프로세스가 끝나면 Windows 가 닫으며 같이 끔
    except Exception:           # noqa: BLE001 — 안 돼도 번역은 됨 (끌 때 직접 끔)
        return None


class _Server:
    """llama-server 하나."""

    def __init__(self, model=MODEL, ctx=CTX_PER_SLOT * PARALLEL, parallel=PARALLEL):
        self.model, self.ctx, self.parallel = model, ctx, parallel
        self.port = _free_port()
        self.proc = self.log = self.job = None

    def start(self):
        self.log = log = open(HOME / "server.log", "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            [str(SERVER), "-m", str(self.model), "--host", "127.0.0.1", "--port", str(self.port),
             "-c", str(self.ctx), "-np", str(self.parallel), "--jinja", "--no-webui", *EXTRA_ARGS],
            stdout=log, stderr=subprocess.STDOUT, cwd=str(LLAMA_DIR), creationflags=engine.CREATE_NO_WINDOW)
        self.job = _kill_with_us(self.proc)
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                self.stop()
                raise TranslateError("내 컴퓨터 번역 프로그램이 켜지지 않았어요. 그래픽카드 메모리가 부족할 수 있어요 "
                                     "(게임을 끄고 다시 해 보세요).", retry=True)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if r.status == 200:
                        return self
            except Exception:       # noqa: BLE001 — 아직 불러오는 중
                pass
            if time.time() - t0 > 300:
                self.stop()
                raise TranslateError("내 컴퓨터 번역 프로그램이 너무 오래 켜지지 않아요.", retry=True)
            time.sleep(0.5)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.log:
            self.log.close()
            self.log = None
        if self.job:
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(self.job)
            except Exception:       # noqa: BLE001
                pass
            self.job = None

    def ask(self, content, max_tokens=160, **sampling):
        body = {"messages": [{"role": "user", "content": content}], "max_tokens": max_tokens, **SAMPLING, **sampling}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/chat/completions",
                                     json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.load(r)
        return (d["choices"][0]["message"].get("content") or "").strip()


IDLE_SECS = 90          # 다 쓰고 이만큼 아무도 안 쓰면 끈다 (연달아 번역·다시 번역할 때 모델을 다시 안 불러오게)
_pool = {"srv": None, "users": 0, "timer": None}
_POOL_LOCK = threading.Lock()


class _Use:
    """with _Use(progress) as srv: — 켜져 있으면 그대로 쓰고, 없으면 켠다. 끝나면 IDLE_SECS 뒤에 끔."""

    def __init__(self, progress=None, cancel=None):
        self.progress, self.cancel = progress, cancel

    def __enter__(self):
        with _LOCK:                 # 받기·켜기는 한 번에 하나
            install(self.progress, self.cancel)
            with _POOL_LOCK:
                if _pool["timer"]:
                    _pool["timer"].cancel()
                    _pool["timer"] = None
                srv = _pool["srv"]
                if srv is not None and not srv.alive():
                    srv.stop()
                    srv = _pool["srv"] = None
                if srv is not None:
                    _pool["users"] += 1     # 같은 잠금 안에서 '쓰는 중' 표시 (그새 받아쓰기가 끄지 못하게)
            if srv is None:
                if self.progress:
                    self.progress("translate", 0.0, "내 컴퓨터 번역 준비 중… (모델 불러오는 중)")
                srv = _Server().start()
                with _POOL_LOCK:
                    _pool["srv"] = srv
                    _pool["users"] += 1
        self.srv = srv
        return srv

    def __exit__(self, *exc):
        with _POOL_LOCK:
            _pool["users"] -= 1
            if _pool["users"] <= 0 and _pool["srv"] is not None:
                t = _pool["timer"] = threading.Timer(IDLE_SECS, shutdown)
                t.daemon = True
                t.start()


def shutdown():
    """번역 프로그램을 끈다 (쓰는 중이면 그대로 둠)."""
    with _POOL_LOCK:
        if _pool["users"] > 0:
            return
        if _pool["timer"]:
            _pool["timer"].cancel()
        srv, _pool["srv"], _pool["timer"] = _pool["srv"], None, None
    if srv is not None:
        srv.stop()


def running():
    return _pool["srv"] is not None and _pool["srv"].alive()


_LEFT = re.compile(r"[ぁ-ゖァ-ヺ一-鿿]")


def _left(out):
    """번역에 남은 일본어·한자 글자 수 ('생각합니다의で', '위치づけ되게' 처럼 섞여 나올 때가 있음)."""
    return len(_LEFT.findall(out))


_END = re.compile(r"[\s、。．，,.!?！？…~〜～ー♪「」『』()（）\"'”“]+$")
_JA_POLITE = re.compile(r"(です|ます|ました|ません|でした|ましょう|ください|下さい)"
                        r"(か|ね|よ|な|けど|けれど|けども|けれども|が|から|ので|し|と|って|わ|の|ん)*$")
_JA_QUOTE = re.compile(r"俺|オレ|おれ|って言|と言|っていう|「|『")          # 남의 말을 옮기는 줄의 '나' 는 그대로 둔다
_KO_CASUAL = re.compile(r"(했어|었어|았어|였어|졌어|겠어|있어|없어|같아|많아|좋아|싶어|잖아|거야|이야|아니야|해|돼|줘|봐|와|거든|구나|네|지|냐|자)$")
_KO_ME = re.compile(r"(?:^|[\s,.\"'“‘])(나는|나도|나를|나의|나한테|나에게|내가|내|난|날|나와|나랑)(?=[\s,.?!]|$)")


def _rude(ja, ko):
    """원문은 분명히 존댓말(です·ます)인데 번역은 반말·'~다' 이거나 자기를 '나' 라고 하면 True.
    원문 말투가 분명하지 않은 줄은 건드리지 않는다."""
    if not _JA_POLITE.search(_END.sub("", ja)):
        return False
    t = _END.sub("", re.sub(r"(?<=[요다죠]), ?네[\s.!?…]*$", "", ko))          # '…하고요, 네.' 의 맞장구는 빼고 본다
    if len(t) >= 3 and t.endswith(("니다", "니까", "시다")) and "가" <= t[-3] <= "힣" and (ord(t[-3]) - 0xAC00) % 28 == 17:
        casual = False
    else:
        casual = bool(re.search(r"[가-힣]다$", t) or _KO_CASUAL.search(t))
    return casual or bool(_KO_ME.search(ko) and not _JA_QUOTE.search(ja))


def _room(text):
    """번역 길이 한도 (토큰). 자막 줄은 보통 50자 안팎이라 160 이면 넉넉하고, 아주 긴 줄도 잘리지 않게 늘림.
    한 줄 문맥이 512 라서 지시문·용어집과 합쳐 넘치지 않게 400 까지."""
    return min(400, max(160, 2 * len(text) + 40))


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

    def ready(self):
        """모델을 이미 받아 뒀는지."""
        return installed()

    def check(self, progress=None):
        """받기(없으면) + 한 줄 시험 번역. 모델 표시 이름을 돌려준다."""
        with _Use(progress) as srv:
            out = _clean(srv.ask(PROMPT.format(text="こんにちは。今日はよろしくお願いします。")))
        if not out:
            raise TranslateError("시험 번역이 비어 있어요.")
        return f"Hy-MT3 7B · 시험 번역: {out}"

    def _content(self, text, mem, prompt=PROMPT):
        if mem is not None:     # 용어집 이름이 이 줄에 있으면 같이 알려 줌 (사용자가 정한 것 먼저)
            try:
                terms, _fixes = mem.hints(text)
                pairs = [f"{a} translates to {b}" for a, b, _user in terms if a in text][:8]
            except Exception:       # noqa: BLE001
                pairs = []
            if pairs:
                return TERMS_PROMPT.format(pairs="\n".join(pairs)) + "\n\n" + prompt.format(text=text)
        return prompt.format(text=text)

    def _polite(self, srv, text, mem, out):
        """존댓말 대사가 반말로 나왔으면 존댓말로 다시. 잘 안 되면 원래 번역 그대로."""
        me = "" if _JA_QUOTE.search(text) else " and refer to the speaker as 저"
        prompt = POLITE_PROMPT.replace("{me}", me)
        for _ in range(2):
            new = _clean(srv.ask(self._content(text, mem, prompt), max_tokens=_room(text)))
            if new and not _rude(text, new) and _left(new) <= _left(out) and len(new) <= 2 * len(out) + 10 \
                    and not re.search(r"(요|죠|다)요[\s.!?,…]*$", new):
                return new
        return out

    def retranslate(self, text, avoid=(), progress=None):
        """한 줄을 다시 (고치기 창의 [다시]). avoid 와 다른 번역이 나올 때까지 조금 더 자유롭게 몇 번."""
        mem = engine.memory()
        with _Use(progress) as srv:
            out = ""
            for temp in (0.9, 1.0, 1.1, 1.2, 1.3, 1.4):     # 평소(top_p 0.6)보다 넓게 골라 다른 번역이 나오게
                out = _clean(srv.ask(self._content(text, mem), max_tokens=_room(text), temperature=temp,
                                    top_p=0.95, top_k=80))
                if out and out not in avoid:
                    return out
        return out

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
        # 같은 원문은 한 번만 (인사·후렴이 줄마다 다르게 번역되지 않게, 그만큼 빠르게)
        same = {}
        for j in todo:
            same.setdefault(lines[j].ja.strip(), []).append(j)
        known = {l.ja.strip(): l.ko for l in lines if (l.ko or "").strip()}       # 이미 번역된 같은 줄
        uniq = []
        for ja, js in same.items():
            if only_missing and ja in known:
                for j in js:
                    lines[j].ko = known[ja]
            else:
                uniq.append(js)
        if not uniq:
            return
        with _Use(progress, cancel) as srv:
            done = [0]
            lock = threading.Lock()
            stop = threading.Event()

            def one(js):
                if stop.is_set() or (cancel is not None and cancel.is_set()):
                    return
                text = lines[js[0]].ja
                out = ""
                for attempt in range(2):
                    try:
                        out = _clean(srv.ask(self._content(text, mem), max_tokens=_room(text)))
                        for temp in (0.7, 0.9, 1.1):        # 일본어가 섞여 나왔으면 다시 (가장 덜 섞인 것으로)
                            if not out or not _left(out):
                                break
                            new = _clean(srv.ask(self._content(text, mem), max_tokens=_room(text),
                                                 temperature=temp, top_p=0.9))
                            if new and _left(new) < _left(out):
                                out = new
                        if out and _rude(text, out):
                            try:
                                out = self._polite(srv, text, mem, out)
                            except Exception:       # noqa: BLE001 — 말투만 못 고친 것, 번역은 그대로 씀
                                pass
                        break
                    except Exception:       # noqa: BLE001
                        if not srv.alive():
                            stop.set()
                            return
                        time.sleep(1)
                if out:
                    for j in js:
                        lines[j].ko = out
                with lock:
                    done[0] += 1
                    n = done[0]
                if progress and (n % 4 == 0 or n == len(uniq)):
                    progress("translate", n / len(uniq), out)

            with ThreadPoolExecutor(PARALLEL) as ex:
                list(ex.map(one, uniq))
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
