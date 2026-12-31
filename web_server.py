"""크롬 확장 프로그램과 이야기하는 작은 로컬 서버 (127.0.0.1 에서만).

확장 프로그램이 브라우저에서 재생되는 영상의 소리를 (보통 2배속으로) 보내 주면,
받아 모았다가 받아쓰기·번역해서 "영상 시간" 기준 자막으로 돌려준다.
영상 시간은 확장 프로그램이 보내는 (소리 몇 번째 샘플, 그때 영상 재생 위치) 짝으로 맞춘다
→ 배속·멈춤·버퍼링이 있어도 자막이 영상과 맞는다.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

import engine

PORT = 47321

CLAIM_PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8"><title>자막 메이커</title>
<body style="background:#16181d;color:#e8e8e8;font-family:'Malgun Gothic',sans-serif;padding:40px;line-height:1.7">
<h2>자막 메이커</h2><p id="m">크롬 확장 프로그램에 넘기는 중… 이 탭은 곧 저절로 닫혀요.</p>
<script>setTimeout(function(){document.getElementById('m').innerHTML=
'크롬 확장 프로그램이 응답하지 않아요.<br>chrome://extensions 에서 <b>자막 메이커</b>가 켜져 있는지 확인하고, '+
'새로 고침(↻) 버튼을 한 번 눌러 주세요. 이 탭은 닫아도 돼요.';},15000);</script>
<!-- job {ID} --></body></html>"""
SERVER_VERSION = "1"


EXT_DIR = Path(__file__).resolve().parent / "chrome-ext"
EXT_FILES = ["manifest.json", "bg.js", "content.js", "content.css", "page.js", "popup.html", "popup.js"]


def ext_hash():
    """지금 폴더에 있는 크롬 확장 프로그램 파일 지문 (bg.js 의 filesHash 와 같은 방법).
    다르면 확장 프로그램이 스스로 새로 고침한다."""
    h = hashlib.sha256()
    try:
        for f in EXT_FILES:
            h.update((f + "\n").encode("utf-8"))
            h.update((EXT_DIR / f).read_bytes())
    except OSError:
        return ""
    return h.hexdigest()


def missing_warn(tr):
    """번역 못 한 줄이 있으면 알기 쉬운 말로 (목록의 [번역] 으로 다시 채울 수 있음)."""
    n = getattr(tr, "failed", 0)
    if not n:
        return ""
    return f"{n}줄은 번역이 안 돼서 원문 그대로 남았어요. 목록에서 [번역] 을 누르면 그 줄만 다시 해요"


def key_file(store_dir, key):
    return Path(store_dir) / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".json")


OVERLAP = 6.0      # 나눠 들을 때 다음 구간과 겹쳐 듣는 영상 시간(초) — 경계에 걸친 문장도 온전히 받게


class AutoJob:
    """앱이 주소만 받아 크롬에서 알아서 듣게 하는 작업. 확장 프로그램이 최소화된 창에서
    영상을 여러 구간으로 나눠 동시에 듣고(각 구간 = Session), 다 모이면 한 번에 받아쓰기·번역한다."""

    def __init__(self, url, parts=0):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.force_parts = int(parts or 0)      # 0 = 길이 보고 알아서 (시험용으로만 고정)
        self.status = "waiting"     # waiting → probing → listening → queued → asr → translate → ready / error / cancelled
        self.claimed = False
        self.key = ""
        self.title = ""
        self.duration = 0.0
        self.segs = []              # [(시작, 끝), ...] 영상 시간
        self.parts = {}             # 구간 번호 → Session
        self.progress = 0.0
        self.message = ""
        self.nlines = 0
        self.translated = False
        self.notes = []             # 토막을 다시 연 까닭 (timing.txt 에 적음)
        self.early_ko = {}          # 듣는 동안 미리 번역한 줄: 원문 → 한국어
        self.early_tr = False       # 미리 번역은 한 번만
        self.stats0 = dict(engine.STATS)     # 이 작업 전까지의 받아쓰기 기록 (timing.txt 엔 늘어난 만큼)
        self.cancel = threading.Event()
        self.created = self.touched = time.time()

    def listen_progress(self):
        if not self.segs:
            return 0.0
        tot = 0.0
        for k, (s, e) in enumerate(self.segs):
            sess = self.parts.get(k)
            if sess is None:
                continue
            if sess.status != "capturing":
                tot += 1.0
            elif sess.pairs:
                s0 = s - OVERLAP if k > 0 else s
                end = e + (OVERLAP if k < len(self.segs) - 1 else 0)
                tot += min(1.0, max(0.0, (sess.pairs[-1][1] - s0) / max(1.0, end - s0)))
        return tot / len(self.segs)


class Session:
    def __init__(self, key, title, url, duration, rate, sample_rate, plain=False):
        self.id = uuid.uuid4().hex[:12]
        self.key, self.title, self.url = key, title, url
        self.duration = float(duration or 0)
        self.rate = float(rate or 1)
        self.plain = bool(plain)        # 음높이 보정 없이 빨리 튼 소리 → 샘플레이트만 바꿔 읽으면 원래 소리
        self.sample_rate = int(sample_rate or 48000)
        fd, self.pcm_path = tempfile.mkstemp(prefix="jpsub_", suffix=".s16")
        os.close(fd)
        self.samples = 0
        self.sent_end = 0
        self.pairs = []                 # (샘플 번호, 영상 시간)
        self.status = "capturing"       # capturing → asr → translate → ready / error / cancelled
        self.progress = 0.0
        self.message = ""
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.touched = time.time()
        self.job = None                 # 나눠 듣기면 AutoJob 과 구간 번호
        self.part = -1
        # 듣는 동안 미리 받아쓴 앞부분 (나눠 듣기만): 들은 소리 샘플 몇 개까지, 그 줄들(들은 소리 기준 초), 언어
        self.early_done = 0
        self.early_lines = []
        self.early_failed = False
        self.early_why = ""
        self.silent = False             # 끝까지 아무 소리도 없었음
        self.lang = None

    def add(self, pcm_bytes, pairs, end=None):
        """end: 이 조각까지 보낸 샘플 수. 답을 못 받아 같은 조각을 다시 보냈으면 두 번 넣지 않는다."""
        with self.lock:
            if end is not None:
                if end <= self.sent_end:
                    return
                self.sent_end = end
            with open(self.pcm_path, "ab") as f:
                f.write(pcm_bytes)
            self.samples += len(pcm_bytes) // 2
            for s, t in pairs:
                if not self.pairs or s > self.pairs[-1][0]:
                    self.pairs.append((int(s), float(t)))
            self.touched = time.time()
            if self.duration and self.pairs:
                self.progress = min(1.0, self.pairs[-1][1] / self.duration)

    def job_rate(self):
        """실제 배속 (사이트가 2배속을 막았을 수도 있으니 잰 값으로). 모르면 1."""
        with self.lock:
            pairs = np.array(self.pairs, dtype=np.float64)
        if len(pairs) < 2:
            return 1.0
        dv = np.diff(pairs[:, 1])
        ds = np.diff(pairs[:, 0]) / self.sample_rate
        ok = (dv > 0) & (ds > 0)
        ok[ok] &= (dv[ok] / ds[ok] > 0.4) & (dv[ok] / ds[ok] < 5)     # 멈춤·건너뛰기 구간은 빼고
        # 전체 평균으로 (소리 조각이 작으면 조각마다 잰 값이 들쭉날쭉해서 중앙값이 3%쯤 틀어짐)
        rate = float(dv[ok].sum() / ds[ok].sum()) if ok.any() else 1.0
        return min(4.0, max(0.5, rate))

    def rate_runs(self, a, b):
        """들은 소리 [a, b) 샘플을 배속이 같은 토막으로: [(시작, 끝, 배속)].
        플레이어가 도중에 배속을 되돌리기도 해서 1초마다 재고, 멈춤·건너뛰기로 못 잰 곳은 앞 배속을 잇는다."""
        with self.lock:
            pairs = np.array(self.pairs, dtype=np.float64)
        sr = self.sample_rate
        if len(pairs) < 2 or b - a < sr:
            return [(a, b, self.rate)]
        edges = np.arange(a, b + 1, sr, dtype=np.float64)
        r = np.diff(np.interp(edges, pairs[:, 0], pairs[:, 1]))
        snap = np.where(np.abs(r - self.rate) < 0.2 * self.rate, self.rate, np.round(r * 4) / 4)
        snap[(r < 0.4) | (r > 4.2)] = np.nan
        ok = snap[~np.isnan(snap)]
        cur = float(np.median(ok[:5])) if len(ok) else self.rate
        runs = []
        for i in range(len(snap)):
            near = snap[max(0, i - 2):i + 3]
            near = near[~np.isnan(near)]
            if len(near) and not np.isnan(snap[i]):
                cur = float(np.sort(near)[len(near) // 2])
            s, e = int(edges[i]), int(edges[i + 1]) if i < len(snap) - 1 else b
            if runs and runs[-1][2] == cur:
                runs[-1] = (runs[-1][0], e, cur)
            else:
                runs.append((s, e, cur))
        return runs

    def cleanup(self):
        try:
            os.remove(self.pcm_path)
        except OSError:
            pass


class _Http(ThreadingHTTPServer):
    request_queue_size = 128        # 기본 5 → 탭 15개가 매초 소리를 보내면 넘쳐서 연결이 거부될 수 있음
    daemon_threads = True


class WebSubServer:
    """get_translator(): 번역기(내 컴퓨터 번역) 또는 None. get_srt_mode(): 'ko' | 'both'.
    notify(kind, data): 앱 화면에 알리기 (다른 스레드에서 불림)."""

    def __init__(self, store_dir, get_translator, get_srt_mode, notify=None):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.get_translator = get_translator
        self.get_srt_mode = get_srt_mode
        self.notify = notify or (lambda *a: None)
        self.sessions = {}
        self.jobs = {}                  # AutoJob
        self.httpd = None
        self.error = None
        self.unsaved = {}               # 파일에 못 쓴 완성 자막: 파일 경로 → 내용 (1분마다 다시 저장해 봄)

    # ---------- 저장된 자막
    def load_subs(self, key):
        waiting = self.unsaved.get(key_file(self.store_dir, key))
        if waiting:
            return waiting
        try:
            with open(key_file(self.store_dir, key), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def save_subs(self, sess, lines, translated, partial=False, warn="", note=""):
        """warn: 번역이 중간에 멈췄거나 빠진 줄이 있을 때 까닭 (확장 프로그램·앱 목록이 그대로 보여 줌).
        저장이 막혀도 오류를 내지 않는다 (예전엔 번역 스레드들이 같은 임시 파일을 동시에 써서
        Permission denied 가 나고, 30분 넘게 만든 자막이 통째로 버려졌다). 완성본을 못 썼으면 안내 글을 돌려준다."""
        data = {"key": sess.key, "title": sess.title, "url": sess.url, "duration": sess.duration,
                "translated": translated, "partial": partial, "warn": warn, "note": note, "created": time.time(),
                "lines": [{"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in lines]}
        p = key_file(self.store_dir, sess.key)
        try:
            engine.save_json_file(p, data, wait=0.3 if partial else 5.0)
        except OSError as e:
            if partial:                 # 중간 저장은 다음 번에 또 하니 넘어감
                return ""
            self.unsaved[p] = data
            return f"자막은 다 만들었지만 파일로 저장하지 못했어요 ({e.strerror}). 앱을 끄지 말고 두면 1분마다 다시 저장해요"
        self.unsaved.pop(p, None)
        return ""

    def flush_unsaved(self):
        for p, data in list(self.unsaved.items()):
            try:
                engine.save_json_file(p, data, wait=0.3)
            except OSError:
                continue
            if self.unsaved.get(p) is data:
                del self.unsaved[p]

    # ---------- 처리
    @staticmethod
    def hint(sess):
        """제목은 일본어일 때만 받아쓰기 힌트로 (한국어가 섞이면 받아쓰기가 한국어 쪽으로 끌려감)."""
        title = sess.title.removesuffix(" - YouTube")
        return title if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", title) and \
            not re.search(r"[\uac00-\ud7a3]", title) else ""

    @classmethod
    def read_plain(cls, sess, start, end=None):
        """음높이 보정 없이 들은 소리 [start, end) → 원래 속도 16kHz 소리와, 그 소리의 초 → 들은 샘플 번호 함수."""
        with sess.lock:
            end = sess.samples if end is None else min(end, sess.samples)
        out, ts, ss, t = [], [0.0], [float(start)], 0.0
        for a, b, rate in sess.rate_runs(start, end):
            x = cls.read_pcm(sess, a, b, rate)
            out.append(x)
            t += len(x) / engine.SAMPLE_RATE
            ts.append(t)
            ss.append(float(b))
        audio = np.concatenate(out) if out else np.zeros(0, np.float32)
        return audio, lambda sec: float(np.interp(sec, ts, ss))

    @staticmethod
    def read_pcm(sess, start, end=None, rate=1.0):
        """들은 소리 [start, end) 샘플 → 16kHz float32. rate: 음높이 보정 없이 이 배속으로 들은 소리면 되돌린다."""
        with sess.lock:
            with open(sess.pcm_path, "rb") as f:
                f.seek(start * 2)
                data = f.read() if end is None else f.read((end - start) * 2)
        if len(data) < 2:
            return np.zeros(0, np.float32)
        cmd = [engine.FFMPEG, "-v", "error", "-f", "s16le", "-ar", str(round(sess.sample_rate / rate)), "-ac", "1", "-i", "-",
               "-ac", "1", "-ar", str(engine.SAMPLE_RATE), "-f", "f32le", "-"]
        raw = subprocess.run(cmd, input=data[:len(data) // 2 * 2], capture_output=True, check=True,
                             creationflags=engine.CREATE_NO_WINDOW).stdout
        return np.frombuffer(raw, np.float32)

    EARLY_CHUNK = 150.0     # 듣는 동안 영상 시간으로 이만큼(초) 모일 때마다 앞부분을 미리 받아씀 (크면 다 듣고 나서 남는 게 많음)
    EARLY_SEARCH = 60.0     # 자르는 곳: 조각 끝 이만큼 안에서 가장 조용한 곳

    def early_chunk(self, sess):
        """이번에 미리 받아쓸 길이(영상 초). 첫 조각은 토막마다 75~150초로 다르게 →
        15토막이 같은 때 150초를 채울 때까지 80초쯤 놀던 그래픽카드가 40초쯤부터 일하고, 일이 한꺼번에 몰리지 않는다."""
        if sess.early_done:
            return self.EARLY_CHUNK
        return self.EARLY_CHUNK * (0.5 + 0.5 * (max(0, sess.part) % 6) / 5)

    def _early_loop(self):
        """나눠 듣기 토막들이 소리를 보내는 동안, EARLY_CHUNK 씩 모이면 그 앞부분을 미리 받아쓴다.
        (예전엔 다 듣고 나서 한꺼번에: 148분 영상이 듣기 15분 뒤 받아쓰기 7분 더) → 다 들으면 남은 꼬리만."""
        used = busy = False
        while True:
            time.sleep(0.05 if busy else 2)     # 밀려 있으면 쉬지 않고 바로 다음 조각
            busy = False
            todo = [s for s in list(self.sessions.values())
                    if s.job is not None and s.status == "capturing" and not s.cancel.is_set()
                    and not s.early_failed and (s.plain or abs(s.job_rate() - 1.0) < 0.15)
                    and (s.samples - s.early_done) / s.sample_rate * s.job_rate() >= self.early_chunk(s) + 5]
            if not todo:
                if used and self._early_translate():
                    continue
                if used and self.is_idle() and engine.ASR_LOCK.acquire(blocking=False):
                    try:
                        engine.unload_model()        # 나눠 듣기가 취소돼 받아쓰기 없이 끝난 경우 그래픽카드 메모리 돌려줌
                    finally:
                        engine.ASR_LOCK.release()
                    used = False
                continue
            sess = min(todo, key=lambda s: s.early_done / s.sample_rate)     # 가장 덜 받아쓴 토막부터
            if not engine.ASR_LOCK.acquire(timeout=1):
                continue
            try:
                if sess.status != "capturing":
                    continue
                used = busy = True
                before = sess.early_done
                self._early_piece(sess)
                if sess.early_done <= before:       # 앞으로 못 나감 → 같은 조각만 되풀이하지 않게
                    sess.early_failed = True
            except Exception as e:  # noqa: BLE001 — 미리 받아쓰기가 실패해도 다 듣고 나서 하면 됨
                sess.early_done, sess.early_lines = 0, []
                sess.early_failed = True
                sess.early_why = e.__class__.__name__
            finally:
                engine.ASR_LOCK.release()

    EARLY_TR_MIN = 150      # 미리 번역할 만큼 쌓인 줄 수 (적으면 모델 바꿔 올리는 시간이 더 듦)

    def _early_translate(self):
        """받아쓰기가 밀리지 않고 한가할 때, 지금까지 받아쓴 줄을 미리 번역해 둔다.
        8GB 그래픽카드엔 받아쓰기·번역 모델이 같이 못 올라가서, 작업마다 한 번만 바꿔 올린다.
        한 줄씩 따로 번역하는 모델이라 미리 해도 결과가 나빠지지 않는다. 실패해도 나중에 하면 됨."""
        job = next((j for j in list(self.jobs.values()) if j.status == "listening" and not j.early_tr
                    and not j.cancel.is_set() and 0.5 <= j.listen_progress() <= 0.8), None)
        if job is None:
            return False
        lines = [engine.Line(l.start, l.end, l.ja) for s in list(job.parts.values()) for l in s.early_lines]
        if len(lines) < self.EARLY_TR_MIN:
            return False
        tr = self.get_translator()
        if tr is None or not getattr(tr, "ready", lambda: True)():      # 모델을 아직 안 받았으면 나중에 (안내가 보이게)
            job.early_tr = True
            return False
        if not engine.ASR_LOCK.acquire(timeout=1):
            return False
        job.early_tr = True
        try:
            engine.unload_model()
            tr.title = job.title
            tr.translate(lines, None, job.cancel)
        except Exception:           # noqa: BLE001
            pass
        finally:
            engine.ASR_LOCK.release()
        job.early_ko = {l.ja.strip(): l.ko for l in lines if (l.ko or "").strip()}
        return True

    def _early_piece(self, sess):
        sr = sess.sample_rate
        a, chunk = sess.early_done, self.early_chunk(sess)
        audio, to_sample = self.read_plain(sess, a, a + int((chunk + 5) / sess.job_rate() * sr)) \
            if sess.plain else (self.read_pcm(sess, a, a + int((chunk + 5) * sr)), lambda t: a + t * sr)
        n = len(audio) // 1600
        if n < 10:
            return
        rms = np.sqrt(np.mean(audio[:n * 1600].reshape(n, 1600) ** 2, axis=1))
        sm = np.convolve(rms, np.ones(5) / 5, mode="same")
        i0, i1 = int((chunk - min(self.EARLY_SEARCH, chunk / 3)) * 10), min(n, int(chunk * 10))
        cut = (i0 + int(np.argmin(sm[i0:i1]))) / 10 if i1 > i0 else chunk
        clip = audio[:int(cut * engine.SAMPLE_RATE)]
        if sess.lang is None:
            sess.lang = engine.detect_lang(engine.get_model(), clip)
        lines = engine.transcribe(clip, hint=self.hint(sess), cancel=sess.cancel, lang=sess.lang)
        sess.early_lines += [engine.Line(to_sample(l.start) / sr, to_sample(l.end) / sr, l.ja) for l in lines]
        sess.early_done = int(to_sample(cut))

    def listen_to_lines(self, sess, prog):
        """들은 소리 → 받아쓰기 → 영상 시간 기준 줄. ASR_LOCK 안에서 부른다."""
        pairs = np.array(sess.pairs, dtype=np.float64)
        if len(pairs) < 2:
            if sess.job:            # 사이트가 통째로 건너뛰는 구간 (시작 전 대기 화면 등) → 그 토막만 비움
                return []
            raise RuntimeError("들은 소리가 너무 짧아요.")
        rate = sess.job_rate()
        stretch = rate > 1.15 and not sess.plain
        # 원래 속도로 되돌려 16kHz 로 (2배속 그대로 일치율 90% → 되돌리면 95%)
        af = []
        if stretch:
            r = rate
            while r > 2.0:
                af.append("atempo=0.5")
                r /= 2.0
            af.append(f"atempo={1.0 / r:.5f}")
        factor = rate if stretch else 1.0     # 늘린 소리 1초 = 들은 소리 1/rate 초
        hint = self.hint(sess)
        if sess.plain:
            # 줄 시간은 '들은 소리' 기준 초로 맞춰 둔다 (앞부분 = 미리 받아쓴 것도 같은 기준)
            sr = sess.sample_rate
            rest, to_sample = self.read_plain(sess, sess.early_done)
            more = engine.transcribe(rest, hint=hint, progress=prog, cancel=sess.cancel, lang=sess.lang) \
                if len(rest) >= engine.SAMPLE_RATE // 2 else []
            lines = list(sess.early_lines) + \
                [engine.Line(to_sample(l.start) / sr, to_sample(l.end) / sr, l.ja) for l in more]
        elif sess.early_done and not stretch:
            # 듣는 동안 앞부분은 이미 받아씀 → 남은 뒷부분만
            off = sess.early_done / sess.sample_rate
            rest = self.read_pcm(sess, sess.early_done)
            more = engine.transcribe(rest, hint=hint, progress=prog, cancel=sess.cancel, lang=sess.lang) \
                if len(rest) >= engine.SAMPLE_RATE // 2 else []
            lines = list(sess.early_lines) + [engine.Line(l.start + off, l.end + off, l.ja) for l in more]
        else:
            cmd = [engine.FFMPEG, "-v", "error", "-f", "s16le", "-ar", str(sess.sample_rate), "-ac", "1",
                   "-i", sess.pcm_path]
            if af:
                cmd += ["-af", ",".join(af)]
            cmd += ["-ac", "1", "-ar", str(engine.SAMPLE_RATE), "-f", "f32le", "-"]
            raw = subprocess.run(cmd, capture_output=True, check=True,
                                 creationflags=engine.CREATE_NO_WINDOW).stdout
            audio = np.frombuffer(raw, np.float32)
            lines = engine.transcribe(audio, hint=hint, progress=prog, cancel=sess.cancel)

        # 소리 시간 → 영상 시간. 크롬이 소리를 넘겨줄 때의 재생 위치는 그 소리보다 0.08초쯤 뒤처져 있다
        # (150분 영상 2배속: 자막이 중앙값 0.16초 일찍 떴음)
        lag = 0.08 * rate if sess.plain else 0.0

        def to_video(t):
            sample = t / factor * sess.sample_rate
            return float(np.interp(sample, pairs[:, 0], pairs[:, 1])) + lag
        mapped = []
        for l in lines:
            s, e = to_video(l.start), to_video(l.end)
            if e > s:
                mapped.append(engine.Line(round(s, 2), round(e, 2), l.ja))
        mapped.sort(key=lambda l: l.start)
        return mapped

    def process(self, sess):
        try:
            with engine.ASR_LOCK:
                if sess.cancel.is_set():
                    raise engine.Cancelled()
                sess.status, sess.progress, sess.message = "asr", 0.0, "받아쓰기 준비 중…"
                self.notify("web", {"title": sess.title, "stage": "asr", "p": 0})

                def prog(stage, p, msg):
                    sess.progress, sess.message = p, msg
                    self.notify("web", {"title": sess.title, "stage": stage, "p": p, "msg": msg})
                try:
                    mapped = self.listen_to_lines(sess, prog)
                finally:
                    engine.unload_model()
            lines = engine.tidy_lines(mapped)
            if not lines:
                raise RuntimeError("말소리를 찾지 못했어요.")

            translated = False
            warn = ""
            tr = self.get_translator()
            if tr is not None:
                tr.title = sess.title.removesuffix(" - YouTube")
                # 받아쓴 자막을 먼저 저장 → 확장 프로그램이 바로 띄우고, 번역되는 대로 한국어로 바뀜
                self.save_subs(sess, lines, False, partial=True)
                sess.status, sess.progress, sess.message = "translate", 0.0, "번역 중…"

                def tprog(_st, p, m):
                    sess.progress = p
                    if p == 0 and m:            # 내 컴퓨터 번역: 처음엔 모델 받는 중·불러오는 중
                        if m != sess.message:   # 확장 프로그램에도 (받는 데 5분 넘게 걸려도 멈췄다고 보지 않게)
                            sess.message = m
                            self.save_subs(sess, lines, False, partial=True, note=m)
                            self.notify("web", {"title": sess.title, "stage": "translate", "p": 0, "msg": m})
                        return
                    sess.message = "번역 중…"
                    self.save_subs(sess, lines, False, partial=True)
                    self.notify("web", {"title": sess.title, "stage": "translate", "p": p})
                try:
                    tr.translate(lines, tprog, sess.cancel)
                    translated = True
                    warn = missing_warn(tr)
                except engine.TranslateError as e:      # 번역이 안 돼도 받아쓴 자막(과 번역된 앞부분)은 남긴다
                    warn = str(e)
            unsaved = self.save_subs(sess, lines, translated, warn=warn)
            sess.status, sess.progress = "ready", 1.0
            sess.message = f"{len(lines)}줄" + (f" (번역 실패: {warn})" if warn else "") + \
                (f" ({unsaved})" if unsaved else "")
            self.notify("web_done", {"title": sess.title, "lines": len(lines), "translated": translated})
        except engine.Cancelled:
            sess.status, sess.message = "cancelled", "취소했어요."
        except Exception as e:      # noqa: BLE001
            sess.status, sess.message = "error", str(e) or e.__class__.__name__
            self.notify("web_error", {"title": sess.title, "msg": sess.message})
        finally:
            sess.cleanup()

    # ---------- 나눠 듣기 (주소만 주면 크롬이 알아서)
    def create_auto(self, url, parts=0):
        job = AutoJob(url, parts)
        self.jobs[job.id] = job
        return job

    def claim_url(self, job):
        return f"http://127.0.0.1:{PORT}/auto/{job.id}"

    def cancel_auto(self, job, status="cancelled", message="취소했어요."):
        job.cancel.set()
        if job.status not in ("ready", "error", "cancelled"):
            job.status, job.message = status, message
        for sess in job.parts.values():
            sess.cancel.set()
            if sess.status in ("capturing", "heard"):
                sess.status = "cancelled"
                sess.cleanup()

    @staticmethod
    def merge_parts(job, part_lines):
        """구간마다 받아쓴 줄을 하나로. 이웃한 두 구간은 경계 앞뒤 OVERLAP 초를 둘 다 들었으니,
        그 사이에서 '두 쪽 모두 말이 없는 틈'을 찾아 거기서 자른다 (문장이 반으로 잘리지 않게)."""
        n = len(job.segs)
        parts = [sorted(part_lines.get(k, []), key=lambda l: l.start) for k in range(n)]

        tol = 0.35      # 두 구간의 시간이 조금 어긋나도 같은 틈으로 봄

        def inside(t, lines):
            return any(l.start + tol < t < l.end - tol for l in lines)

        cuts = []
        for k in range(1, n):
            b = job.segs[k][0]
            A, B = parts[k - 1], parts[k]
            lo, hi = b - OVERLAP + 0.5, b + OVERLAP - 0.5
            cands = [l.end + 0.02 for l in A] + [l.start - 0.02 for l in B]
            cands = [c for c in cands if lo <= c <= hi and not inside(c, A) and not inside(c, B)]
            cuts.append(min(cands, key=lambda c: abs(c - b)) if cands else b)
        out = []
        for k in range(n):
            a = cuts[k - 1] if k > 0 else float("-inf")
            z = cuts[k] if k < n - 1 else float("inf")
            for l in parts[k]:
                if not (a - tol <= l.start < z - (tol if k < n - 1 else 0)):
                    continue
                if out and l.start < out[-1].end - tol:
                    # 앞 구간의 긴 줄이 경계를 넘어 걸쳐 있음 → 버리지 말고 앞 줄을 여기서 끊는다
                    # (예전엔 뒤 구간 줄을 버려서, 긴 줄 하나 때문에 뒤 구간 전체가 사라질 수 있었음)
                    if l.start - out[-1].start < 0.5:
                        continue                       # 사실상 같은 줄
                    out[-1].end = round(l.start - 0.05, 2)
                out.append(l)
        return out

    @staticmethod
    def unheard(job, least=20.0):
        """못 들은 곳 [(시작, 끝)] (영상 시간). 사이트가 건너뛰었거나 듣기가 끊긴 곳 → 말없이 빠뜨리지 않고 알려 준다."""
        spans = []
        for s in job.parts.values():
            t = [p[1] for p in s.pairs]
            a = 0
            for i in range(1, len(t) + 1):
                if i == len(t) or not -1 < t[i] - t[i - 1] < 5:
                    spans.append((t[a], t[i - 1]))
                    a = i
        gaps, at = [], 0.0
        for a, b in sorted(spans):
            if a - at >= least:
                gaps.append((at, a))
            at = max(at, b)
        if job.duration - at >= least:
            gaps.append((at, job.duration))
        return gaps

    @classmethod
    def unheard_msg(cls, job):
        f = lambda t: f"{int(t) // 3600}:{int(t) // 60 % 60:02d}:{int(t) % 60:02d}"      # noqa: E731
        g = cls.unheard(job)
        if not g:
            return ""
        return "못 들은 곳: " + ", ".join(f"{f(a)}~{f(b)}" for a, b in g[:4]) + (f" 외 {len(g) - 4}곳" if len(g) > 4 else "") + \
            " (사이트가 건너뛰는 부분일 수 있어요)"

    def log_timing(self, job, t_heard, t_asr0, t_asr1, t_done):
        """어디서 시간이 걸렸는지 timing.txt 에 한 줄 (친구 PC 처럼 느릴 때 원인 찾기용, 제목은 안 적음)."""
        try:
            m = lambda a, b: f"{(b - a) / 60:.1f}분"     # noqa: E731
            ps = list(job.parts.values())
            early = 100 * sum(s.early_done for s in ps) / max(1, sum(s.samples for s in ps))
            rate = sum(s.job_rate() for s in ps) / max(1, len(ps))
            again = f"  다시 연 토막 {len(job.notes)} ({', '.join(sorted(set(job.notes)))})" if job.notes else ""
            st = {k: v - job.stats0.get(k, 0) for k, v in engine.STATS.items()}
            speed = f", {st['audio'] / st['busy']:.0f}배속, 다시 시도 {st['retried']}/{st['pieces']}조각" if st["busy"] > 0 else ""
            why = " ".join(sorted({s.early_why for s in ps if s.early_why}))
            with open(self.store_dir.parent / "timing.txt", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M')}  영상 {job.duration / 60:.0f}분 {len(job.segs)}토막 {rate:.1f}배속  "
                        f"듣기 {m(job.created, t_heard)}  기다림 {m(t_heard, t_asr0)}  받아쓰기 {m(t_asr0, t_asr1)}"
                        f"({engine.DEVICE or '?'}, 미리 {early:.0f}%{' ' + why if why else ''}{speed})  번역 {m(t_asr1, t_done)}(미리 {len(job.early_ko)}줄)  {engine.DEVICE_WHY}{again}\n")
        except Exception:       # noqa: BLE001
            pass

    def process_auto(self, job):
        t_heard = time.time()
        t_asr0 = t_asr1 = t_heard
        try:
            part_lines = {}
            with engine.ASR_LOCK:
                t_asr0 = time.time()
                if job.cancel.is_set():
                    raise engine.Cancelled()
                if all(s.silent for s in job.parts.values()):
                    raise RuntimeError("소리가 들리지 않았어요. 이 사이트는 소리를 가져올 수 없는 것 같아요.")
                job.status, job.progress, job.message = "asr", 0.0, "받아쓰기 준비 중…"
                n = len(job.segs)
                try:
                    for k in range(n):
                        sess = job.parts[k]

                        def prog(stage, p, msg, k=k):
                            job.progress, job.message = (k + p) / n, msg
                        part_lines[k] = self.listen_to_lines(sess, prog)
                finally:
                    engine.unload_model()
            t_asr1 = time.time()
            lines = engine.tidy_lines(self.merge_parts(job, part_lines))
            if not lines:
                raise RuntimeError("말소리를 찾지 못했어요.")
            tr = self.get_translator()
            warn = ""
            if tr is not None:
                for l in lines:             # 미리 번역해 둔 줄 (원문이 똑같을 때만)
                    l.ko = job.early_ko.get(l.ja.strip(), "")
                early_n = sum(1 for l in lines if l.ko)
                self.save_subs(job, lines, False, partial=True)
                job.status, job.progress, job.message = "translate", 0.0, "번역 중…"

                def tprog(_st, p, m):
                    job.progress = p
                    if p == 0 and m:            # 내 컴퓨터 번역: 처음엔 모델 받는 중·불러오는 중
                        if m != job.message:
                            job.message = m
                            self.save_subs(job, lines, False, partial=True, note=m)
                        return
                    job.message = "번역 중…"
                    self.save_subs(job, lines, False, partial=True)
                try:
                    if early_n:
                        tr.translate(lines, tprog, job.cancel, only_missing=True)
                    else:
                        tr.translate(lines, tprog, job.cancel)
                    job.translated = True
                    warn = missing_warn(tr)
                except engine.TranslateError as e:
                    warn = str(e)
            unsaved = self.save_subs(job, lines, job.translated, warn=warn)
            job.nlines = len(lines)
            job.message = " · ".join(x for x in (warn, unsaved, self.unheard_msg(job)) if x)
            job.status, job.progress = "ready", 1.0
            self.log_timing(job, t_heard, t_asr0, t_asr1, time.time())
        except engine.Cancelled:
            job.status, job.message = "cancelled", "취소했어요."
        except Exception as e:      # noqa: BLE001
            job.status, job.message = "error", str(e) or e.__class__.__name__
        finally:
            for sess in job.parts.values():
                # 토막 세션이 'heard' 로 남으면 is_idle 이 영영 False → 자동 업데이트·확장 새로 고침이 막혔음
                if sess.status not in ("ready", "error", "cancelled"):
                    sess.status = "ready" if job.status == "ready" else "cancelled"
                sess.cleanup()

    def handle_auto(self, method, path, query, body):
        if path.startswith("/auto/") and path.count("/") == 2 and method == "GET" and path != "/auto/status" \
                and path != "/auto/info":
            jid = path.split("/")[2]
            return ("html", CLAIM_PAGE.replace("{ID}", jid))
        jid = body.get("id") if method == "POST" else query.get("id", [""])[0]
        job = self.jobs.get(jid)
        if not job:
            return {"ok": False, "error": "no job"}
        job.touched = time.time()
        if path == "/auto/info":
            if job.claimed or job.status != "waiting":
                return {"ok": False, "error": "taken"}
            job.claimed = True
            job.status = "probing"
            return {"ok": True, "url": job.url, "parts": job.force_parts}
        if path == "/auto/plan" and method == "POST":
            if job.status != "probing":
                return {"ok": False, "error": job.status}
            job.key = body.get("key", "")
            job.title = body.get("title", "") or job.title
            job.duration = float(body.get("duration") or 0)
            job.segs = [(float(a), float(b)) for a, b in body.get("segs", [])]
            job.status = "listening"
            return {"ok": True}
        if path == "/auto/note" and method == "POST":
            if len(job.notes) < 50:
                job.notes.append(str(body.get("msg") or "?")[:60])
            return {"ok": True}
        if path == "/auto/fail" and method == "POST":
            if job.status in ("waiting", "probing", "listening"):
                self.cancel_auto(job, "error", body.get("msg") or "크롬에서 듣지 못했어요.")
            return {"ok": True}
        if path == "/auto/status":
            return {"status": job.status, "progress": round(job.progress, 3), "message": job.message}
        return None

    # ---------- HTTP
    def handle(self, method, path, query, body):
        if path.startswith("/auto/"):
            return self.handle_auto(method, path, query, body)
        if path == "/ping":
            seen = query.get("loaded", [""])[0]
            if seen:
                self.ext_seen = (seen, time.time())         # 확장 프로그램이 지금 불러와 쓰는 버전 (확인용)
            return {"app": "jp-subtitle", "version": SERVER_VERSION, "ext": ext_hash(),
                    "seen": getattr(self, "ext_seen", ("", 0))[0], "busy": not self.is_idle()}
        if path == "/subs":
            key = query.get("key", [""])[0]
            d = self.load_subs(key)
            if not d:
                return {"status": "none"}
            mode = self.get_srt_mode()
            shown = d["lines"] if mode == "ja" else [
                {"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in engine.show_lines(
                    [engine.Line(x["s"], x["e"], x["ja"], x.get("ko") or "") for x in d["lines"]])]
            return {"status": "ready", "translated": d.get("translated", False), "partial": d.get("partial", False),
                    "warn": d.get("warn", ""), "note": d.get("note", ""), "mode": mode,
                    "lines": shown}
        if path == "/start" and method == "POST":
            for s in list(self.sessions.values()):          # 같은 영상 예전 세션은 정리 (나눠 듣기 구간끼리는 빼고)
                if s.key == body.get("key") and s.status == "capturing" and not s.job and not body.get("auto"):
                    s.cancel.set()
                    s.status = "cancelled"
                    s.cleanup()
            job = self.jobs.get(body.get("auto") or "")
            if body.get("auto") and (not job or job.status != "listening"):
                return {"error": "no job"}
            sess = Session(body.get("key", ""), body.get("title", ""), body.get("url", ""),
                           body.get("duration"), body.get("rate"), body.get("sampleRate"), body.get("plain"))
            self.sessions[sess.id] = sess
            if job:
                k = int(body.get("part", 0))
                old = job.parts.get(k)
                if old and old.status == "capturing":      # 같은 구간을 다시 시작 (새로 고침 등)
                    old.status = "cancelled"
                    old.cleanup()
                sess.job, sess.part = job, k
                job.parts[k] = sess
            else:
                self.notify("web", {"title": sess.title, "stage": "listen", "p": 0})
            return {"id": sess.id}
        sess = self.sessions.get(body.get("id") if method == "POST" else query.get("id", [""])[0])
        if path == "/audio" and method == "POST":
            if not sess or sess.status != "capturing":
                return {"ok": False, "error": "no session"}
            if body.get("sr") and not sess.pairs:
                sess.sample_rate = int(body["sr"])      # 소리를 받아 봐야 샘플레이트를 아는 경우
            sess.add(base64.b64decode(body.get("pcm", "")), body.get("pairs", []), body.get("end"))
            if sess.job:
                sess.job.progress = sess.job.listen_progress()
                sess.job.touched = time.time()
            else:
                self.notify("web", {"title": sess.title, "stage": "listen", "p": sess.progress})
            return {"ok": True, "seconds": sess.samples / sess.sample_rate}
        if path == "/finish" and method == "POST":
            if not sess:
                return {"ok": False, "error": "no session"}
            if sess.status == "capturing" and sess.job:
                sess.silent = bool(body.get("silent"))
                sess.status = "heard"
                job = sess.job
                if job.status == "listening" and len(job.segs) and \
                        all(job.parts.get(k) is not None and job.parts[k].status == "heard" for k in range(len(job.segs))):
                    job.status, job.progress = "queued", 0.0
                    threading.Thread(target=self.process_auto, args=(job,), daemon=True).start()
            elif sess.status == "capturing":
                sess.status = "queued"
                threading.Thread(target=self.process, args=(sess,), daemon=True).start()
            return {"ok": True}
        if path == "/cancel" and method == "POST":
            if sess:
                sess.cancel.set()
                if sess.status == "capturing":
                    sess.status = "cancelled"
                    sess.cleanup()
            return {"ok": True}
        if path == "/status":
            if not sess:
                return {"status": "none"}
            return {"status": sess.status, "progress": round(sess.progress, 3), "message": sess.message}
        return None

    def start(self):
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.end_headers()

            def _go(self, method):
                u = urlparse(self.path)
                body = {}
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    try:
                        body = json.loads(self.rfile.read(n) or b"{}")
                    except Exception:
                        return self._send(400, {"error": "bad json"})
                try:
                    res = server.handle(method, u.path, parse_qs(u.query), body)
                except Exception as e:      # noqa: BLE001
                    return self._send(500, {"error": str(e)})
                if res is None:
                    return self._send(404, {"error": "not found"})
                if isinstance(res, tuple) and res[0] == "html":
                    data = res[1].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send(200, res)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

        # 새 버전으로 다시 켠 경우에만, 이전 앱이 포트를 놓을 때까지 잠깐 기다림
        tries = 20 if os.environ.get("JPSUB_RESTART") else 1
        for i in range(tries):
            try:
                self.httpd = _Http(("127.0.0.1", PORT), H)
                break
            except OSError as e:
                if i == tries - 1:
                    self.error = f"포트 {PORT} 를 쓸 수 없어요 ({e})"
                    return False
                time.sleep(0.5)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        threading.Thread(target=self._janitor, daemon=True).start()
        threading.Thread(target=self._early_loop, daemon=True).start()
        return True

    def is_working(self, path):
        """이 자막 파일을 지금 만들고 있는 중이면 True."""
        done = ("ready", "error", "cancelled")
        return any(x.key and x.status not in done and key_file(self.store_dir, x.key) == Path(path)
                   for x in list(self.jobs.values()) + list(self.sessions.values()))

    def is_idle(self):
        """크롬에서 듣거나 받아쓰는 중인 게 없으면 True (새 버전으로 다시 켜도 되는지)."""
        if self.unsaved:                # 아직 파일로 못 쓴 자막이 있음 → 다시 켜면 사라짐
            return False
        done = ("ready", "error", "cancelled")
        return all(s.status in done for s in list(self.sessions.values())) and \
            all(j.status in done for j in list(self.jobs.values()))

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:       # noqa: BLE001
            pass

    def _janitor(self):
        """소리가 10분 넘게 안 온 세션은 정리 (탭을 닫았을 때 등)."""
        while True:
            time.sleep(60)
            self.flush_unsaved()
            now = time.time()
            for jid, j in list(self.jobs.items()):
                # 듣는 중인데 2분 넘게 소리가 안 오면 (크롬을 닫았을 때 등) 실패로
                if j.status in ("probing", "listening") and now - j.touched > 120:
                    self.cancel_auto(j, "error", "크롬에서 듣던 창이 닫혔거나 멈췄어요.")
                if j.status in ("ready", "error", "cancelled") and now - j.touched > 3600:
                    self.jobs.pop(jid, None)
            for sid, s in list(self.sessions.items()):
                if s.status == "capturing" and now - s.touched > 600:
                    s.status = "cancelled"
                    s.cleanup()
                if s.status in ("ready", "error", "cancelled") and now - s.touched > 3600:
                    self.sessions.pop(sid, None)
