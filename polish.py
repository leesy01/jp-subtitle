"""대사 다듬기: 다 된 한국어 자막을 앞뒤 대사와 함께 읽고, 상황에 안 맞는 줄만 고친다 (목록의 [다듬기]).

번역(local_mt)은 한 줄씩이라 앞뒤를 모른다. 여기서는 Gemma 4 12B 가 30줄씩 이어 읽고 틀린 줄만 다시 쓴다.
- 모델(6.4GB)은 [다듬기]를 처음 누를 때 받는다. 그래픽카드 메모리를 거의 다 써서 게임과 같이 못 쓴다 → 자동으로 하지 않음.
- 2027-01-01 시험 (493줄, 1줄 0.5초): 고친 96줄을 전후 가리고 두 번 채점 → 두 번 다 나아짐 50, 두 번 다 나빠짐 5.
  가끔 멀쩡한 줄을 망치므로 고치기 전 번역을 남겨 두고 되돌릴 수 있게 한다.
"""
import json
import re
import shutil
import subprocess
import urllib.request

import engine
import local_mt
from engine import Cancelled, TranslateError

MODEL = local_mt.HOME / "gemma-4-12b-it-IQ4_XS.gguf"
MODEL_URL = "https://huggingface.co/unsloth/gemma-4-12b-it-GGUF/resolve/main/gemma-4-12b-it-IQ4_XS.gguf"
MODEL_SIZE = 6375734080
NEED_VRAM = 6800        # MiB. 이보다 적게 비어 있으면 일부가 CPU 로 넘어가 몇 배 느려짐
CTX = 6144
STEP, BEFORE, AFTER = 30, 10, 4
_JA = re.compile(r"[ぁ-ゖァ-ヺ一-鿿]")
SYSTEM = """당신은 일본어 영상의 한국어 자막을 검수합니다. 번역은 한 줄씩 따로 기계가 한 것이라 앞뒤 대사와 어긋난 곳이 있습니다.
대사를 처음부터 이어서 읽고 누가 누구에게 무슨 상황에서 말하는지 파악한 뒤, 분명히 틀린 줄만 고치세요.

고칠 것:
- 앞뒤 흐름상 뜻이 틀린 번역 (생략된 주어·목적어, 동음이의어, 여러 뜻이 있는 말)
- 세는 말이 물건과 안 맞는 것, 같은 이름·용어가 줄마다 다르게 옮겨진 것
- 같은 사람이 같은 상대에게 하는 말인데 존댓말과 반말이 뒤섞인 것
- 원문이 음성 인식으로 잘못 적힌 것이 맥락상 분명할 때, 원래 말의 뜻으로

고치지 말 것:
- 뜻이 맞고 자연스러운 줄. 표현 취향만 다른 줄. 확신이 없는 줄. 대부분의 줄은 그대로 두는 것이 정상입니다.
- 원문에 없는 내용을 더하거나, 옆줄의 내용을 가져와 합치지 마세요. 줄마다 그 줄의 원문만 옮깁니다.

고칠 줄만 changes 에 넣습니다: n(줄 번호), ja(그 줄 원문 그대로), ko(고친 한국어). 없으면 빈 목록."""
SCHEMA = {"type": "object", "properties": {"changes": {"type": "array", "items": {
    "type": "object", "properties": {"n": {"type": "integer"}, "ja": {"type": "string"}, "ko": {"type": "string"}},
    "required": ["n", "ja", "ko"]}}}, "required": ["changes"]}


def installed():
    return MODEL.exists() and MODEL.stat().st_size == MODEL_SIZE


def install(progress=None, cancel=None):
    local_mt.install(progress, cancel)          # 번역 프로그램(llama.cpp)은 같이 씀
    if installed():
        return
    try:
        local_mt._download(MODEL_URL, MODEL, MODEL_SIZE, 0, progress, cancel, total=MODEL_SIZE, what="다듬기 모델")
    except (TranslateError, Cancelled):
        raise
    except OSError as e:
        raise TranslateError(f"다듬기 모델을 받지 못했어요 ({e}). 인터넷과 디스크 공간(약 7GB)을 확인해 주세요.") from None


def free_vram():
    """비어 있는 그래픽카드 메모리 (MiB). 엔비디아 그래픽카드가 없으면 None."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True,
                           timeout=15, creationflags=engine.CREATE_NO_WINDOW)
        return max(int(x) for x in r.stdout.decode().split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _bare(s):
    return re.sub(r"[\s、。,.!?！？…「」ー]", "", s)


def accept(line, change):
    """모델이 준 고친 글을 받아들일지. 줄이 밀렸거나, 일본어가 섞였거나, 괄호 설명을 붙였으면 버린다."""
    ko = str(change.get("ko", "")).strip()
    if not ko or ko == line.ko or "\n" in ko or _JA.search(ko):
        return ""
    if _bare(str(change.get("ja", ""))) != _bare(line.ja):
        return ""
    if "(" in ko and "(" not in line.ko and not re.search(r"[(（]", line.ja):
        return ""
    return ko


def _prompt(lines, a, b, terms):
    def show(i, j):
        return "\n".join(f"{k + 1}\t{lines[k].ja}\t{lines[k].ko or '(번역 없음)'}" for k in range(i, j))
    parts = []
    if terms:
        parts.append("[꼭 지킬 이름 표기]\n" + "\n".join(f"{ja} = {ko}" for ja, ko in terms))
    if a:
        parts.append("[앞 대사 — 참고만]\n" + show(max(0, a - BEFORE), a))
    parts.append("[검수할 대사: 번호, 원문, 번역]\n" + show(a, b))
    if b < len(lines):
        parts.append("[뒤 대사 — 참고만]\n" + show(b, min(len(lines), b + AFTER)))
    return "\n\n".join(parts)


def _ask(port, prompt):
    body = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "temperature": 0.2, "max_tokens": 1800, "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "fix", "schema": SCHEMA}}}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", json.dumps(body).encode("utf-8"),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])["changes"]


def fix_lines(lines, ask, progress=None, cancel=None, changes=None):
    """lines 의 ko 를 바로 고친다. 고친 것은 changes 에 {i, ja, old, new} 로 쌓는다 (취소해도 거기까지는 남게)."""
    changes = [] if changes is None else changes
    mem = engine.memory()
    mine = set()
    if mem is not None:
        with mem.lock:
            mine = {x["ja"] for x in mem.fixes}         # 사용자가 직접 고친 줄은 건드리지 않음
    for a in range(0, len(lines), STEP):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        b = min(len(lines), a + STEP)
        terms = []
        if mem is not None:
            terms = [(ja, ko) for ja, ko, user in mem.hints("\n".join(l.ja for l in lines[a:b]))[0] if user]
        try:
            got = ask(_prompt(lines, a, b, terms))
        except (ValueError, KeyError):                  # 답 모양이 깨졌으면 이 묶음은 그대로 둠
            got = []
        for c in got:
            i = c.get("n", 0) - 1
            if not a <= i < b or not lines[i].ko or lines[i].ja.strip() in mine:
                continue
            ko = accept(lines[i], c)
            if ko and all(t not in lines[i].ja or k not in lines[i].ko or k in ko for t, k in terms):
                changes.append({"i": i, "ja": lines[i].ja, "old": lines[i].ko, "new": ko})
                lines[i].ko = ko
        if progress:
            progress(b / len(lines), changes[-1]["new"] if changes else "")
    return changes


def run(lines, progress=None, cancel=None, changes=None):
    """모델을 켜서 다듬고 끈다. 받아쓰기와 그래픽카드를 같이 쓰지 않게 그동안 ASR_LOCK 을 쥔다."""
    def note(_stage, _p, msg):
        if progress:
            progress(0.0, msg)
    install(note, cancel)
    with engine.ASR_LOCK:
        engine.unload_model()
        local_mt.shutdown()
        free = free_vram()
        if free is None:
            raise TranslateError("다듬기는 엔비디아 그래픽카드가 있어야 해요.")
        if free < NEED_VRAM:
            raise TranslateError(f"그래픽카드 메모리가 모자라요 (빈 곳 {free / 1024:.1f}GB, 필요 {NEED_VRAM / 1024:.1f}GB). "
                                 "게임을 끄고 다시 눌러 주세요.")
        note("", 0, "다듬기 준비 중… (모델 불러오는 중)")
        srv = local_mt._Server(MODEL, CTX, 1)
        try:
            srv.start()
            return fix_lines(lines, lambda p: _ask(srv.port, p), progress, cancel, changes)
        except OSError:
            raise TranslateError("다듬기 프로그램이 도중에 멈췄어요. 고친 데까지는 저장했어요.") from None
        finally:
            srv.stop()


def apply(lines, changes, undo=False):
    """저장된 자막에 고친 것을 넣거나(undo 면 되돌리거나). 그새 사람이 바꾼 줄은 그대로 둔다. 바뀐 줄 수를 돌려준다."""
    a, b = ("new", "old") if undo else ("old", "new")
    n = 0
    for c in (reversed(changes) if undo else changes):
        if c["i"] < len(lines) and lines[c["i"]].ja == c["ja"] and lines[c["i"]].ko == c[a]:
            lines[c["i"]].ko = c[b]
            n += 1
    return n
