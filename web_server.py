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
SERVER_VERSION = "1"


def key_file(store_dir, key):
    return Path(store_dir) / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".json")


class Session:
    def __init__(self, key, title, url, duration, rate, sample_rate):
        self.id = uuid.uuid4().hex[:12]
        self.key, self.title, self.url = key, title, url
        self.duration = float(duration or 0)
        self.rate = float(rate or 1)
        self.sample_rate = int(sample_rate or 48000)
        fd, self.pcm_path = tempfile.mkstemp(prefix="jpsub_", suffix=".s16")
        os.close(fd)
        self.samples = 0
        self.pairs = []                 # (샘플 번호, 영상 시간)
        self.status = "capturing"       # capturing → asr → translate → ready / error / cancelled
        self.progress = 0.0
        self.message = ""
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.touched = time.time()

    def add(self, pcm_bytes, pairs):
        with self.lock:
            with open(self.pcm_path, "ab") as f:
                f.write(pcm_bytes)
            self.samples += len(pcm_bytes) // 2
            for s, t in pairs:
                if not self.pairs or s > self.pairs[-1][0]:
                    self.pairs.append((int(s), float(t)))
            self.touched = time.time()
            if self.duration and self.pairs:
                self.progress = min(1.0, self.pairs[-1][1] / self.duration)

    def cleanup(self):
        try:
            os.remove(self.pcm_path)
        except OSError:
            pass


class WebSubServer:
    """get_translator(): DeepL 번역기 또는 None. get_srt_mode(): 'ko' | 'both'.
    notify(kind, data): 앱 화면에 알리기 (다른 스레드에서 불림)."""

    def __init__(self, store_dir, get_translator, get_srt_mode, notify=None):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.get_translator = get_translator
        self.get_srt_mode = get_srt_mode
        self.notify = notify or (lambda *a: None)
        self.sessions = {}
        self.httpd = None
        self.error = None

    # ---------- 저장된 자막
    def load_subs(self, key):
        try:
            with open(key_file(self.store_dir, key), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def save_subs(self, sess, lines, translated, partial=False):
        data = {"key": sess.key, "title": sess.title, "url": sess.url, "duration": sess.duration,
                "translated": translated, "partial": partial, "created": time.time(),
                "lines": [{"s": l.start, "e": l.end, "ja": l.ja, "ko": l.ko} for l in lines]}
        p = key_file(self.store_dir, sess.key)
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)

    # ---------- 처리
    def process(self, sess):
        try:
            with engine.ASR_LOCK:
                if sess.cancel.is_set():
                    raise engine.Cancelled()
                sess.status, sess.progress, sess.message = "asr", 0.0, "받아쓰기 준비 중…"
                self.notify("web", {"title": sess.title, "stage": "asr", "p": 0})
                pairs = np.array(sess.pairs, dtype=np.float64)
                if len(pairs) < 2:
                    raise RuntimeError("들은 소리가 너무 짧아요.")
                # 실제 배속 (사이트가 2배속을 막았을 수도 있으니 잰 값으로)
                dv = np.diff(pairs[:, 1])
                ds = np.diff(pairs[:, 0]) / sess.sample_rate
                ok = (dv > 0) & (ds > 0)
                rate = float(np.median(dv[ok] / ds[ok])) if ok.any() else 1.0
                rate = min(4.0, max(0.5, rate))
                stretch = rate > 1.15
                # 원래 속도로 되돌려 16kHz 로 (2배속 그대로 일치율 90% → 되돌리면 95%)
                af = []
                if stretch:
                    r = rate
                    while r > 2.0:
                        af.append("atempo=0.5")
                        r /= 2.0
                    af.append(f"atempo={1.0 / r:.5f}")
                cmd = [engine.FFMPEG, "-v", "error", "-f", "s16le", "-ar", str(sess.sample_rate), "-ac", "1",
                       "-i", sess.pcm_path]
                if af:
                    cmd += ["-af", ",".join(af)]
                cmd += ["-ac", "1", "-ar", str(engine.SAMPLE_RATE), "-f", "f32le", "-"]
                raw = subprocess.run(cmd, capture_output=True, check=True,
                                     creationflags=engine.CREATE_NO_WINDOW).stdout
                audio = np.frombuffer(raw, np.float32)
                factor = rate if stretch else 1.0     # 늘린 소리 1초 = 들은 소리 1/rate 초

                def prog(stage, p, msg):
                    sess.progress, sess.message = p, msg
                    self.notify("web", {"title": sess.title, "stage": stage, "p": p, "msg": msg})

                try:
                    lines = engine.transcribe(audio, hint=sess.title, progress=prog, cancel=sess.cancel)
                finally:
                    engine.unload_model()

            # 소리 시간 → 영상 시간
            def to_video(t):
                sample = t / factor * sess.sample_rate
                return float(np.interp(sample, pairs[:, 0], pairs[:, 1]))
            mapped = []
            for l in lines:
                s, e = to_video(l.start), to_video(l.end)
                if e > s:
                    mapped.append(engine.Line(round(s, 2), round(e, 2), l.ja))
            mapped.sort(key=lambda l: l.start)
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

                def tprog(_st, p, _m):
                    sess.progress = p
                    self.save_subs(sess, lines, False, partial=True)
                    self.notify("web", {"title": sess.title, "stage": "translate", "p": p})
                try:
                    tr.translate(lines, tprog, sess.cancel)
                    translated = True
                except engine.TranslateError as e:      # 번역이 안 돼도 받아쓴 자막(과 번역된 앞부분)은 남긴다
                    warn = str(e)
            self.save_subs(sess, lines, translated)
            sess.status, sess.progress = "ready", 1.0
            sess.message = f"{len(lines)}줄" + (f" (번역 실패: {warn})" if warn else "")
            self.notify("web_done", {"title": sess.title, "lines": len(lines), "translated": translated})
        except engine.Cancelled:
            sess.status, sess.message = "cancelled", "취소했어요."
        except Exception as e:      # noqa: BLE001
            sess.status, sess.message = "error", str(e) or e.__class__.__name__
            self.notify("web_error", {"title": sess.title, "msg": sess.message})
        finally:
            sess.cleanup()

    # ---------- HTTP
    def handle(self, method, path, query, body):
        if path == "/ping":
            return {"app": "jp-subtitle", "version": SERVER_VERSION}
        if path == "/subs":
            key = query.get("key", [""])[0]
            d = self.load_subs(key)
            if not d:
                return {"status": "none"}
            mode = self.get_srt_mode()
            return {"status": "ready", "translated": d.get("translated", False), "partial": d.get("partial", False),
                    "mode": mode,
                    "lines": d["lines"]}
        if path == "/start" and method == "POST":
            for s in list(self.sessions.values()):          # 같은 영상 예전 세션은 정리
                if s.key == body.get("key") and s.status == "capturing":
                    s.cancel.set()
                    s.status = "cancelled"
                    s.cleanup()
            sess = Session(body.get("key", ""), body.get("title", ""), body.get("url", ""),
                           body.get("duration"), body.get("rate"), body.get("sampleRate"))
            self.sessions[sess.id] = sess
            self.notify("web", {"title": sess.title, "stage": "listen", "p": 0})
            return {"id": sess.id}
        sess = self.sessions.get(body.get("id") if method == "POST" else query.get("id", [""])[0])
        if path == "/audio" and method == "POST":
            if not sess or sess.status != "capturing":
                return {"ok": False, "error": "no session"}
            sess.add(base64.b64decode(body.get("pcm", "")), body.get("pairs", []))
            self.notify("web", {"title": sess.title, "stage": "listen", "p": sess.progress})
            return {"ok": True, "seconds": sess.samples / sess.sample_rate}
        if path == "/finish" and method == "POST":
            if not sess:
                return {"ok": False, "error": "no session"}
            if sess.status == "capturing":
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
                self._send(200, res)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", PORT), H)
        except OSError as e:
            self.error = f"포트 {PORT} 를 쓸 수 없어요 ({e})"
            return False
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        threading.Thread(target=self._janitor, daemon=True).start()
        return True

    def _janitor(self):
        """소리가 10분 넘게 안 온 세션은 정리 (탭을 닫았을 때 등)."""
        while True:
            time.sleep(60)
            now = time.time()
            for sid, s in list(self.sessions.items()):
                if s.status == "capturing" and now - s.touched > 600:
                    s.status = "cancelled"
                    s.cleanup()
                if s.status in ("ready", "error", "cancelled") and now - s.touched > 3600:
                    self.sessions.pop(sid, None)
