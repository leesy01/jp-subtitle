"""자막 메이커 엔진 — 링크 → 영상·소리 받기 → 일본어 받아쓰기 → 한국어 번역 → .srt

GUI 없이도 쓸 수 있게 진행 상황은 progress(단계, 0~1, 설명) 콜백으로만 알린다.
"""
import glob
import json
import os
import re
import shutil
import site
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")


def _add_cuda_dlls():
    """pip 로 받은 엔비디아 라이브러리(cuBLAS·cuDNN) 폴더를 DLL 검색 경로에 넣는다."""
    for sp in site.getsitepackages() + [site.getusersitepackages()]:
        for b in glob.glob(os.path.join(sp, "nvidia", "*", "bin")):
            try:
                os.add_dll_directory(b)
            except OSError:
                pass
            os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")


_add_cuda_dlls()

import numpy as np  # noqa: E402
import imageio_ffmpeg  # noqa: E402

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
MODEL_NAME = "large-v3-turbo"     # 6분 영상 12초 (30배속), large-v3 와 정확도 비슷
SAMPLE_RATE = 16000
CREATE_NO_WINDOW = 0x08000000


class Cancelled(Exception):
    pass


@dataclass
class Line:
    start: float
    end: float
    ja: str
    ko: str = ""


@dataclass
class Job:
    url: str
    out_dir: str
    title: str = ""
    video_id: str = ""
    duration: float = 0.0
    video_path: str = ""
    srt_path: str = ""
    lines: list = field(default_factory=list)
    translated: bool = False
    warn: str = ""          # 번역이 중간에 멈췄으면 까닭 (번역된 앞부분은 남기고, 나머지는 목록의 [번역] 으로 이어서)
    created: float = field(default_factory=time.time)


# ---------------------------------------------------------------- 다운로드
def safe_name(s, limit=80):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', " ", s).strip().rstrip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:limit].rstrip() or "video"


def _deno_path():
    """유튜브는 받을 때 자바스크립트 실행기가 필요하다 (없으면 403). pip 의 deno 패키지를 쓴다."""
    try:
        import deno
        return deno.find_deno_bin()
    except Exception:
        return None


def ydl_opts(**extra):
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
         "ffmpeg_location": FFMPEG}
    d = _deno_path()
    if d:
        o["js_runtimes"] = {"deno": {"path": d}}
    o.update(extra)
    return o


def friendly_error(msg):
    """yt-dlp 의 영어 오류를 알아듣기 쉬운 말로."""
    m = msg.lower()
    if "10054" in m or "connection aborted" in m or "connection reset" in m or "timed out" in m \
            or "getaddrinfo" in m or "name resolution" in m:
        return "이 사이트에 연결할 수 없어요. (국내에서 접속이 막혀 있거나, 다운로드를 거부하는 사이트예요)"
    if "unsupported url" in m or "no video formats" in m or "unable to extract" in m:
        return "이 주소에서 영상을 찾지 못했어요. (지원하지 않는 사이트이거나 영상 받기를 막아 둔 사이트예요)"
    if "sign in" in m or "login" in m or "age" in m and "restrict" in m or "members" in m:
        return "로그인이 필요한 영상(연령 제한·멤버십)이라 받을 수 없어요."
    if "private" in m or "unavailable" in m or "not available" in m or "removed" in m:
        return "비공개이거나 지워진 영상이에요."
    if "drm" in m:
        return "복사 방지(DRM)가 걸린 영상이라 받을 수 없어요."
    if "geo" in m or "your country" in m:
        return "이 나라에서는 볼 수 없게 막힌 영상이에요."
    return "영상을 받지 못했어요. (" + msg.replace("ERROR: ", "")[-120:] + ")"


def probe(url):
    """영상 정보만 (제목·길이·id). 받기 전에 확인용."""
    import yt_dlp
    try:
        with yt_dlp.YoutubeDL(ydl_opts(logger=_QuietLogger())) as y:
            info = y.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(friendly_error(str(e))) from None
    if info.get("live_status") == "is_live":
        raise RuntimeError("라이브 방송은 아직 끝나지 않아서 자막을 만들 수 없어요.")
    return info


def _ydl_hook(progress, stage, cancel):
    def hook(d):
        if cancel and cancel.is_set():
            raise Cancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total and progress:
                progress(stage, min(1.0, d.get("downloaded_bytes", 0) / total), "")
    return hook


# 유튜브는 영상에 AI 더빙(영어 등) 소리를 붙여 두기도 해서, 꼭 원본(original) 소리를 고른다.
# 일반(https) 받기는 가끔 403 으로 거부돼서, 거부되면 m3u8(HLS) 방식으로 다시 받는다 (시험: https 3/4, m3u8 4/4).
AUDIO_FORMATS = [
    "ba[format_note*=original][protocol=https]/ba[protocol=https]",
    "ba[format_note*=original][protocol^=m3u8]/ba[protocol^=m3u8]",
    "ba/b",
]
VIDEO_FORMATS = [
    "bv*[height<=1080][vcodec^=avc1][protocol=https]+ba[ext=m4a][format_note*=original][protocol=https]"
    "/bv*[height<=1080][vcodec^=avc1][protocol=https]+ba[ext=m4a][protocol=https]",
    "bv*[height<=1080][vcodec^=avc1][protocol^=m3u8]+ba[format_note*=original][protocol^=m3u8]"
    "/bv*[height<=1080][protocol^=m3u8]+ba[protocol^=m3u8]/b[height<=1080][protocol^=m3u8]",
    "bv*[height<=1080]+ba[format_note*=original]/bv*[height<=1080]+ba/b[height<=1080]/b",
]


class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _download(url, formats, progress, stage, cancel, **extra):
    """formats 를 차례로 시도. 거부(403)·형식 없음이면 다음 방식으로. 받은 info, 파일 경로."""
    import yt_dlp
    last = None
    for i, fmt in enumerate(formats):
        if cancel and cancel.is_set():
            raise Cancelled()
        opts = ydl_opts(format=fmt, logger=_QuietLogger(), concurrent_fragment_downloads=4,
                        progress_hooks=[_ydl_hook(progress, stage, cancel)], **extra)
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(url, download=True)
                return info, y.prepare_filename(info)
        except Cancelled:
            raise
        except yt_dlp.utils.DownloadError as e:
            if isinstance(getattr(e, "exc_info", (None,))[1], Cancelled):
                raise Cancelled()
            last = e
            if i < len(formats) - 1:
                time.sleep(1.0)
                continue
    raise RuntimeError(friendly_error(str(last or "")))


def download_audio(url, tmp_dir, progress=None, cancel=None):
    """소리만 먼저 받는다 (작아서 빨리 받고 바로 받아쓰기 시작)."""
    _info, path = _download(url, AUDIO_FORMATS, progress, "audio", cancel,
                            outtmpl=os.path.join(tmp_dir, "audio.%(ext)s"))
    return path


def download_video(url, out_dir, base, progress=None, cancel=None):
    """영상(1080p 이하 mp4)을 저장 폴더에 받는다. 받은 파일 경로."""
    _info, path = _download(url, VIDEO_FORMATS, progress, "video", cancel,
                            merge_output_format="mp4", outtmpl=os.path.join(out_dir, base + ".%(ext)s"))
    root, _ = os.path.splitext(path)
    # 받다 실패한 방식의 조각 파일 정리
    for leftover in glob.glob(glob.escape(root) + ".f*"):
        try:
            os.remove(leftover)
        except OSError:
            pass
    for ext in (".mp4", ".mkv", ".webm"):
        if os.path.exists(root + ext):
            return root + ext
    return path


def load_audio(path):
    """ffmpeg 로 16kHz 모노 float32 로 바꿔 읽는다 (faster-whisper 의 av 읽기는 버전 문제로 안 씀)."""
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-ac", "1", "-ar", str(SAMPLE_RATE),
                          "-f", "f32le", "-"], capture_output=True, check=True,
                         creationflags=CREATE_NO_WINDOW).stdout
    return np.frombuffer(raw, np.float32)


# ---------------------------------------------------------------- 받아쓰기
_model = None
_model_lock = threading.Lock()
ASR_LOCK = threading.Lock()     # 받아쓰기는 한 번에 하나 (링크 작업 · 크롬 작업이 같은 그래픽카드를 씀)


DEVICE = ""          # 받아쓰기에 쓰는 장치: "cuda" / "cpu" (모델을 불러오기 전엔 "")
DEVICE_WHY = ""      # CPU 로 돌 때 그래픽카드를 못 쓴 까닭 (화면·errors.txt 에 보여 줌)


def _gpu_reason(err):
    """그래픽카드를 못 쓴 까닭을 사람이 알아듣게."""
    smi = shutil.which("nvidia-smi") or (os.path.exists(r"C:\Windows\System32\nvidia-smi.exe") and "nvidia-smi")
    if not smi:
        return "엔비디아(NVIDIA) 그래픽카드나 그 드라이버가 없어요"
    msg = str(err).strip().splitlines()[0][:160] if str(err).strip() else type(err).__name__
    if "driver" in msg.lower() or "insufficient" in msg.lower():
        return f"그래픽카드 드라이버가 오래됐어요 — 엔비디아 드라이버를 최신으로 업데이트해 주세요 ({msg})"
    return f"그래픽카드 준비 실패: {msg}"


def get_model():
    global _model, DEVICE, DEVICE_WHY
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel
            err = None
            # GTX 10xx(파스칼)처럼 float16 을 못 하는 그래픽카드는 float16 에서 오류 → 예전엔 바로 CPU 로 떨어졌음.
            # int8 은 GTX 10xx 도 됨 (정확도 거의 같음)
            for ct in ("float16", "int8_float16", "int8", "float32"):
                try:
                    _model = WhisperModel(MODEL_NAME, device="cuda", compute_type=ct)
                    DEVICE, DEVICE_WHY = "cuda", ""
                    break
                except Exception as e:      # noqa: BLE001
                    err = err or e
            if _model is None:
                # 그래픽카드를 못 쓰면 CPU 로 (2시간 영상 50분쯤 — 그래픽카드의 15배 느림)
                DEVICE, DEVICE_WHY = "cpu", _gpu_reason(err)
                _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
        return _model


def unload_model():
    """그래픽카드 메모리를 돌려준다 (게임과 같이 쓸 때를 위해 작업 끝나면 내림)."""
    global _model
    with _model_lock:
        _model = None
    import gc
    gc.collect()


def transcribe(audio, hint="", progress=None, cancel=None, media=None, lang=None):
    """media: 원래 영상·소리 파일 (예전 노래 목소리 뽑기용, 지금은 안 씀 — 부르는 쪽 호환용으로 남김).
    lang: 이미 아는 언어 ("ja"/"en") — 조각씩 받아쓸 때 첫 조각에서 정한 걸 계속 쓴다."""
    model = get_model()
    lang = lang or detect_lang(model, audio)
    if lang != "ja" and hint and _ja(hint):
        hint = ""                                       # 일본어 제목은 영어 받아쓰기를 일본어 쪽으로 끌어당김
    opts = dict(language=lang, beam_size=5,
                condition_on_previous_text=False,       # 같은 말 반복(환각) 줄이기
                initial_prompt=hint or None,            # 영상 제목 → 이름·한자(傷害/障害 같은 동음이의어) 힌트
                # turbo 모델의 문장 시간은 1초 단위로 뭉개져 대사보다 최대 0.85초 일찍 뜸 →
                # 단어마다 시간을 재서 첫 단어가 나올 때 띄운다
                word_timestamps=True)
    lines = _listen(model, audio, opts, progress, cancel)
    # 그래도 소리가 큰데 줄이 없는 5초 넘는 구간이 남으면 (Whisper 가 30초 창 하나를 통째로 건너뛰는 경우) 다시 들어 봄
    lines += _relisten(model, audio, lines, opts, cancel)
    lines.sort(key=lambda l: l.start)
    return tidy_lines(lines)


def _speech_mask(audio):
    """0.1초 단위: 말소리 감지(VAD)가 말이라고 본 곳 True."""
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    mask = np.zeros(int(len(audio) / SAMPLE_RATE * 10) + 2, bool)
    try:
        for t in get_speech_timestamps(audio, VadOptions(speech_pad_ms=400)):
            mask[int(t["start"] / SAMPLE_RATE * 10):int(t["end"] / SAMPLE_RATE * 10) + 1] = True
    except Exception:
        mask[:] = True
    return mask


def _listen(model, audio, opts, progress=None, cancel=None):
    """말소리 감지(VAD)로 미리 자르지 않고 전체를 듣는다.
    VAD 로 자르면 배경음악·효과음 위의 외치는 대사와 노래를 말이 아니라고 통째로 버림
    (사람 자막과 비교: 애니 23.0→16.4%, 노래 16.7→11.4%, 말하는 영상 6.38→6.02%).
    대신 조용한 곳에서 지어내는 말('ご視聴ありがとうございました')이 생기므로,
    VAD 가 말이 아니라고 본 곳의 줄은 소리가 크고 Whisper 가 확신할 때만 남긴다.
    30초씩 기계적으로 자르면 문장 한가운데가 잘려 깨지거나 겹침 → 12~28초 사이 가장 조용한 곳에서 자른다
    (사람 자막과 비교: 클립·콩트·라디오 17.66→16.35%, 노래 11.33→10.83%, 애니 같음, 말 6.02→6.24%)."""
    duration = len(audio) / SAMPLE_RATE
    mask = _speech_mask(audio)
    step = SAMPLE_RATE // 10
    n = len(audio) // step
    rms = np.sqrt(np.mean(audio[:n * step].reshape(n, step) ** 2, axis=1)) if n else np.zeros(1)
    cuts = _quiet_cuts(rms, duration)
    clips = [t for a, b in zip(cuts, cuts[1:]) for t in (a, b)]
    segs, _info = model.transcribe(audio, vad_filter=False, clip_timestamps=clips, **opts)
    lines = []
    for s in segs:
        if cancel and cancel.is_set():
            raise Cancelled()
        sure = s.no_speech_prob < 0.6 and s.avg_logprob > -0.8 and s.compression_ratio < 2.4
        # 지어낸 문장은 줄로 나뉘면 'ご' / '視聴ありがとうございました' 처럼 쪼개져 줄마다 보면 못 잡음 → 구간 전체로 봄
        made_up = any(p in s.text.replace(" ", "") for p in PHANTOMS)
        for l in _seg_lines(s, duration):
            if _lone_phantom(l, duration):
                continue
            i = int(l.start * 10)
            j = max(i + 1, int(l.end * 10))
            if mask[i:j].mean() >= 0.3:                      # 말소리 → 그대로
                lines.append(l)
            elif (sure and i < n and float(np.median(rms[i:min(j, n)])) >= 0.01
                  and not made_up):
                lines.append(l)                              # 음악·효과음 위 대사·노래
        if progress and duration:
            progress("asr", min(1.0, s.end / duration), s.text.strip())
    return lines


def _quiet_cuts(rms, duration, lo=12.0, hi=28.0):
    """Whisper 에 넣을 조각 경계 (초). rms: 0.1초 단위 소리 크기. 0.5초로 고른 뒤 lo~hi 초 사이 가장 조용한 곳."""
    sm = np.convolve(rms, np.ones(5) / 5, mode="same") if len(rms) >= 5 else rms
    cuts, pos = [0.0], 0.0
    while duration - pos > hi:
        i0, i1 = int((pos + lo) * 10), min(len(sm), int((pos + hi) * 10))
        if i1 <= i0:
            break
        pos = (i0 + int(np.argmin(sm[i0:i1]))) / 10
        cuts.append(pos)
    cuts.append(duration)
    return cuts


def _lone_phantom(line, duration):
    """'ご視聴ありがとうございました' 같은 짧은 단골 가짜 줄이 영상 끝 30초보다 앞에 혼자 나오면 지어낸 것
    (콩트·라디오에서 대사 사이에 끼어듦). 끝부분은 진짜 인사일 수 있어 _is_phantom 에 맡김."""
    t = re.sub(r"[\s、。!！?？…]", "", line.ja)
    return len(t) <= 16 and any(p in t for p in PHANTOMS) and line.start < duration - 30


def _relisten(model, audio, lines, opts, cancel=None, only=None):
    """소리는 큰데 줄이 없는 구간을 말소리 감지 없이 다시 받아쓴다 (확신하는 줄만). only=(a,b): 그 구간 안만."""
    out = []
    for a, b in _missed_loud(audio, lines):
        if only and not (only[0] - 0.01 <= a and b <= only[1] + 0.01):
            continue
        if cancel and cancel.is_set():
            raise Cancelled()
        clip = audio[int(a * SAMPLE_RATE):int(b * SAMPLE_RATE)]
        segs, _info = model.transcribe(clip, vad_filter=False, **opts)
        for s in segs:
            if s.no_speech_prob < 0.6 and s.avg_logprob > -0.8 and s.compression_ratio < 2.4:
                out += [Line(round(l.start + a, 2), round(l.end + a, 2), l.ja)
                        for l in _seg_lines(s, b - a, strict=True)]
    return out


def detect_lang(model, audio):
    """일본어(ja)인지 영어(en)인지. 말소리 부분에서 30초씩 최대 4곳을 들어 평균을 내고,
    영어가 확실히 많을 때만 en (일본어 영상에 영어가 조금 섞인 건 ja 그대로 — 섞인 영어는 ja 로도 영어로 적힘)."""
    from faster_whisper.vad import get_speech_timestamps, VadOptions, collect_chunks
    win = 30 * SAMPLE_RATE
    try:
        ts = get_speech_timestamps(audio, VadOptions())
        speech = np.concatenate(collect_chunks(audio, ts)[0]) if ts else audio[:0]
    except Exception:
        speech = audio[:0]
    if len(speech) < 20 * SAMPLE_RATE:          # 노래처럼 말소리 감지가 거의 못 잡으면 그냥 전체에서
        speech = audio
    if len(speech) < 2 * SAMPLE_RATE:
        return "ja"
    k = max(1, min(4, len(speech) // win))
    starts = [int((len(speech) - min(win, len(speech))) * q / max(1, k - 1)) for q in range(k)] if k > 1 else [0]
    total = {}
    for s in starts:
        try:
            _l, _p, probs = model.detect_language(speech[s:s + win])
        except Exception:
            return "ja"
        for code, pr in probs:
            total[code] = total.get(code, 0) + pr / len(starts)
    en, ja = total.get("en", 0), total.get("ja", 0)
    return "en" if en >= 0.5 and en > 2 * ja else "ja"


def _ja(text):
    """일본어 글자(가나·한자)가 있으면 True. 영어는 단어마다 띄어 쓰니 '띄어쓰기 = 구절 경계' 규칙을 안 씀."""
    return any("\u3040" <= c <= "\u30ff" or "\u4e00" <= c <= "\u9fff" for c in text)


def _phrase_break(w):
    """Whisper 는 일본어에서 새 구절 앞에 띄어쓰기를 넣는다."""
    return w.word.startswith(" ") and _ja(w.word)


_REPEAT = re.compile(r"(.{1,4}?)\1{9,}")


def _squash(text):
    """Whisper 가 가끔 같은 글자를 수백 번 되풀이함 ('きつつつつ…' 180자) → 10번 넘으면 6번까지만
    (진짜 비명 'うわああああああああ' 정도는 그대로)."""
    return _REPEAT.sub(lambda m: m.group(1) * 6, text)


def _seg_lines(s, duration, strict=False):
    """Whisper 구간 하나 → 자막 줄들 (긴 덩어리는 문장·쉼에서 나눔). strict: 단골 가짜 문장은 무조건 버림."""
    return [Line(l.start, l.end, _squash(l.ja)) for l in _seg_lines_raw(s, duration, strict)]


def _seg_lines_raw(s, duration, strict=False):
    text = s.text.strip()
    words = fix_words([w for w in (s.words or []) if w.word.strip()])
    if not text or _is_phantom(text, words, s, duration, strict):
        return []
    start = words[0].start if words else s.start
    end = words[-1].end if words else s.end
    pause = any(b.start - a.end >= 0.8 or (_phrase_break(b) and b.start - start >= 1.0)
                for a, b in zip(words, words[1:]))
    if words and (end - start > 7 or len(text) > 35 or pause):     # 긴 덩어리·중간에 쉰 줄은 나눔
        out = []
        for ws in split_words(words):
            t = "".join(w.word for w in ws).strip()
            if t:
                out.append(Line(round(ws[0].start, 2), round(ws[-1].end, 2), t))
        return out
    return [Line(round(start, 2), round(end, 2), text)]


def _loud_runs(audio, lines, min_len=5.0):
    """소리가 큰데 자막 줄이 없는 구간들 (노래 등). 0.5초 단위로 보고, 5초 이상 이어진 곳만."""
    step = SAMPLE_RATE // 2
    n = len(audio) // step
    if n < 2:
        return []
    rms = np.sqrt(np.mean(audio[:n * step].reshape(n, step) ** 2, axis=1))
    voiced = rms[rms > 0.003]
    if not len(voiced):
        return []
    loud = rms > max(0.01, 0.25 * float(np.median(voiced)))
    for l in lines:                                       # 이미 자막이 있는 곳 (앞뒤 0.5초 여유)
        loud[max(0, int((l.start - 0.5) * 2)):int((l.end + 0.5) * 2) + 1] = False
    runs, i = [], 0
    while i < n:
        if loud[i]:
            j = i
            while j < n and (loud[j] or (j + 2 < n and loud[j + 1:j + 3].any())):   # 1초 이하 틈은 이어 봄
                j += 1
            if (j - i) / 2 >= min_len:
                runs.append((i / 2, j / 2))
            i = j
        i += 1
    return runs


def _missed_loud(audio, lines, chunk=28.0):
    """_loud_runs 를 Whisper 가 한 번에 듣는 30초보다 짧게 잘라 돌려준다."""
    out = []
    for a, b in _loud_runs(audio, lines):
        k = max(1, int(np.ceil((b - a) / chunk)))
        out += [(a + (b - a) * q / k, a + (b - a) * (q + 1) / k) for q in range(k)]
    return out


def fix_words(words):
    """Whisper 는 다음 문장의 첫 글자를 앞 침묵 쪽에 붙이곤 한다 (예: '私' 하나가 2.4초, '起' 뒤에 1.6초 침묵).
    그 글자를 실제 말이 시작되는 곳으로 옮긴다 → 자막이 말 시작에 맞춰 뜨고, 줄이 그 앞에서 나뉜다."""
    import dataclasses
    mv = lambda w, **kw: dataclasses.replace(w, **kw) if dataclasses.is_dataclass(w) else w._replace(**kw)  # noqa: E731
    out = list(words)
    for i, w in enumerate(out):
        short = len(w.word.strip()) <= 2 and _ja(w.word)        # 일본어 한두 글자 (영어 'I' 등은 제외)
        nxt = out[i + 1] if i + 1 < len(out) else None
        if short and w.end - w.start > 1.0:                      # 한두 글자가 1초 넘게 → 침묵을 덮고 있음
            out[i] = w = mv(w, start=round(w.end - 0.3, 2))
        if short and nxt and nxt.start - w.end >= 0.8 and (i == 0 or _phrase_break(w)
                                                           or out[i - 1].word.strip()[-1:] in "。！？!?"):
            out[i] = mv(w, start=round(nxt.start - 0.3, 2), end=nxt.start)   # 새 문장 첫 글자 → 뒤 말에 붙임
    return out


def split_words(words):
    """Whisper 가 가끔 30초 구간 전체를 한 줄로 낸다 (문장 7개가 32초짜리 한 줄) →
    단어 시간으로 문장 끝(。！？) · 0.8초 넘는 쉼 · 너무 길면 쉼표에서 나눈다."""
    chunks, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        if not nxt:
            break
        t = "".join(x.word for x in cur).strip()
        last = w.word.strip()[-1:]
        if ((last in "。！？!?♪." and w.end - cur[0].start >= 1.0 and len(t) >= 4)
                or nxt.start - w.end >= 0.8
                or (_phrase_break(nxt) and w.end - cur[0].start >= 1.0 and len(t) >= 4)   # Whisper 의 구절 경계
                or (len(t) >= 40 and last in "、,")
                or len(t) >= 70):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


# Whisper 가 조용한 곳(특히 영상 끝)에서 지어내는 단골 문장
PHANTOMS = ("ご視聴ありがとうございました", "ご視聴ありがとうございます", "チャンネル登録", "高評価",
            "お疲れ様でした", "最後までご覧いただき", "おやすみなさい",
            "Thankyouforwatching", "Thanksforwatching", "Pleasesubscribe")


def _is_phantom(text, words, seg, duration, strict=False):
    """단골 가짜 문장인데 영상 맨 끝 1.5초 안이거나 확신도가 낮으면 지어낸 것으로 본다.
    (진짜로 그렇게 말하는 영상도 있으니 문장만 보고 지우진 않는다. strict: 노래 구간 다시 듣기 — 무조건 버림)"""
    t = text.replace(" ", "").replace("。", "").replace("！", "").replace("!", "")
    if sum(k in t for k in ("作詞", "作曲", "編曲")) >= 2 and len(t) <= 30:    # 노래 앞에 지어내는 "作詞・作曲 ○○"
        return True
    if not any(p in t for p in PHANTOMS) or len(t) > 30:
        return False
    if strict:
        return True
    start = words[0].start if words else seg.start
    if duration and start >= duration - 1.5:
        return True
    probs = [w.probability for w in words]
    return bool(probs) and sum(probs) / len(probs) < 0.5


LINGER = 0.6        # 말이 끝난 뒤 자막을 더 보여 주는 시간 (읽을 틈)
MIN_SHOW = 1.0      # 자막이 최소로 떠 있는 시간
GAP = 0.05          # 다음 자막과 사이


def _bare(text):
    """띄어쓰기·문장부호를 뺀 글자만."""
    return re.sub(r"[\s、。,.!！?？…~〜]", "", text)


def tidy_lines(lines):
    """같은 줄 연속 반복 제거, 너무 짧게 붙은 조각은 앞 줄에 합치기,
    시작은 말 시작 그대로 두고 끝만 읽을 틈만큼 늘린다 (다음 자막과 안 겹치게)."""
    out = []
    for ln in lines:
        if out and ln.ja == out[-1].ja:
            out[-1].end = ln.end
            continue
        if out and (ln.end - ln.start) < 0.8 and len(ln.ja) <= 4 and ln.start - out[-1].end < 0.3:
            out[-1].ja += " " + ln.ja
            out[-1].end = ln.end
            continue
        if out and ln.start - out[-1].end < 1.0:
            a = out[-1]
            b = _bare(ln.ja)
            if _ja(b) and len(_bare(a.ja)) <= 30 and (
                    (len(b) == 1 and b not in "あいうえおんはへほ") or (len(b) <= 2 and b[0] in "ーぁぃぅぇぉっゃゅょァィゥェォッャュョ")):
                # 'お願いしまー' / 'す' 처럼 단어 끝 한두 글자만 떨어져 나온 줄 → 앞 줄에 붙임
                a.ja += ln.ja.strip()
                a.end = max(a.end, ln.end)
                continue
            head, sep, tail = a.ja.rpartition(" ")
            if sep and _bare(head) and _ja(tail) and len(_bare(tail)) == 1:
                # 'どうぞ せ' / 'ーの モ' / 'ード' 처럼 다음 말의 첫 글자가 앞 줄 끝에 붙은 것 → 다음 줄로 옮김
                a.ja = head.rstrip()
                ln.ja = tail + ln.ja.lstrip()
        out.append(ln)
    for i, a in enumerate(out):
        nxt = out[i + 1].start - GAP if i + 1 < len(out) else float("inf")
        want = max(a.end + LINGER, a.start + MIN_SHOW)
        a.end = round(max(min(want, nxt), min(a.end, nxt), a.start + 0.3), 2)
    return out


# ---------------------------------------------------------------- 번역
class TranslateError(Exception):
    """retry=True: 잠깐 뒤 다시 하면 될 수도 있는 오류 (시간 초과·연결·서버 오류).
    한도·키·로그인 같은 오류는 다시 해도 같으니 바로 멈춘다."""
    def __init__(self, msg, retry=False):
        super().__init__(msg)
        self.retry = retry


class DeepLTranslator:
    """DeepL API. 줄마다 따로 번역하되 앞뒤 대사를 context 로 같이 보내 말투·주어를 맞춘다
    (context 는 번역되지 않고 글자 수에도 안 셈)."""
    name = "DeepL"
    BATCH = 8
    CONTEXT_BEFORE = 6
    CONTEXT_AFTER = 3

    def __init__(self, key):
        self.key = key.strip()
        host = "api-free.deepl.com" if self.key.endswith(":fx") else "api.deepl.com"
        self.url = f"https://{host}/v2/translate"

    def _post(self, texts, context):
        src = [("source_lang", "JA")] if any(_ja(t) for t in texts) else []    # 영어 영상이면 DeepL 이 알아서
        data = [("text", t) for t in texts] + src + [
            ("target_lang", "KO"),
            ("split_sentences", "nonewlines"), ("preserve_formatting", "1"),
        ]
        if context:
            data.append(("context", context))
        req = urllib.request.Request(
            self.url, data=urllib.parse.urlencode(data).encode(),
            headers={"Authorization": f"DeepL-Auth-Key {self.key}",
                     "Content-Type": "application/x-www-form-urlencoded"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return [t["text"] for t in json.load(r)["translations"]]
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    raise TranslateError("DeepL 키가 맞지 않아요. 설정에서 키를 확인해 주세요.")
                if e.code == 456:
                    raise TranslateError("이번 달 DeepL 무료 사용량(50만 자)을 다 썼어요.")
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise TranslateError(f"DeepL 오류 ({e.code})")
            except urllib.error.URLError:
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise TranslateError("인터넷 연결을 확인해 주세요 (DeepL 에 연결 안 됨).")

    def usage(self):
        """(이번 달 쓴 글자 수, 한도)"""
        req = urllib.request.Request(self.url.replace("/translate", "/usage"),
                                     headers={"Authorization": f"DeepL-Auth-Key {self.key}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.load(r)
            return d.get("character_count", 0), d.get("character_limit", 0)
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise TranslateError("DeepL 키가 맞지 않아요.")
            raise TranslateError(f"DeepL 오류 ({e.code})")

    def translate(self, lines, progress=None, cancel=None, only_missing=False):
        self.failed, self.fail_reasons = 0, {}
        if only_missing:        # 빠진 줄만: 그 줄들만 모아서 (맥락은 줄 단위라 순서대로면 충분)
            idx = [j for j, l in enumerate(lines) if not (l.ko or "").strip()]
            sub = [lines[j] for j in idx]
            if sub:
                self.translate(sub, progress, cancel)
            return
        n = len(lines)
        for i in range(0, n, self.BATCH):
            if cancel and cancel.is_set():
                raise Cancelled()
            batch = lines[i:i + self.BATCH]
            before = [ln.ja for ln in lines[max(0, i - self.CONTEXT_BEFORE):i]]
            after = [ln.ja for ln in lines[i + self.BATCH:i + self.BATCH + self.CONTEXT_AFTER]]
            context = "\n".join(before + [ln.ja for ln in batch] + after)
            out = self._post([ln.ja for ln in batch], context)
            for ln, ko in zip(batch, out):
                ln.ko = ko.strip()
            self.failed += sum(1 for ln in batch if not ln.ko)
            if progress:
                progress("translate", min(1.0, (i + len(batch)) / n), batch[-1].ko)


CLAUDE_MODEL = "claude-sonnet-5-5"
CLAUDE_PRICE = (2.00, 10.00)        # 입력·출력 100만 토큰당 달러 (Sonnet 5.5)

CLAUDE_SYSTEM = """당신은 일본어 영상의 한국어 자막 번역가입니다.
번호가 붙은 일본어 자막 줄을 받으면 각 줄을 자연스러운 한국어 자막으로 옮깁니다.

규칙:
- 줄 수와 번호를 그대로 유지합니다. 줄을 합치거나 나누지 않습니다. 한 줄의 말이 다음 줄로 이어져도 그 줄에 해당하는 부분만 옮깁니다. 한 줄에 두 사람의 말이 섞여 있어도 나누지 말고 그 줄 안에서 함께 옮깁니다.
- 답의 각 줄 head 에는 그 번호 일본어 줄의 처음 다섯 글자를 그대로 적습니다 (번호가 밀리지 않았는지 확인용).
- 자막답게 짧고 읽기 쉽게, 실제 한국 사람이 말하는 구어체로 씁니다. 직역투("~라고 하는 것입니다")는 피합니다.
- 화자의 말투를 살립니다: 존댓말·반말, 격식, 감정, 말버릇. 같은 사람의 말투는 앞뒤 줄과 일관되게 유지합니다.
- 인물·지명·작품 이름은 한국에서 통용되는 표기를 쓰고, 한 번 정한 표기는 계속 같게 씁니다.
- 일본어 받아쓰기는 음성 인식이라 동음이의어 오류(예: 傷害/障害)나 빠진 글자가 있을 수 있습니다. 앞뒤 맥락으로 원래 뜻을 짐작해 번역합니다.
- 뜻이 안 통하는 단어는 비슷한 소리의 말 중 맥락에 맞는 것으로 읽습니다(예: 요리하는 장면의 "玉ねぎを着ってください" → 切って "양파를 썰어 주세요"). 소리만 비슷한 엉뚱한 단어로 옮기지 않습니다. 끝내 짐작이 안 되면 앞뒤 흐름에 맞는 짧은 말로 둡니다.
- 한 문장이 여러 줄로 쪼개져 있으면 한국어 어순에 맞게 앞뒤 줄에 자연스럽게 나눠 담습니다. 어미나 단어 끝 한두 글자만 있는 조각 줄은 그 글자만 따로 옮기지 말고, 앞 줄과 이어지는 말로 처리합니다.
- 영어 등 다른 언어로 된 줄(노래 가사 등)도 똑같이 자연스러운 한국어로 옮깁니다.
- "えー", "あの" 같은 군말만 있는 줄은 "음", "저기"처럼 짧게 옮깁니다. 빈 문자열로 두지 않습니다.
- 설명, 주석, 괄호 속 원문, "(고개 숙이며)" 같은 지문은 붙이지 않습니다. 들리는 말만 옮깁니다.
- "용어집"이 주어지면 그 표기를 그대로 씁니다. "지난 번역에서 쓴 표기"는 같은 이름일 때 표기를 맞추는 참고입니다. "사용자가 고친 번역"이 주어지면 그 말투와 표기를 따릅니다.
- 답의 terms 에는 이번에 번역한 줄에 나온 고유명사(사람 이름·별명·호칭이 붙은 이름, 지명, 작품·게임·기술 이름, 회사·상품 이름)를 받아쓰기 원문에 적힌 그대로의 일본어와 정한 한국어 표기 쌍으로 넣습니다. 일반 단어나 받아쓰기가 잘못 들은 것으로 보이는 말은 넣지 않고, 없으면 빈 배열로 둡니다."""

TERMS_SCHEMA = {"type": "array", "items": {
    "type": "object", "properties": {"ja": {"type": "string"}, "ko": {"type": "string"}},
    "required": ["ja", "ko"], "additionalProperties": False}}
LINES_SCHEMA = {"type": "object", "properties": {
    "lines": {"type": "array", "items": {
        "type": "object", "properties": {"n": {"type": "integer"}, "head": {"type": "string"},
                                         "ko": {"type": "string"}},
        "required": ["n", "head", "ko"], "additionalProperties": False}},
    "terms": TERMS_SCHEMA},
    "required": ["lines"], "additionalProperties": False}


class Memory:
    """번역 기억 (%APPDATA%\\JPSubtitle\\memory.json). 영상을 만들수록 쌓여 다음 번역에 쓰인다.
    terms: 고유명사 표기 {일본어: {ko, n=나온 횟수, user=사용자가 정함}} — 번역할 때 Claude 가 알려 준 것을 모으고,
           그 일본어가 이번 줄에 실제로 있을 때만 '용어집'으로 같이 보낸다 (처음 정한 표기를 계속 씀).
    fixes: 사용자가 [자막 고치기]에서 고친 줄 {ja, old, ko} — 비슷한 줄을 옮길 때 '사용자가 고친 번역'으로 같이 보낸다.
    이 컴퓨터에만 저장한다. 보낼 때도 이번 대사에 나온 말과 관련된 것만."""
    MAX_TERMS = 3000
    MAX_FIXES = 600

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            d = {}
        self.terms = d.get("terms") or {}
        self.fixes = d.get("fixes") or []

    def save(self):
        with self.lock:
            data = {"terms": self.terms, "fixes": self.fixes}
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)
            except OSError:
                pass

    def learn_terms(self, pairs, text):
        """Claude 가 알려 준 고유명사 표기를 모은다. 이번 줄에 실제로 있는 일본어만 (엉뚱한 것 방지)."""
        changed = False
        with self.lock:
            for x in pairs or []:
                try:
                    ja, ko = str(x["ja"]).strip(), str(x["ko"]).strip()
                except Exception:
                    continue
                if not (2 <= len(ja) <= 20 and 1 <= len(ko) <= 30) or ja not in text or ja == ko:
                    continue
                t = self.terms.get(ja)
                if t is None:
                    self.terms[ja] = {"ko": ko, "n": 1, "user": False, "at": time.time()}
                elif t["ko"] == ko:
                    t["n"] += 1
                    t["at"] = time.time()
                else:
                    continue            # 이미 정한 표기가 있으면 그대로 (사용자가 바꾸면 그게 이김)
                changed = True
            if len(self.terms) > self.MAX_TERMS:
                keep = sorted(self.terms.items(), key=lambda kv: (kv[1].get("user"), kv[1]["n"], kv[1]["at"]))
                self.terms = dict(keep[len(self.terms) - self.MAX_TERMS:])
        if changed:
            self.save()

    def set_term(self, ja, ko):
        ja, ko = ja.strip(), ko.strip()
        with self.lock:
            if not ko:
                self.terms.pop(ja, None)
            elif ja:
                old = self.terms.get(ja, {})
                self.terms[ja] = {"ko": ko, "n": old.get("n", 0), "user": True, "at": time.time()}
        self.save()

    def add_fix(self, ja, old, ko):
        ja, ko = ja.strip(), ko.strip()
        if not ja or not ko or ko == (old or "").strip():
            return
        with self.lock:
            self.fixes = [x for x in self.fixes if x["ja"] != ja]
            self.fixes.append({"ja": ja, "old": (old or "").strip(), "ko": ko, "at": time.time()})
            self.fixes = self.fixes[-self.MAX_FIXES:]
        self.save()

    def hints(self, text, max_terms=40, max_fixes=8):
        """이번에 보낼 용어집·고친 예. text = 이번 묶음(+앞뒤) 일본어."""
        with self.lock:
            terms = [(ja, t) for ja, t in self.terms.items() if ja in text]
            terms.sort(key=lambda kv: (not kv[1].get("user"), -len(kv[0])))
            terms = [(ja, t["ko"], bool(t.get("user"))) for ja, t in terms[:max_terms]]
            grams = {text[i:i + 2] for i in range(len(text) - 1)}
            scored = []
            for k, x in enumerate(self.fixes):
                j = x["ja"]
                g = {j[i:i + 2] for i in range(len(j) - 1)}
                score = len(g & grams) / max(1, len(g))
                if j in text:
                    score = 2.0
                if score >= 0.5:
                    scored.append((score, k, x))
            scored.sort(key=lambda s: (-s[0], -s[1]))
            fixes = [(x["ja"], x["ko"]) for _, _, x in scored[:max_fixes]]
            if len(fixes) < 3:          # 관련 있는 게 적으면 최근에 고친 것 몇 개 (말투 참고)
                for x in reversed(self.fixes[-6:]):
                    if len(fixes) >= 3:
                        break
                    if (x["ja"], x["ko"]) not in fixes:
                        fixes.append((x["ja"], x["ko"]))
        return terms, fixes


SCAN_SYSTEM = """당신은 일본어 영상의 한국어 자막 번역을 준비하는 감수자입니다.
영상 전체의 일본어 받아쓰기(음성 인식이라 잘못 들은 말이 섞여 있음)를 읽고, 번역가가 참고할 메모를 만듭니다.
- summary: 어떤 영상인지(장르·상황), 등장인물과 관계, 누가 누구에게 존댓말/반말을 쓰는지, 말버릇·캐릭터 말투를 한국어 3~6문장으로.
- terms: 고유명사(사람 이름·별명, 지명, 작품·게임·기술·상품·회사 이름)를 받아쓰기에 적힌 그대로의 일본어와 자연스러운 한국어 표기로. 일반 단어는 넣지 않습니다.
- misheard: 받아쓰기가 잘못 들은 것이 거의 확실한 말을, 적힌 그대로(heard)와 원래 말로 보이는 일본어(meant)로. 앞뒤 맥락으로 확신할 수 있는 것만 넣고, 애매하면 넣지 않습니다."""

SCAN_SCHEMA = {"type": "object", "properties": {
    "summary": {"type": "string"},
    "terms": TERMS_SCHEMA,
    "misheard": {"type": "array", "items": {
        "type": "object", "properties": {"heard": {"type": "string"}, "meant": {"type": "string"}},
        "required": ["heard", "meant"], "additionalProperties": False}}},
    "required": ["summary", "terms", "misheard"], "additionalProperties": False}

MEMORY_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "JPSubtitle", "memory.json")
_memory = None


_HEAD_DROP = re.compile(r"[\s、。，,.!?！？…・「」『』（）()〜~ー\-]")


def head_ok(head, ja):
    """답이 적은 원문 앞 글자가 그 줄의 앞부분과 맞는지 (조금 달라도 앞 2글자가 줄 앞 8글자 안에 있으면 맞다고 봄)."""
    h = _HEAD_DROP.sub("", str(head or ""))
    j = _HEAD_DROP.sub("", ja or "")
    if not h or not j:
        return True             # 적지 않았거나 군말뿐인 줄 → 확인 못 함, 믿는다
    return h[:2] in j[:8] or j[:2] in h[:8]


def _grams(t):
    t = _HEAD_DROP.sub("", t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def repeated_lines(lines, batch, before, limit=15):
    """이번 묶음 줄과 같거나 비슷한, 앞에서 이미 번역된 줄 (앞 장면에 이미 보이는 줄은 빼고).
    노래 후렴·말버릇이 반복될 때 번역이 매번 달라지지 않게."""
    skip = set(before) | set(batch)
    done = [(k, _grams(lines[k].ja)) for k in range(batch[0]) if k not in skip and (lines[k].ko or "").strip()
            and len(_HEAD_DROP.sub("", lines[k].ja)) >= 4]
    out, seen = [], set()
    for j in batch:
        g = _grams(lines[j].ja)
        if len(g) < 3:
            continue
        best, score = None, 0.0
        for k, gk in done:
            sc = len(g & gk) / max(len(g | gk), 1)
            if sc > score:
                best, score = k, sc
        if best is not None and score >= 0.5 and best not in seen:
            seen.add(best)
            out.append((lines[best].ja, lines[best].ko))
            if len(out) >= limit:
                break
    return out


def copy_of(tr):
    """번역기 사본 (동시에 따로 부를 때 카운터·상태가 섞이지 않게)."""
    import copy
    w = copy.copy(tr)
    w.tokens_in = w.tokens_out = 0
    w.last_fail = ""
    return w


def memory():
    """번역 기억 (앱 전체에서 하나). 시험할 땐 JPSUB_MEMORY=off 로 끔 → None."""
    global _memory
    if os.environ.get("JPSUB_MEMORY", "").lower() == "off":
        return None
    if _memory is None:
        _memory = Memory(os.environ.get("JPSUB_MEMORY") or MEMORY_PATH)
    return _memory


class ClaudeTranslator:
    """Claude API (Sonnet 5.5). 40줄씩 보내되, 앞 줄(원문+이미 번역한 한국어)과 뒤 줄을 맥락으로 같이 줘서
    말투·호칭·이름 표기를 영상 전체에서 맞춘다. 키를 비워 두면 환경 변수/로그인 정보를 쓴다."""
    name = "Claude"
    BATCH = 40
    CONTEXT_BEFORE = 10
    CONTEXT_AFTER = 5

    def __init__(self, key="", title=""):
        import anthropic
        self._anthropic = anthropic
        self.title = title
        self.client = anthropic.Anthropic(api_key=key.strip()) if key.strip() else anthropic.Anthropic()
        self.tokens_in = 0
        self.tokens_out = 0

    @property
    def cost_usd(self):
        return (self.tokens_in * CLAUDE_PRICE[0] + self.tokens_out * CLAUDE_PRICE[1]) / 1_000_000

    def _error(self, e):
        a = self._anthropic
        if isinstance(e, a.AuthenticationError):
            return TranslateError("Claude API 키가 맞지 않아요. 설정에서 키를 확인해 주세요.")
        if isinstance(e, a.PermissionDeniedError):
            return TranslateError("이 API 키로는 Claude 를 쓸 수 없어요 (권한 없음).")
        if isinstance(e, a.RateLimitError):
            return TranslateError("Claude 요청이 너무 많아요. 잠시 뒤 [번역] 을 다시 눌러 주세요.", retry=True)
        if isinstance(e, a.APIStatusError):
            if "credit balance" in str(e).lower():
                return TranslateError("Claude API 크레딧이 부족해요. Console → Billing 에서 충전해 주세요.")
            return TranslateError(f"Claude 오류 ({e.status_code})", retry=e.status_code >= 500)
        if isinstance(e, a.APIConnectionError):
            return TranslateError("인터넷 연결을 확인해 주세요 (Claude 에 연결 안 됨).", retry=True)
        if isinstance(e, TypeError) and "api_key" in str(e).lower():
            return TranslateError("Claude API 키가 없어요. 설정에서 키를 넣어 주세요.")
        return TranslateError(f"Claude 번역 오류: {e}")

    def check(self):
        """키 확인 (요금 안 드는 요청). 모델 표시 이름을 돌려준다."""
        try:
            return self.client.models.retrieve(CLAUDE_MODEL).display_name
        except Exception as e:      # noqa: BLE001
            raise self._error(e) from None

    def _call(self, prompt, schema, system=None):
        """요청 하나 → JSON dict, 실패하면 None (self.last_fail = refusal|format)."""
        try:
            r = self.client.beta.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",                       # 드물게 거절되면 서버가 다른 모델로 이어서
                system=system or CLAUDE_SYSTEM,
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as e:      # noqa: BLE001
            raise self._error(e) from None
        self.tokens_in += r.usage.input_tokens or 0
        self.tokens_out += r.usage.output_tokens or 0
        if r.stop_reason == "refusal":
            self.last_fail = "refusal"
            return None
        text = next((b.text for b in r.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError:
            self.last_fail = "format"
            return None
        self.last_fail = ""
        return data if isinstance(data, dict) else None

    RETRY_WAITS = (5, 20)      # 일시적 오류면 이만큼 쉬고 다시 (초). 예전엔 한 번 오류에 남은 번역이 전부 멈췄다

    def _call_retry(self, prompt, schema, system=None):
        for wait in (*self.RETRY_WAITS, None):
            try:
                return self._call(prompt, schema, system)
            except TranslateError as e:
                if wait is None or not getattr(e, "retry", False):
                    raise
                time.sleep(wait)

    def _ask(self, prompt, ids, src=None):
        """src: 번호 → 일본어 줄. 주면 답의 head(원문 앞 글자)가 그 번호 줄과 맞는지 보고, 안 맞는 줄은 버린다
        (한 줄을 둘로 나눠 옮기면서 뒤 번호가 한 칸씩 밀리는 일 방지 → 버린 줄은 다시 묻는다)."""
        data = self._call_retry(prompt, LINES_SCHEMA)
        self.last_shift = 0
        if data is None:
            return {}
        self.last_terms = data.get("terms") or []
        out = {}
        for x in data.get("lines", []):
            try:
                n = int(x["n"])
                if n not in ids:
                    continue
                if src and not head_ok(x.get("head", ""), src.get(n, "")):
                    self.last_shift += 1
                    continue
                out[n] = str(x["ko"]).strip()
            except (KeyError, TypeError, ValueError):
                pass
        return out

    FIRST_BATCH = 8     # 첫 묶음은 작게 → 번역 도중 바로 볼 때 첫 한국어 자막이 몇 초 만에 나옴

    def translate(self, lines, progress=None, cancel=None, only_missing=False):
        """only_missing: 아직 한국어가 없는 줄만 (목록의 [번역] — 지난번에 빠진 줄 채우기).
        끝나면 self.failed = 번역 못 한 줄 수, self.fail_reasons = 이유별 횟수."""
        self.failed = 0
        self.fail_reasons = {}
        self.last_fail = ""
        if only_missing:
            todo = [j for j, l in enumerate(lines) if not (l.ko or "").strip()]
            for a in range(0, len(todo), 10):          # 빠진 줄은 10줄씩 (앞뒤 맥락은 그대로 붙임)
                if cancel and cancel.is_set():
                    raise Cancelled()
                self._translate_batch(lines, todo[a:a + 10])
                if progress:
                    progress("translate", min(1.0, (a + 10) / len(todo)), lines[todo[min(a + 9, len(todo) - 1)]].ko)
            return
        n = len(lines)
        s0 = 0
        self.brief = None
        if n >= self.SCAN_MIN and os.environ.get("JPSUB_SCAN", "") != "off":
            # 영상 전체를 먼저 훑어 개요·이름 표기·잘못 들은 말을 정리 → 모든 묶음에 같이 보낸다.
            # 훑는 동안 첫 묶음은 바로 옮겨서 번역 중에 보는 사람이 기다리지 않게
            th = threading.Thread(target=self._scan, args=(lines,), daemon=True)
            th.start()
            s0 = min(n, self.FIRST_BATCH)
            self._translate_batch(lines, list(range(0, s0)))
            if progress:
                progress("translate", s0 / n, lines[s0 - 1].ko)
            while th.is_alive():
                if cancel and cancel.is_set():
                    raise Cancelled()
                th.join(0.5)
            ti, to = getattr(self, "scan_tokens", (0, 0))
            self.tokens_in += ti
            self.tokens_out += to
            if s0 >= n:
                return
        m = n - s0
        k = 1 if m < 2 * self.SECTION_MIN else min(self.PARALLEL, m // self.SECTION_MIN)
        if k <= 1:
            self._translate_range(lines, s0, n, progress and (lambda end: progress(
                "translate", min(1.0, end / n), lines[end - 1].ko)), cancel, first=(s0 == 0))
            return
        # 긴 영상은 k 덩어리로 나눠 동시에 (148분 1355줄: 차례로 5.2분). 덩어리마다 앞에서부터 차례로 옮기므로
        # 말투·호칭은 덩어리 안에서 이어지고, 맨 앞 덩어리는 예전처럼 처음부터 채워져 번역 중에도 바로 볼 수 있다
        import copy
        bounds = [s0 + round(m * q / k) for q in range(k + 1)]
        lock = threading.Lock()
        stop = threading.Event()
        done = [0] * k
        errors = []
        workers = []
        for q in range(k):
            w = copy.copy(self)
            w.failed, w.fail_reasons, w.last_fail = 0, {}, ""
            w.tokens_in = w.tokens_out = 0
            workers.append(w)

        class _Either:          # 사용자가 취소했거나 다른 덩어리가 오류로 멈췄으면 그만
            @staticmethod
            def is_set():
                return stop.is_set() or bool(cancel and cancel.is_set())

        def run(q):
            a, b = bounds[q], bounds[q + 1]

            def prog(end):
                with lock:
                    done[q] = end - a
                    if progress:
                        progress("translate", min(1.0, (s0 + sum(done)) / n), lines[end - 1].ko)
            try:
                workers[q]._translate_range(lines, a, b, prog, _Either, first=(q == 0 and s0 == 0))
            except BaseException as e:      # noqa: BLE001
                errors.append(e)
                stop.set()

        ts = [threading.Thread(target=run, args=(q,), daemon=True) for q in range(k)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        for w in workers:
            self.failed += w.failed
            self.tokens_in += w.tokens_in
            self.tokens_out += w.tokens_out
            for why, c in w.fail_reasons.items():
                self.fail_reasons[why] = self.fail_reasons.get(why, 0) + c
        if cancel and cancel.is_set():
            raise Cancelled()
        real = [e for e in errors if not isinstance(e, Cancelled)]
        if real:
            raise real[0]

    SCAN_MIN = 40       # 이보다 줄이 많으면 번역 전에 영상 전체를 훑는다
    SCAN_CHARS = 60000  # 훑을 때 보내는 최대 글자 수 (넘으면 고르게 골라서)

    def _scan(self, lines):
        """영상 전체 받아쓰기 → self.brief = {summary, terms[(ja,ko)], misheard[(heard,meant)]}. 실패해도 번역은 계속."""
        try:
            texts = [l.ja for l in lines]
            total = sum(len(t) + 1 for t in texts)
            if total > self.SCAN_CHARS:
                step = total / self.SCAN_CHARS
                texts = [texts[int(i * step)] for i in range(int(len(texts) / step))]
            full = "\n".join(l.ja for l in lines)
            w = copy_of(self)
            data = w._call("영상 전체 받아쓰기:\n" + "\n".join(texts), SCAN_SCHEMA, SCAN_SYSTEM)
            self.scan_tokens = (w.tokens_in, w.tokens_out)
            if not data:
                return
            terms = [(str(x.get("ja", "")).strip(), str(x.get("ko", "")).strip()) for x in data.get("terms") or []]
            terms = [(a, b) for a, b in terms if a and b and a in full]
            mis = [(str(x.get("heard", "")).strip(), str(x.get("meant", "")).strip()) for x in data.get("misheard") or []]
            mis = [(a, b) for a, b in mis if a and b and a != b and a in full]
            self.brief = {"summary": str(data.get("summary") or "").strip()[:800], "terms": terms[:200],
                          "misheard": mis[:100]}
            mem = memory()
            if mem is not None and terms:
                mem.learn_terms([{"ja": a, "ko": b} for a, b in terms if a not in dict(mis)], full)
        except TranslateError:
            pass
        except Exception:       # noqa: BLE001
            pass

    PARALLEL = 5        # 동시에 옮기는 덩어리 수 (claude -p 5개. 19분 399줄: 3개 60초 → 5개 46초)
    SECTION_MIN = 80    # 덩어리 하나가 이보다 짧아지게는 안 나눔 (줄). 160줄 미만은 하나로

    def _translate_range(self, lines, a, b, progress=None, cancel=None, first=True):
        """lines[a:b] 를 BATCH 줄씩 차례로. first: 맨 앞 묶음을 작게 (첫 자막이 빨리 나오게)."""
        if first and b - a > self.FIRST_BATCH:
            starts = [a] + list(range(a + self.FIRST_BATCH, b, self.BATCH))
        else:
            starts = list(range(a, b, self.BATCH))
        for k, i in enumerate(starts):
            if cancel and cancel.is_set():
                raise Cancelled()
            end = starts[k + 1] if k + 1 < len(starts) else b
            self._translate_batch(lines, list(range(i, end)))
            if progress:
                progress(end)

    def _translate_batch(self, lines, batch, depth=0):
        """연속된 줄 묶음 하나. 통째로 실패하면 반으로 나눠 다시 (일시적 오류·형식 오류 대비).
        Claude 가 내용을 이유로 거절하면 나누지 않고 일본어로 둔다."""
        n = len(lines)
        i, end = batch[0], batch[-1] + 1
        parts = []
        # 영상 제목은 보내지 않는다 (사용자 요청: 이 컴퓨터 밖으로는 번역할 대사만)
        before = range(max(0, i - self.CONTEXT_BEFORE), i)
        if before:
            parts.append("앞 장면 (참고용, 번역하지 마세요):\n" + "\n".join(
                f"{lines[j].ja}  →  {lines[j].ko}" if (lines[j].ko or "").strip() else lines[j].ja
                for j in before))      # 다른 덩어리가 아직 안 옮긴 줄은 일본어만
        after = range(end, min(n, end + self.CONTEXT_AFTER))
        mem = memory()
        here = "\n".join(lines[j].ja for j in batch)
        near = "\n".join(lines[j].ja for j in [*before, *batch, *after])
        brief = getattr(self, "brief", None)
        if brief:               # 영상 전체를 훑은 메모: 개요는 늘, 표기·잘못 들은 말은 이번 줄에 나온 것만
            if brief["summary"]:
                parts.insert(0, "영상 개요 (참고용):\n" + brief["summary"])
            bt = [(a, b) for a, b in brief["terms"] if a in near]
            if bt:
                parts.append("이 영상의 이름 표기 (그대로 맞추세요):\n" + "\n".join(f"{a} → {b}" for a, b in bt[:40]))
            bm = [(a, b) for a, b in brief["misheard"] if a in near]
            if bm:
                parts.append("받아쓰기가 잘못 들은 것으로 보이는 말 (원래 말로 읽고 번역하세요):\n" +
                             "\n".join(f"{a} → {b}" for a, b in bm[:30]))
        if mem is not None:     # 지난 영상들에서 배운 표기 · 사용자가 고친 번역 (이번 대사와 관련된 것만)
            terms, fixes = mem.hints(near)
            if brief:
                have = {a for a, _ in brief["terms"]}
                terms = [t for t in terms if t[2] or t[0] not in have]
            fixed = [(a, b) for a, b, u in terms if u]
            seen = [(a, b) for a, b, u in terms if not u]
            if fixed:
                parts.append("용어집 (사용자가 정한 표기, 그대로 쓰세요):\n" + "\n".join(f"{a} → {b}" for a, b in fixed))
            if seen:
                parts.append("지난 번역에서 쓴 표기 (같은 이름이면 이 표기로 맞추되, 받아쓰기가 잘못 들은 말이면 따르지 마세요):\n" +
                             "\n".join(f"{a} → {b}" for a, b in seen))
            if fixes:
                parts.append("사용자가 고친 번역 (참고용, 이런 말투·표기로 맞추세요):\n" +
                             "\n".join(f"{a}  →  {b}" for a, b in fixes))
        rep = repeated_lines(lines, batch, before)
        if rep:
            parts.append("앞에서 이미 옮긴 같은·비슷한 줄 (후렴·반복되는 말이면 같은 번역으로 맞추세요):\n" +
                         "\n".join(f"{a}  →  {b}" for a, b in rep))
        parts.append("번역할 줄:\n" + "\n".join(f"{j + 1}. {lines[j].ja}" for j in batch))
        if after:
            parts.append("뒤 장면 (참고용, 번역하지 마세요):\n" + "\n".join(lines[j].ja for j in after))
        parts.append(f"{batch[0] + 1}번부터 {batch[-1] + 1}번까지 {len(batch)}줄을 모두 번역하세요.")
        ids = {j + 1 for j in batch}
        self.last_terms = []
        src = {j + 1: lines[j].ja for j in batch}
        got = self._ask("\n\n".join(parts), ids, src)
        if self.last_shift >= 3:                        # 번호가 밀렸음 → 묶음을 한 번 더 (맞는 줄은 살림)
            again = self._ask("\n\n".join(parts), ids, src)
            if len(again) > len(got):
                got = again
        if mem is not None and self.last_terms:
            mem.learn_terms(self.last_terms, here)
        missing = ids - set(got)
        if missing and len(missing) < len(ids):       # 몇 줄 빠졌으면 그 줄만 다시 (앞 줄 맥락과 함께)
            ctx = [j for j in range(max(0, min(missing) - 1 - 4), max(missing)) if j + 1 not in missing]
            head = ("앞뒤 줄 (참고용, 번역하지 마세요):\n" + "\n".join(lines[j].ja for j in ctx[-8:]) + "\n\n") if ctx else ""
            retry = "\n".join(f"{j}. {lines[j - 1].ja}" for j in sorted(missing))
            got.update(self._ask(head + "번역할 줄:\n" + retry, missing, src))
        elif missing and self.last_fail != "refusal":  # 통째로 실패 → 한 번 더, 그래도 안 되면 반씩
            got = self._ask("\n\n".join(parts), ids, src)
            if not got and len(batch) > 5 and depth < 2 and self.last_fail != "refusal":
                h = len(batch) // 2
                self._translate_batch(lines, batch[:h], depth + 1)
                self._translate_batch(lines, batch[h:], depth + 1)
                return
        for j in batch:
            if got.get(j + 1):
                lines[j].ko = got[j + 1]
        left = sum(1 for j in batch if not (lines[j].ko or "").strip())
        if left:
            self.failed += left
            why = self.last_fail or "missing"
            self.fail_reasons[why] = self.fail_reasons.get(why, 0) + left


def find_claude_cli():
    import shutil
    p = shutil.which("claude")
    if p:
        return p
    p = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")
    return p if os.path.exists(p) else None


class ClaudeSubTranslator(ClaudeTranslator):
    """이 컴퓨터에 로그인된 Claude Code(claude -p)로 번역 → 사용자의 Claude 구독 사용량으로 처리, 추가 결제 없음.
    도구·설정·MCP 없이 번역만 하게 띄운다. 나눠 보내는 방식·맥락·빠진 줄 다시 묻기는 ClaudeTranslator 와 같다."""
    name = "Claude(구독)"

    def __init__(self, title=""):
        self.title = title
        self.cli = find_claude_cli()
        self.tokens_in = self.tokens_out = 0
        import tempfile
        self.cwd = tempfile.gettempdir()

    def _error(self, e):
        return e if isinstance(e, TranslateError) else TranslateError(f"Claude 번역 오류: {e}")

    def check(self):
        got = self._ask("번역할 줄:\n1. こんにちは\n1번을 번역하세요.", {1})
        if not got:
            raise TranslateError("Claude 가 답하지 않았어요.")
        return "Claude Sonnet 5.5 (내 구독)"

    def _call(self, prompt, schema, system=None):
        if not self.cli:
            raise TranslateError("Claude Code 를 찾지 못했어요. Claude Code 가 설치돼 있어야 해요.")
        cmd = [self.cli, "-p", "--model", CLAUDE_MODEL, "--output-format", "json", "--tools", "",
               "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "",
               "--system-prompt", system or CLAUDE_SYSTEM, "--json-schema", json.dumps(schema)]
        try:
            r = subprocess.run(cmd, input=prompt.encode("utf-8"), capture_output=True, timeout=300,
                               cwd=self.cwd, creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise TranslateError("Claude 가 너무 오래 답하지 않아요. 잠시 뒤 다시 해 주세요.", retry=True) from None
        except OSError as e:
            raise TranslateError(f"Claude Code 를 실행하지 못했어요 ({e})") from None
        out = r.stdout.decode("utf-8", "replace").strip()
        try:
            d = json.loads(out)
        except ValueError:
            err = (r.stderr.decode("utf-8", "replace") + out).lower()
            if "login" in err or "auth" in err:
                raise TranslateError("Claude Code 로그인이 필요해요. Claude Code 를 한 번 열어 로그인해 주세요.") from None
            raise TranslateError("Claude Code 응답을 읽지 못했어요.", retry=True) from None
        if d.get("is_error"):
            msg = str(d.get("result") or "").lower()
            status = d.get("api_error_status")
            if status == 429 or "limit" in msg:
                raise TranslateError("Claude 구독 사용량 한도에 걸렸어요. 한도가 풀린 뒤 목록의 [번역] 을 눌러 주세요.")
            if status in (401, 403) or "login" in msg or "auth" in msg:
                raise TranslateError("Claude Code 로그인이 필요해요. Claude Code 를 한 번 열어 로그인해 주세요.")
            raise TranslateError(f"Claude 오류: {d.get('result') or d.get('subtype')}", retry=True)
        u = d.get("usage") or {}
        self.tokens_in += (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        self.tokens_out += u.get("output_tokens") or 0
        data = d.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(d.get("result") or "")
            except ValueError:
                data = None
        if not isinstance(data, dict):
            self.last_fail = "refusal" if d.get("stop_reason") == "refusal" else "format"
            return None
        self.last_fail = ""
        return data


# ---------------------------------------------------------------- 자막 파일
def fmt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(path, lines, mode="ko"):
    """mode: ko = 한국어만, both = 한국어 + 아래 작게 일본어, ja = 일본어만."""
    out = []
    for i, ln in enumerate(lines, 1):
        if mode == "ja" or not ln.ko:
            text = ln.ja
        elif mode == "both":
            text = f"{ln.ko}\n<font size=\"14\" color=\"#bbbbbb\">{ln.ja}</font>"
        else:
            text = ln.ko
        out.append(f"{i}\n{fmt_time(ln.start)} --> {fmt_time(ln.end)}\n{text}\n")
    with open(path, "w", encoding="utf-8-sig") as f:     # BOM: 팟플레이어 한글 깨짐 방지
        f.write("\n".join(out))


# ---------------------------------------------------------------- 전체 흐름
def translate_keep(job, translator, prog=None, cancel=None):
    """번역. 중간에 멈춰도(사용량 한도·연결 오류 등) 받아쓴 자막과 번역된 앞부분은 버리지 않는다
    (예전엔 작업 전체가 오류로 끝나 자막 파일도 안 생겼다)."""
    try:
        translator.translate(job.lines, prog, cancel)
        job.translated = True
        n = getattr(translator, "failed", 0)
        if n:
            job.warn = f"{n}줄은 번역이 안 돼서 원문 그대로 남았어요"
    except TranslateError as e:
        job.translated = False
        job.warn = str(e)


def run_job(job, translator=None, srt_mode="ko", progress=None, cancel=None, tmp_root=None):
    """링크 하나를 끝까지 처리. 소리를 먼저 받아 받아쓰기를 시작하고, 영상은 옆에서 같이 받는다."""
    import tempfile
    prog = progress or (lambda *a: None)

    prog("probe", 0, "영상 정보 확인 중…")
    info = probe(job.url)
    job.title = info.get("title") or "video"
    job.video_id = info.get("id") or ""
    job.duration = float(info.get("duration") or 0)
    base = safe_name(job.title)
    os.makedirs(job.out_dir, exist_ok=True)

    # 소리를 먼저 받고 (작아서 금방), 받아쓰기하는 동안 영상을 옆에서 받는다.
    # 유튜브는 같은 영상을 동시에 둘 받으면 거부(403)할 수 있어 받기는 한 번에 하나씩.
    # 받은 소리 파일은 받아쓰기가 끝날 때까지 둔다 (노래면 원래 음질로 목소리를 뽑음)
    tmpd = tempfile.TemporaryDirectory(dir=tmp_root)
    prog("audio", 0, "소리 받는 중…")
    apath = download_audio(job.url, tmpd.name, prog, cancel)
    audio = load_audio(apath)
    if not job.duration:
        job.duration = len(audio) / SAMPLE_RATE

    vid_result = {}

    def get_video():
        try:
            vid_result["path"] = download_video(job.url, job.out_dir, base, None, cancel)
        except Exception as e:      # noqa: BLE001
            vid_result["error"] = e

    vt = threading.Thread(target=get_video, daemon=True)
    vt.start()

    prog("asr", 0, "받아쓰기 준비 중… (처음엔 조금 걸려요)")
    with ASR_LOCK:
        try:
            job.lines = transcribe(audio, hint=job.title, progress=prog, cancel=cancel, media=apath)
        finally:
            unload_model()
            tmpd.cleanup()
    if not job.lines:
        raise RuntimeError("말소리를 찾지 못했어요. 음악만 있는 영상일 수 있어요.")

    if translator is not None:
        prog("translate", 0, f"{translator.name} 로 번역 중…")
        translator.title = job.title
        translate_keep(job, translator, prog, cancel)

    prog("video", 0, "영상 마저 받는 중…")
    while vt.is_alive():
        if cancel and cancel.is_set():
            raise Cancelled()
        vt.join(0.2)
    if "error" in vid_result:
        raise vid_result["error"]
    job.video_path = vid_result["path"]
    job.srt_path = os.path.splitext(job.video_path)[0] + ".srt"
    write_srt(job.srt_path, job.lines, srt_mode if any(l.ko for l in job.lines) else "ja")   # 번역된 줄만 한국어
    prog("done", 1, "완료")
    return job


# ---------------------------------------------------------------- 내 컴퓨터의 영상 파일
MEDIA_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv", ".ts", ".m2ts", ".m4v",
              ".mpg", ".mpeg", ".3gp", ".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus"}


def is_media_file(path):
    return os.path.isfile(path) and os.path.splitext(path)[1].lower() in MEDIA_EXTS


def file_srt_path(video_path, ours=()):
    """영상 옆, 같은 이름 .srt (팟플레이어가 저절로 불러옴).
    이미 다른 자막이 있으면 덮어쓰지 않고 '이름.ko.srt' 로 (팟플레이어는 이것도 불러옴)."""
    base = os.path.splitext(video_path)[0]
    p = base + ".srt"
    if not os.path.exists(p) or os.path.normcase(p) in {os.path.normcase(o) for o in ours}:
        return p
    return base + ".ko.srt"


def run_file_job(job, translator=None, srt_mode="ko", progress=None, cancel=None, ours=()):
    """내 컴퓨터에 있는 영상 파일 하나: 소리 꺼내기 → 받아쓰기 → 번역 → 영상 옆에 .srt.
    원래 영상은 옮기거나 고치지 않는다."""
    import hashlib
    prog = progress or (lambda *a: None)
    path = os.path.abspath(job.video_path)
    if not os.path.isfile(path):
        raise RuntimeError("영상 파일을 찾지 못했어요. 옮겨졌거나 지워졌을 수 있어요.")
    job.video_path = path
    stem = os.path.splitext(os.path.basename(path))[0]
    job.title = job.title or stem
    job.video_id = job.video_id or "file-" + hashlib.sha1(os.path.normcase(path).encode("utf-8")).hexdigest()[:12]
    job.srt_path = file_srt_path(path, ours)
    # 자막을 쓸 수 있는 폴더인지 먼저 (받아쓰기 다 하고 나서 실패하면 아까우니까)
    try:
        with open(job.srt_path, "a", encoding="utf-8"):
            pass
        if os.path.getsize(job.srt_path) == 0:
            os.remove(job.srt_path)
    except OSError:
        raise RuntimeError("이 영상이 있는 폴더에는 자막을 저장할 수 없어요. 영상을 다른 폴더(예: 바탕화면)로 옮긴 뒤 다시 해 주세요.")

    prog("audio", 0, "영상에서 소리를 꺼내는 중…")
    try:
        audio = load_audio(path)
    except subprocess.CalledProcessError:
        raise RuntimeError("이 파일에서 소리를 꺼내지 못했어요. 소리가 없거나 망가진 파일일 수 있어요.")
    if cancel and cancel.is_set():
        raise Cancelled()
    if len(audio) < SAMPLE_RATE:
        raise RuntimeError("이 파일에는 소리가 거의 없어요.")
    job.duration = len(audio) / SAMPLE_RATE
    prog("audio", 1, "")

    # 파일 이름에 일본어가 있으면 받아쓰기 힌트로 (VID_1234 같은 이름은 오히려 방해라서 안 씀)
    hint = stem if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", stem) else ""
    prog("asr", 0, "받아쓰기 준비 중… (처음엔 조금 걸려요)")
    with ASR_LOCK:
        try:
            job.lines = transcribe(audio, hint=hint, progress=prog, cancel=cancel, media=path)
        finally:
            unload_model()
    if not job.lines:
        raise RuntimeError("말소리를 찾지 못했어요. 음악만 있는 영상일 수 있어요.")

    if translator is not None:
        prog("translate", 0, f"{translator.name} 로 번역 중…")
        translator.title = job.title
        translate_keep(job, translator, prog, cancel)

    write_srt(job.srt_path, job.lines, srt_mode if any(l.ko for l in job.lines) else "ja")   # 번역된 줄만 한국어
    prog("done", 1, "완료")
    return job
