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
import sys
import threading
import time
import urllib.parse
import uuid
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


_SAVE_LOCK = threading.Lock()


def save_json_file(path, data, indent=None, wait=3.0):
    """JSON 을 임시 파일에 쓰고 바꿔치기. 여러 스레드가 동시에 불러도 되고 (한 번에 하나씩, 임시 파일 이름도 따로),
    백신 검사나 읽는 중이라 잠깐 막히면 wait 초까지 다시 해 본다. 그래도 안 되면 OSError."""
    path = str(path)
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    end = time.monotonic() + wait
    with _SAVE_LOCK:
        while True:
            tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp, path)
                return
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                if time.monotonic() >= end:
                    raise
                time.sleep(0.1)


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


_IMP_HOSTS = set()      # 브라우저인 척해야 영상을 내주는 사이트 (한 번 겪으면 그 뒤로는 처음부터)


def _host(url):
    return urllib.parse.urlsplit(url or "").hostname or ""


def _needs_impersonate(err):
    return "impersonat" in str(err).lower()


def ydl_opts(url=None, **extra):
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
         "ffmpeg_location": FFMPEG}
    d = _deno_path()
    if d:
        o["js_runtimes"] = {"deno": {"path": d}}
    if url and _host(url) in _IMP_HOSTS:
        # 일부 사이트(클라우드플레어 등)는 브라우저가 아니면 막음 → curl_cffi 로 크롬인 척 (yt-dlp[curl-cffi])
        from yt_dlp.networking.impersonate import ImpersonateTarget
        o["impersonate"] = ImpersonateTarget()
        o["extractor_args"] = {"generic": {"impersonate": [""]}}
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
    for attempt in range(2):
        try:
            with yt_dlp.YoutubeDL(ydl_opts(url, logger=_QuietLogger())) as y:
                info = y.extract_info(url, download=False)
            break
        except yt_dlp.utils.DownloadError as e:
            if attempt == 0 and _needs_impersonate(e) and _host(url) not in _IMP_HOSTS:
                _IMP_HOSTS.add(_host(url))          # 브라우저인 척하고 한 번 더
                continue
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
        for attempt in range(2):
            opts = ydl_opts(url, format=fmt, logger=_QuietLogger(), concurrent_fragment_downloads=4,
                            progress_hooks=[_ydl_hook(progress, stage, cancel)], **extra)
            try:
                with yt_dlp.YoutubeDL(opts) as y:
                    info = y.extract_info(url, download=True)
                    return info, y.prepare_filename(info)
            except Cancelled:
                raise
            except yt_dlp.utils.DownloadError as e:
                if isinstance((getattr(e, "exc_info", None) or (None, None))[1], Cancelled):
                    raise Cancelled()
                last = e
                if attempt == 0 and _needs_impersonate(e) and _host(url) not in _IMP_HOSTS:
                    _IMP_HOSTS.add(_host(url))      # 브라우저인 척하고 같은 방식으로 한 번 더
                    continue
                break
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
            lm = sys.modules.get("local_mt")
            if lm is not None:      # 켜 둔 번역 프로그램(그래픽카드 메모리 약 6GB)을 먼저 끈다 — 8GB 그래픽카드에서 받아쓰기가 CPU 로 밀리지 않게
                lm.shutdown()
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


# 받아쓴 말이 되풀이되면(웃음·비명·감탄 등) 온도를 올려 가며 다시 받아쓴다. 기본값(0.2씩 6번)은 반복되는 소리에서 3배 넘게 느려짐
# → 4번으로. 사람 자막과 비교: 실패한 조각 9개를 16번씩 되풀이해도 틀린 글자 수가 같고(-10 ± 47자), 반복되는 소리에서 25% 빠름.
# 마지막 1.0 을 빼면 확실히 나빠지고(+230~370자), 아예 다시 안 하면 콩트·클립 오류가 18 → 31% 로 뜀 → 빼지 말 것
RETRY_TEMPS = [0.0, 0.2, 0.6, 1.0]
STATS = {"audio": 0.0, "busy": 0.0, "pieces": 0, "retried": 0}     # 받아쓰기 속도 기록용 (timing.txt)


def transcribe(audio, hint="", progress=None, cancel=None, media=None, lang=None):
    """media: 원래 영상·소리 파일 (예전 노래 목소리 뽑기용, 지금은 안 씀 — 부르는 쪽 호환용으로 남김).
    lang: 이미 아는 언어 ("ja"/"en") — 조각씩 받아쓸 때 첫 조각에서 정한 걸 계속 쓴다."""
    model = get_model()
    t0 = time.perf_counter()
    lang = lang or detect_lang(model, audio)
    if lang != "ja" and hint and _ja(hint):
        hint = ""                                       # 일본어 제목은 영어 받아쓰기를 일본어 쪽으로 끌어당김
    opts = dict(language=lang, beam_size=5,
                condition_on_previous_text=False,       # 같은 말 반복(환각) 줄이기
                initial_prompt=hint or None,            # 영상 제목 → 이름·한자(傷害/障害 같은 동음이의어) 힌트
                # turbo 모델의 문장 시간은 1초 단위로 뭉개져 대사보다 최대 0.85초 일찍 뜸 →
                # 단어마다 시간을 재서 첫 단어가 나올 때 띄운다
                word_timestamps=True, temperature=RETRY_TEMPS)
    lines = _listen(model, audio, opts, progress, cancel)
    # 그래도 소리가 큰데 줄이 없는 5초 넘는 구간이 남으면 (Whisper 가 30초 창 하나를 통째로 건너뛰는 경우) 다시 들어 봄
    lines += _relisten(model, audio, lines, opts, cancel)
    STATS["audio"] += len(audio) / SAMPLE_RATE
    STATS["busy"] += time.perf_counter() - t0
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
    retried = set()
    STATS["pieces"] += len(clips) // 2
    for s in segs:
        if cancel and cancel.is_set():
            raise Cancelled()
        if s.temperature and s.seek not in retried:
            retried.add(s.seek)
            STATS["retried"] += 1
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
    """번역이 안 될 때 (모델 받기 실패·번역 프로그램이 멈춤 등). retry=True: 잠깐 뒤 다시 하면 될 수도 있음."""
    def __init__(self, msg, retry=False):
        super().__init__(msg)
        self.retry = retry


class Memory:
    """번역 기억 (%APPDATA%\\JPSubtitle\\memory.json). 영상을 만들수록 쌓여 다음 번역에 쓰인다.
    terms: 고유명사 표기 {일본어: {ko, n, user=사용자가 정함}} — 용어집. 그 일본어가 이번 줄에 있으면
           번역 모델에 '이렇게 옮기라'고 같이 준다 (예전 Claude 번역 때 모은 표기도 남아 있음).
    fixes: 사용자가 [자막 고치기]에서 고친 줄 {ja, old, ko}.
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
                save_json_file(self.path, data, indent=1, wait=1.0)
            except OSError:
                pass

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


MEMORY_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "JPSubtitle", "memory.json")
_memory = None


def memory():
    """번역 기억 (앱 전체에서 하나). 시험할 땐 JPSUB_MEMORY=off 로 끔 → None."""
    global _memory
    if os.environ.get("JPSUB_MEMORY", "").lower() == "off":
        return None
    if _memory is None:
        _memory = Memory(os.environ.get("JPSUB_MEMORY") or MEMORY_PATH)
    return _memory


# ---------------------------------------------------------------- 자막 파일
def fmt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


SHOW_CHARS = 36     # 한 번에 띄우는 한국어 글자 수가 이보다 많거나
SHOW_SECS = 7.0     # 이보다 오래 떠 있으면 나눠서 띄움
_CLAUSE = re.compile(r"(고|며|면|지만|는데|은데|ㄴ데|인데|아서|어서|여서|해서|니까|으니|때문에|경우|경우에|다고|라고|도록|려고|다가|거나|든지|때|후에|전에|위해|따라|대해|관해|통해)$")
_PARTICLE = re.compile(r"(은|는|이|가|을|를|에|에서|에게|로|으로|와|과|도|까지|부터)$")

_HOLD = re.compile(r"^(.*의|이|그|저|이번|이런|그런|저런|이러한|그러한|어떤|모든|각|구|현|신|전|및|또는|또한|한|안|못|더|가장|매우|"
                   r"같은|.*[한된될할던인운은는]|제\d+)$")                       # 뒷말을 꾸미는 말 → 이 뒤에선 되도록 안 끊음
_BOUND = re.compile(r"^(있|없|않|못하|수 |것|거[예죠라]|게 |때|때문|할 수|하는 것|한 것|합니다|됩니다|하겠|싶|보[이입]|이라|라고|등[을의 ]|등$|및 |중)")   # 앞말에 붙는 말


def split_ko(text, secs):
    """긴 한국어 자막을 자연스러운 곳(문장부호 > 이어 주는 말 > 조사)에서 나눈다. 짧으면 [text] 그대로."""
    text = text.strip()
    if len(text) <= SHOW_CHARS and secs <= SHOW_SECS:
        return [text]
    n = max(-(-len(text) // SHOW_CHARS), -(-secs // SHOW_SECS))
    n = int(min(n, len(text) // 12, secs // 2))       # 너무 짧은 조각·너무 빨리 지나가는 조각은 안 만듦
    if n < 2:
        return [text]
    size, out, at = len(text) / n, [], 0
    for k in range(1, n):
        want, best = size * k, None
        for i in range(at + 8, len(text) - 7):
            if text[i] != " " or abs(i - want) > size * 0.45:
                continue
            word = text[at:i].rsplit(" ", 1)[-1]
            bonus = 0.45 if word[-1] in ",.?!…" else 0.28 if _CLAUSE.search(word) else 0.1 if _PARTICLE.search(word) else 0
            if _BOUND.match(text[i + 1:]):
                bonus -= 0.4
            elif bonus < 0.2 and _HOLD.match(word) and not re.search(r"(에는|에서는|로는|[가-힣]{2,}(자|들|부|법)는|것은)$", word):
                bonus -= 0.25
            score = abs(i - want) / size - bonus
            if best is None or score < best[0]:
                best = (score, i)
        if best:
            out.append(text[at:best[1]].strip())
            at = best[1] + 1
    return out + [text[at:].strip()]


def show_lines(lines):
    """화면에 띄울 줄. 번역은 문장 통째로 하고(그래야 자연스러움) 띄울 때만 나눈다 — 저장된 줄은 그대로.
    나뉜 시각은 글자 수에 비례해서."""
    out = []
    for l in lines:
        parts = split_ko(l.ko or "", l.end - l.start)
        if len(parts) < 2:
            out.append(l)
            continue
        total, t, dur = sum(map(len, parts)), l.start, l.end - l.start
        for i, p in enumerate(parts):
            e = l.end if i == len(parts) - 1 else round(t + dur * len(p) / total, 2)
            out.append(Line(t, e, l.ja, p))
            t = e
    return out


def write_srt(path, lines, mode="ko"):
    """mode: ko = 한국어만, both = 한국어 + 아래 작게 일본어, ja = 일본어만."""
    out = []
    for i, ln in enumerate(lines if mode == "ja" else show_lines(lines), 1):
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
    """번역. 중간에 멈춰도(그래픽카드 메모리 부족 등) 받아쓴 자막과 번역된 앞부분은 버리지 않는다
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
