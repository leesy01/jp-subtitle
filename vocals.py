"""노래에서 목소리만 뽑기 (반주 빼기) — 노래 받아쓰기가 훨씬 정확해진다 (사람 가사 자막 3곡: 틀린 글자 26% → 16~19%).

- 모델: Kim_Vocal_2 (UVR 의 MDX-Net 보컬 모델, 공개 모델). 그래픽카드로 1분에 약 4초.
- 그래픽카드는 DirectML 판 onnxruntime 으로 쓴다. faster-whisper 가 쓰는 보통 onnxruntime 과 이름이 같아서
  섞이면 안 되므로 따로 폴더에 받아 두고 (%LOCALAPPDATA%\\JPSubtitle\\vocals), 별도 프로세스에서만 불러온다.
- 부품·모델은 처음 노래를 만났을 때 한 번 받는다 (약 90MB). 뭐든 실패하면 None → 원래대로 받아쓴다.
- 소리는 이 컴퓨터 밖으로 나가지 않는다 (받는 건 부품과 모델 파일뿐).
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

import numpy as np

DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "JPSubtitle" / "vocals"
ORT_DIR = DIR / "ort"
MODEL = DIR / "Kim_Vocal_2.onnx"
MODEL_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/Kim_Vocal_2.onnx"
MODEL_SHA256 = "ce74ef3b6a6024ce44211a07be9cf8bc6d87728cc852a68ab34eb8e58cde9c8b"
ORT_PKG = "onnxruntime-directml==1.24.4"
NO_WINDOW = 0x08000000
SR = 44100

_setup_lock = threading.Lock()
_broken = False          # 이번에 켜져 있는 동안 준비에 실패했으면 다시 시도 안 함


def _python():
    py = Path(sys.executable)
    if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
        py = py.with_name("python.exe")
    return str(py)


def ready():
    return (ORT_DIR / "onnxruntime" / "__init__.py").exists() and MODEL.exists()


def setup(progress=None):
    """부품·모델이 없으면 받는다. 성공하면 True."""
    global _broken
    with _setup_lock:
        if ready():
            return True
        if _broken:
            return False
        try:
            DIR.mkdir(parents=True, exist_ok=True)
            if progress:
                progress("노래용 부품 받는 중 (처음 한 번, 약 90MB)…")
            if not (ORT_DIR / "onnxruntime" / "__init__.py").exists():
                tmp = DIR / "ort.tmp"
                subprocess.run([_python(), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                                "--no-deps", "--target", str(tmp), ORT_PKG],
                               capture_output=True, timeout=900, creationflags=NO_WINDOW, check=True)
                if ORT_DIR.exists():
                    import shutil
                    shutil.rmtree(ORT_DIR, ignore_errors=True)
                tmp.rename(ORT_DIR)
            if not MODEL.exists():
                part = MODEL.with_suffix(".part")
                h = hashlib.sha256()
                with urllib.request.urlopen(MODEL_URL, timeout=60) as r, open(part, "wb") as f:
                    while chunk := r.read(1 << 20):
                        h.update(chunk)
                        f.write(chunk)
                if h.hexdigest() != MODEL_SHA256:
                    part.unlink(missing_ok=True)
                    raise RuntimeError("모델 파일이 예상과 달라요")
                part.rename(MODEL)
            return ready()
        except Exception:       # noqa: BLE001 — 노래 분리는 덤: 실패해도 받아쓰기는 계속
            _broken = True
            return False


def separate(audio16k=None, media=None, start=0.0, end=None, progress=None, cancel=None):
    """목소리만 남긴 16kHz 모노 소리 (start~end 구간). 실패하면 None.
    media(원래 영상·소리 파일)가 있으면 거기서 원래 음질로 뽑는다 (16kHz 모노보다 정확함)."""
    from engine import FFMPEG, SAMPLE_RATE
    if not setup(progress):
        return None
    with tempfile.TemporaryDirectory(prefix="jpsub_voc_") as tmp:
        src, dst, out16 = Path(tmp, "in.f32"), Path(tmp, "out.f32"), Path(tmp, "out16.f32")
        try:
            if media and os.path.isfile(media):
                cmd = [FFMPEG, "-v", "error", "-ss", f"{start:.3f}"]
                if end is not None:
                    cmd += ["-t", f"{end - start:.3f}"]
                cmd += ["-i", media, "-vn", "-ac", "2", "-ar", str(SR), "-f", "f32le", str(src)]
                subprocess.run(cmd, capture_output=True, check=True, creationflags=NO_WINDOW)
            else:
                a = audio16k[int(start * SAMPLE_RATE):None if end is None else int(end * SAMPLE_RATE)]
                subprocess.run([FFMPEG, "-v", "error", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "-",
                                "-ac", "2", "-ar", str(SR), "-f", "f32le", str(src)],
                               input=np.ascontiguousarray(a, np.float32).tobytes(),
                               capture_output=True, check=True, creationflags=NO_WINDOW)
            if src.stat().st_size < SR * 2 * 4:          # 1초도 안 됨
                return None
            p = subprocess.Popen([_python(), str(Path(__file__).resolve()), str(src), str(dst)],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
                                 text=True)
            for line in p.stdout:                        # 진행률 "0.42"
                if cancel and cancel.is_set():
                    p.kill()
                    return None
                if progress:
                    try:
                        progress(f"노래에서 목소리만 뽑는 중 {float(line) * 100:.0f}%")
                    except ValueError:
                        pass
            if p.wait() != 0 or not dst.exists():
                return None
            subprocess.run([FFMPEG, "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", str(dst),
                            "-ar", str(SAMPLE_RATE), "-f", "f32le", str(out16)],
                           capture_output=True, check=True, creationflags=NO_WINDOW)
            return np.fromfile(out16, np.float32)
        except Exception:       # noqa: BLE001
            return None


# ------------------------------------------------------------ 별도 프로세스: 실제 분리 (MDX-Net)
N_FFT, HOP, DIM_F, DIM_T, COMPENSATE = 7680, 1024, 3072, 256, 1.009
CHUNK = HOP * (DIM_T - 1)
TRIM = N_FFT // 2
GEN = CHUNK - 2 * TRIM


def _window():
    return (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT)).astype(np.float32)


def _stft(x, win):                               # [C, CHUNK] → [C, F, T]
    p = np.pad(x, ((0, 0), (N_FFT // 2, N_FFT // 2)), mode="reflect")
    idx = np.arange(DIM_T)[:, None] * HOP + np.arange(N_FFT)[None, :]
    return np.fft.rfft(p[:, idx] * win, axis=-1).transpose(0, 2, 1)


def _istft(X, win):                              # [C, F, T] → [C, CHUNK]
    fr = np.fft.irfft(X.transpose(0, 2, 1), n=N_FFT, axis=-1) * win
    n = N_FFT + HOP * (DIM_T - 1)
    out = np.zeros((X.shape[0], n), np.float32)
    wsum = np.zeros(n, np.float32)
    for t in range(DIM_T):
        out[:, t * HOP:t * HOP + N_FFT] += fr[:, t]
        wsum[t * HOP:t * HOP + N_FFT] += win ** 2
    out /= np.maximum(wsum, 1e-8)
    return out[:, N_FFT // 2:N_FFT // 2 + CHUNK]


def _worker(src, dst):
    sys.path.insert(0, str(ORT_DIR))
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.enable_mem_pattern = False                # DirectML 에 필요
    so.log_severity_level = 3
    sess = ort.InferenceSession(str(MODEL), so, providers=["DmlExecutionProvider"])
    if "DmlExecutionProvider" not in sess.get_providers():
        sys.exit(2)                              # 그래픽카드를 못 씀 → CPU 는 너무 느려서 안 함
    mix = np.fromfile(src, np.float32).reshape(-1, 2).T.copy()
    n = mix.shape[1]
    pad = GEN - n % GEN
    mp = np.concatenate([np.zeros((2, TRIM), np.float32), mix, np.zeros((2, pad + TRIM), np.float32)], 1)
    win = _window()
    starts = list(range(0, n + pad, GEN))
    outs = []
    for b in range(0, len(starts), 2):
        specs = []
        for i in starts[b:b + 2]:
            X = _stft(mp[:, i:i + CHUNK], win)[:, :DIM_F]
            specs.append(np.stack([X[0].real, X[0].imag, X[1].real, X[1].imag]))
        y = sess.run(None, {"input": np.stack(specs).astype(np.float32)})[0]
        for k in range(y.shape[0]):
            Y = np.zeros((2, N_FFT // 2 + 1, DIM_T), np.complex64)
            Y[0, :DIM_F] = y[k, 0] + 1j * y[k, 1]
            Y[1, :DIM_F] = y[k, 2] + 1j * y[k, 3]
            outs.append(_istft(Y, win)[:, TRIM:-TRIM])
        print(f"{min(1.0, (b + 2) / len(starts)):.2f}", flush=True)
    voc = np.concatenate(outs, 1)[:, :n] * COMPENSATE
    voc.mean(0).astype(np.float32).tofile(dst)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--setup"]:
        print("ok" if setup(lambda t: print(t, flush=True)) else "fail")
    else:
        _worker(sys.argv[1], sys.argv[2])
