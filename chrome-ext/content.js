// 자막 메이커 — 페이지의 <video> 마다 작은 막대를 붙인다.
// [자막 만들기] → 처음부터 소리 없이 2배속으로 "미리 듣기" → 소리를 앱으로 보냄 → 앱이 받아쓰기·번역
// → 영상의 기본 자막 기능(TextTrack)으로 띄운다 (재생 위치에 정확히 맞고, 전체 화면에서도 보임).
(() => {
  if (window.__jpsubLoaded) return;
  window.__jpsubLoaded = true;

  // 미리 듣기 배속. 음높이 보정(preservesPitch)을 끄고 빨리 틀면 테이프 빨리 감기와 같아서, 앱이 그대로 되돌리면
  // 소리가 거의 안 상한다 (사람 자막 대비 오류: 원본 14.1%, 2배속 보정 끔 15.2%, 보정 켬 20.3%)
  const RATE = 2;
  const AUTO_RATE = 2;            // 주소만 넣기(나눠 듣기)
  const setRate = (v, r) => {
    if (v.preservesPitch !== false) v.preservesPitch = false;
    if (v.playbackRate !== r) v.playbackRate = r;
  };
  const MIN_W = 240, MIN_H = 135; // 이보다 작은 영상(광고·미리보기)엔 안 붙임
  const MIN_DUR = 20;
  const OVERLAP = 6;              // 나눠 들을 때 다음 구간과 겹쳐 듣는 시간 (서버 OVERLAP 과 같게)

  const msg = (m) =>
    new Promise((res) => {
      try {
        chrome.runtime.sendMessage(m, (r) => res(chrome.runtime.lastError ? null : r));
      } catch (e) {
        res(null);
      }
    });

  const api = (method, path, body) =>
    new Promise((res) => {
      try {
        chrome.runtime.sendMessage({ type: "api", method, path, body }, (r) => {
          if (chrome.runtime.lastError) res({ error: "ext" });
          else res(r || { error: "noapp" });
        });
      } catch (e) {
        res({ error: "ext" }); // 확장 프로그램을 새로 고쳤을 때 (페이지 새로 고침 필요)
      }
    });

  const muteTab = (muted, was) =>
    new Promise((res) => {
      try {
        chrome.runtime.sendMessage({ type: "muteTab", muted, was }, (r) => {
          res(chrome.runtime.lastError || !r ? { ok: false } : r);
        });
      } catch (e) {
        res({ ok: false });
      }
    });

  // 자막 모양 (툴바 아이콘에서 고름): size = 글자 크기 배율, pos = low(아래) | mid(조금 위) | top(맨 위)
  const CAP = { size: 1, pos: "low" };
  const CUE_LINE = { low: -2, mid: -5, top: 1 };      // 영상만 전체 화면일 때 쓰는 기본 자막의 줄 위치

  const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  // 다 만든 자막의 안내: 다 번역됐으면 "", 아니면 몇 줄이 왜 원문으로 남았는지 (영어 영상도 있어서 '일본어' 라고 안 함)
  const subsMsg = (s) => {
    const lines = s.lines || [];
    const left = lines.filter((l) => !(l.ko || "").trim()).length;
    const why = s.warn ? ` — ${s.warn}` : "";
    if (!left) return "";
    if (left === lines.length) return `원문 자막 (번역 안 됨)${why}`;
    return `${left}줄은 번역이 안 돼서 원문 그대로예요${why} · 앱 목록에서 [번역] 을 누르면 이어서 해요`;
  };
  const fmtMin = (sec) => {
    sec = Math.max(0, Math.round(sec));
    const m = Math.floor(sec / 60), s = sec % 60;
    return m ? `${m}분 ${s}초` : `${s}초`;
  };

  function videoKey(v) {
    const keep = ["v", "id", "vid", "video", "ep", "episode", "no", "e"];
    const p = new URLSearchParams(location.search);
    const kept = keep.filter((k) => p.has(k)).map((k) => `${k}=${p.get(k)}`).join("&");
    return `${location.hostname}${location.pathname}?${kept}|${Math.round(v.duration || 0)}`;
  }

  function toInt16Base64(chunks, total) {
    const out = new Int16Array(total);
    let o = 0;
    for (const c of chunks) {
      for (let i = 0; i < c.length; i++) {
        const x = Math.max(-1, Math.min(1, c[i]));
        out[o++] = x < 0 ? x * 0x8000 : x * 0x7fff;
      }
    }
    const bytes = new Uint8Array(out.buffer);
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(bin);
  }

  // 소리 조각 → 모노. 예전엔 왼쪽 소리만 써서, 좌우가 다른 영상(애니·노래)은 오류가 12.7 → 13.7% 로 늘었다.
  // 5.1 채널(왼·오·가운데…)은 대사가 가운데에 있으므로 가운데를 더 크게.
  function toMono(a) {
    const n = a.numberOfFrames, ch = a.numberOfChannels;
    const mix = ch >= 5 ? [0.3, 0.3, 0.4] : ch >= 2 ? [0.5, 0.5] : [1];
    const out = new Float32Array(n), one = new Float32Array(n);
    mix.forEach((g, k) => {
      a.copyTo(one, { planeIndex: k, format: "f32-planar" });
      for (let i = 0; i < n; i++) out[i] += one[i] * g;
    });
    return out;
  }

  class Ctrl {
    constructor(v) {
      this.v = v;
      this.state = "idle"; // idle | listening | processing | ready | error
      this.key = null;
      this.track = null;
      this.subsOn = true;
      this.lastHover = 0;
      this.lines = [];      // [{s, e, ko, ja}] — 자막은 영상 위에 직접 그린다 (사이트 플레이어가 기본 자막을 숨겨도 보이게)
      this.mode = "ko";
      this.makeBar();
      this.makeCap();
      const kick = () => this.renderCap();
      for (const ev of ["timeupdate", "seeked", "pause", "play", "ratechange"]) v.addEventListener(ev, kick);
      const loop = () => {
        if (this.v.paused || !this.v.isConnected) { this.raf = null; return; }
        this.renderCap();
        this.raf = requestAnimationFrame(loop);
      };
      const run = () => { if (!this.raf) this.raf = requestAnimationFrame(loop); };
      v.addEventListener("play", run);
      if (!v.paused) run();                  // 확장이 붙기 전에 이미 재생 중이면 play 신호가 다시 안 온다
      // 영상을 한 번 재생하면, 게임 등 다른 창을 눌러도 계속 재생되게 (일부 사이트는 창을 벗어나면 일부러 멈춘다).
      // page.js 가 이 표시를 보고 '창이 가려짐/초점 잃음' 신호를 사이트에 안 보낸다. 사이트별로 확장을 꺼 두면 안 함.
      const keep = () => {
        if (v.duration >= MIN_DUR && v.offsetWidth >= MIN_W) document.documentElement.dataset.jpsubKeep = "1";
      };
      v.addEventListener("playing", keep);
      if (!v.paused) keep();                 // 확장이 붙기 전에 이미 재생 중이던 영상
      const onMeta = () => this.loadSubs();
      v.addEventListener("loadedmetadata", onMeta);
      v.addEventListener("durationchange", onMeta);
      if (v.readyState >= 1) this.loadSubs();
    }

    // ---------- 막대
    makeBar() {
      const b = (this.bar = document.createElement("div"));
      b.className = "jpsub-bar";
      b.innerHTML = '<span class="jpsub-logo">자</span><span class="jpsub-text"></span>' +
        '<span class="jpsub-prog"><i></i></span><button class="jpsub-a"></button><button class="jpsub-b"></button>';
      this.tText = b.querySelector(".jpsub-text");
      this.tProg = b.querySelector(".jpsub-prog");
      this.tBar = b.querySelector(".jpsub-prog > i");
      this.bA = b.querySelector(".jpsub-a");
      this.bB = b.querySelector(".jpsub-b");
      for (const ev of ["click", "mousedown", "mouseup", "pointerdown", "pointerup", "dblclick"])
        b.addEventListener(ev, (e) => e.stopPropagation());
      this.bA.addEventListener("click", () => this.onA && this.onA());
      this.bB.addEventListener("click", () => this.onB && this.onB());
      b.addEventListener("mouseenter", () => (this.lastHover = Date.now() + 60000));
      b.addEventListener("mouseleave", () => (this.lastHover = Date.now()));
      document.documentElement.appendChild(b);
      this.render();
    }

    ui({ text = "", cls = "", prog = null, a = null, b = null }) {
      this.tText.textContent = text;
      this.tText.className = "jpsub-text" + (cls ? " jpsub-" + cls : "");
      this.tText.style.display = text ? "" : "none";
      this.tProg.style.display = prog === null ? "none" : "";
      if (prog !== null) this.tBar.style.width = Math.round(prog * 100) + "%";
      for (const [btn, spec, slot] of [[this.bA, a, "onA"], [this.bB, b, "onB"]]) {
        if (spec) {
          btn.textContent = spec.label;
          btn.className = spec.main ? "jpsub-main" : "";
          btn.style.display = "";
          this[slot] = spec.fn;
        } else {
          btn.style.display = "none";
          this[slot] = null;
        }
      }
    }

    render() {
      const s = this.state;
      if (s === "idle") {
        this.ui({ a: { label: "자막 만들기", main: true, fn: () => this.start() } });
      } else if (s === "ready") {
        this.ui({
          text: this.readyMsg || "",
          cls: "ok",
          a: { label: this.subsOn ? "자막 끄기" : "자막 켜기", fn: () => this.toggleSubs() },
          b: { label: "다시 만들기", fn: () => this.start() },
        });
      } else if (s === "error") {
        this.ui({ text: this.errMsg, cls: "bad", a: { label: "다시", fn: () => this.start() } });
      }
      // listening / processing 은 tick 에서 그림
    }

    position() {
      const v = this.v, b = this.bar;
      const fs = document.fullscreenElement;
      // 전체 화면이면 그 안으로 옮겨야 보인다 (영상 자체가 전체 화면이면 막대는 숨김 — 자막은 보임)
      const host = fs && fs !== v && fs.contains(v) ? fs : fs ? null : document.documentElement;
      if (host && b.parentNode !== host) host.appendChild(b);
      const r = v.getBoundingClientRect();
      const visible = host && r.width >= MIN_W && r.height >= MIN_H && (v.duration || 0) >= MIN_DUR &&
        r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
      const busy = this.state === "listening" || this.state === "processing" || this.state === "error";
      const hover = Date.now() - this.lastHover < 2500;
      const show = visible && (busy || hover || (this.state === "ready" && this.v.paused));
      b.classList.toggle("jpsub-show", !!show);
      if (show) {
        b.style.left = Math.max(4, r.left + 10) + "px";
        b.style.top = Math.max(4, r.top + 10) + "px";
      }
    }

    // ---------- 저장된 자막
    async loadSubs() {
      if (!(this.v.duration >= MIN_DUR) || this.state === "listening" || this.state === "processing") return;
      const key = videoKey(this.v);
      if (key === this.key && this.state === "ready") return;
      this.key = key;
      const r = await api("GET", "/subs?key=" + encodeURIComponent(key));
      if (r && r.status === "ready") {
        this.mainDur = this.v.duration;
        this.applyCues(r.lines, r.mode);
        this.state = "ready";
        this.readyMsg = r.partial ? "번역 중 — 지금 재생해도 돼요" : subsMsg(r);
        this.render();
        if (r.partial) this.followTranslation();      // 번역 중에 연 페이지도 번역되는 대로 바뀌게
      }
    }

    applyCues(lines, mode) {
      document.documentElement.dataset.jpsubKeep = "1";     // 자막 띄운 영상도 계속 재생 (위 playing 과 같은 까닭)
      this.lines = lines.slice().sort((a, b) => a.s - b.s);
      this.mode = mode;
      this.capKey = null;
      // 영상 자체가 전체 화면일 때만 쓰는 기본 자막 (그때는 위에 그린 자막이 안 보여서)
      const v = this.v;
      if (!this.track) this.track = v.addTextTrack("subtitles", "한국어 (자막 메이커)", "ko");
      const t = this.track;
      for (const c of Array.from(t.cues || [])) t.removeCue(c);
      for (const l of this.lines) {
        const cue = new VTTCue(l.s, l.e, this.cueText(l, mode));
        cue.line = CUE_LINE[CAP.pos];
        t.addCue(cue);
      }
      this.renderCap();
    }

    // 자막 크기·위치를 바꿨을 때 (보고 있는 자막에 바로)
    restyle() {
      this.v.style.setProperty("--jpsub-size", CAP.size);
      for (const c of Array.from((this.track && this.track.cues) || [])) c.line = CUE_LINE[CAP.pos];
      this.renderCap();
    }

    toggleSubs() {
      this.subsOn = !this.subsOn;
      this.renderCap();
      this.render();
    }

    // ---------- 영상 위에 그리는 자막
    makeCap() {
      const c = (this.cap = document.createElement("div"));
      c.className = "jpsub-cap";
      c.innerHTML = '<span class="jpsub-cap-box"></span>';
      this.capBox = c.firstChild;
      document.documentElement.appendChild(c);
    }

    lineAt(t) {
      const L = this.lines;
      let lo = 0, hi = L.length - 1, hit = -1;
      while (lo <= hi) {                       // 시작 시간이 t 이하인 마지막 줄
        const mid = (lo + hi) >> 1;
        if (L[mid].s <= t) { hit = mid; lo = mid + 1; } else hi = mid - 1;
      }
      return hit >= 0 && t < L[hit].e ? L[hit] : null;
    }

    renderCap() {
      const v = this.v, c = this.cap;
      if (!c) return;
      const fs = document.fullscreenElement;
      const nativeFs = fs === v;               // 영상만 전체 화면 → 기본 자막으로
      const on = this.state === "ready" && this.subsOn && this.lines.length && !this.inAd() && !OFF;
      if (this.track) {
        const want = on && nativeFs ? "showing" : "hidden";
        if (this.track.mode !== want) this.track.mode = want;
      }
      const l = on && !nativeFs ? this.lineAt(v.currentTime) : null;
      const host = fs && !nativeFs && fs.contains(v) ? fs : fs ? null : document.documentElement;
      if (!l || !host) { c.style.display = "none"; this.capKey = null; return; }
      if (c.parentNode !== host) host.appendChild(c);
      const key = l.s + "|" + (l.ko || "") + "|" + this.mode;
      if (key !== this.capKey) {
        this.capKey = key;
        const ko = l.ko || "";
        this.capBox.innerHTML = this.mode === "both" && ko
          ? `${esc(ko)}<span class="jpsub-cap-ja">${esc(l.ja)}</span>` : esc(ko || l.ja);
      }
      const r = v.getBoundingClientRect();
      const size = Math.max(15, Math.min(44, r.height * 0.052)) * CAP.size;
      c.style.display = "block";
      c.style.left = r.left + r.width / 2 + "px";
      if (CAP.pos === "top") {
        c.style.bottom = "auto";
        c.style.top = Math.max(0, r.top) + r.height * 0.06 + "px";
      } else {
        c.style.top = "auto";
        c.style.bottom = Math.max(0, innerHeight - r.bottom) + r.height * (CAP.pos === "mid" ? 0.2 : 0.09) + "px";
      }
      c.style.maxWidth = r.width * 0.9 + "px";
      c.style.fontSize = size + "px";
    }

    // ---------- 미리 듣기
    async start() {
      const v = this.v;
      const ping = await api("GET", "/ping");
      if (!ping || ping.app !== "jp-subtitle") {
        this.fail(ping && ping.error === "ext"
          ? "확장 프로그램이 새로 설치됐어요. 페이지를 새로 고침해 주세요."
          : "자막 메이커 앱이 꺼져 있어요. 앱을 켜고 다시 눌러 주세요.");
        return;
      }
      if (!(v.duration >= MIN_DUR) || !isFinite(v.duration)) {
        this.fail("길이를 알 수 없는 영상(라이브 방송 등)이에요.");
        return;
      }
      this.saved = { muted: v.muted, rate: v.playbackRate || 1, pitch: v.preservesPitch, time: v.currentTime };
      this.key = videoKey(v);
      this.chunks = [];
      this.chunkLen = 0;
      this.samples = 0;
      this.sentEnd = 0;
      this.pairs = [];
      this.sending = false;
      this.silentSince = null;
      this.heard = false;
      try {
        await this.openAudio();
      } catch (e) {
        this.fail(e.message || "이 영상은 소리를 가져올 수 없어요.");
        return;
      }
      const r = await api("POST", "/start", {
        key: this.key, title: document.title || "", url: location.href,
        duration: v.duration, rate: RATE, plain: true, sampleRate: this.sr || 0,
      });
      if (!r || !r.id) {
        this.closeAudio();
        this.fail("자막 메이커 앱에 연결하지 못했어요.");
        return;
      }
      this.sid = r.id;
      this.mainDur = v.duration;
      this.state = "listening";
      this.startedAt = this.farAt = Date.now();
      this.farT = 0;
      // 사이트가 "창을 벗어남 / 탭 가려짐"을 몰라서 영상을 안 멈추게 (page.js)
      document.documentElement.dataset.jpsubListening = "1";
      // 영상 대신 탭 소리를 끈다 — 소리 꺼진 영상은 크롬·사이트가 뒤에서 멈추기도 해서
      this.tabMute = await muteTab(true);
      v.muted = !this.tabMute.ok;
      await this.toStart();
      if (this.state !== "listening") return;       // 준비하는 사이 [중지] 를 누름
      setRate(v, RATE);
      try {
        await v.play();
      } catch (e) {
        /* 사용자가 직접 재생하면 이어짐 */
      }
      this.onEnded = () => { if (!this.inAd()) this.finish(); };
      v.addEventListener("ended", this.onEnded);
      // 그래도 멈추면 (다른 곳 클릭, 사이트가 멈춤 등) 바로 이어서 재생
      this.resumes = [];
      this.onPause = () => {
        if (this.state !== "listening" || v.ended) return;
        setTimeout(() => {
          if (this.state !== "listening" || !v.paused || v.ended) return;
          const now = Date.now();
          this.resumes = this.resumes.filter((t) => now - t < 10000);
          if (this.resumes.length >= 8) return; // 사이트가 계속 멈추면 싸우지 않음 (막대에 안내)
          this.resumes.push(now);
          v.play().catch(() => {});
        }, 300);
      };
      v.addEventListener("pause", this.onPause);
    }

    // 광고: 같은 <video> 에서 다른 영상(길이가 다름)이 재생되거나 유튜브가 광고 표시를 붙임
    inAd() {
      const v = this.v;
      if (v.closest && v.closest(".ad-showing, .ad-interrupting")) return true;
      return !!this.mainDur && isFinite(v.duration) && Math.abs(v.duration - this.mainDur) > 1.5;
    }

    async openAudio() {
      const v = this.v;
      const cap = v.captureStream ? v.captureStream.bind(v) : null;
      if (!cap) throw new Error("이 브라우저에서는 소리를 가져올 수 없어요.");
      let stream;
      try {
        stream = cap();
      } catch (e) {
        throw new Error("이 영상은 다른 사이트에서 불러온 것이라 소리를 가져올 수 없어요.");
      }
      // 소리만 쓴다: 화면 통로를 열어 두면 크롬이 화면을 계속 꺼내느라, 가려진 탭의 화면 처리를 못 끈다
      // (멈춰도 영상 재생과 소리 통로는 그대로. 영상 소스가 바뀌면 새 화면 통로가 생기므로 그때도 멈춤)
      const dropVideo = () => { for (const t of stream.getVideoTracks()) t.stop(); };
      dropVideo();
      stream.addEventListener("addtrack", dropVideo);
      if (!stream.getAudioTracks().length) {
        // 재생을 시작해야 소리 트랙이 생기는 플레이어
        await new Promise((res) => {
          const done = () => { stream.removeEventListener("addtrack", done); res(); };
          stream.addEventListener("addtrack", done);
          v.muted = true;
          v.play().catch(() => {});
          setTimeout(done, 4000);
        });
        if (!stream.getAudioTracks().length) throw new Error("이 영상에서 소리를 찾지 못했어요.");
      }
      if (window.MediaStreamTrackProcessor) return this.openReader(stream);
      if (this.auto) throw new Error("이 크롬은 너무 오래돼서 자동으로 들을 수 없어요. 크롬을 업데이트해 주세요.");
      const ctx = (this.ctx = new AudioContext());
      this.sr = ctx.sampleRate;
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const mute = ctx.createGain();
      mute.gain.value = 0; // 들은 소리는 스피커로 안 내보냄
      proc.connect(mute);
      mute.connect(ctx.destination);
      proc.onaudioprocess = (e) => this.onAudio(e.inputBuffer.getChannelData(0));
      this.proc = proc;
      this.nodes = [proc, mute];
      // 영상 소스가 바뀌면(광고 뒤 등) 크롬이 소리 통로를 새로 만든다 → 새 통로로 다시 연결
      const attach = () => {
        const tr = stream.getAudioTracks().filter((t) => t.readyState === "live").pop();
        if (!tr || !this.ctx || tr === this.curTrack) return;
        try { this.src && this.src.disconnect(); } catch (e) {}
        this.curTrack = tr;
        this.src = ctx.createMediaStreamSource(new MediaStream([tr]));
        this.src.connect(proc);
      };
      this.curTrack = null;
      this.src = null;
      attach();
      stream.addEventListener("addtrack", attach);
      stream.addEventListener("removetrack", attach);
      this.reattach = attach;
      if (ctx.state === "suspended") await ctx.resume().catch(() => {});
    }

    // 영상 소리 통로에서 소리 조각을 바로 읽는다. AudioContext 와 달리 사람이 클릭하지 않아도 되고
    // (자동으로 듣는 창), 영상 소리가 꺼져 있어도 소리가 그대로 온다.
    openReader(stream) {
      this.sr = 0;
      this.readGen = (this.readGen || 0) + 1;
      const attach = () => {
        const tr = stream.getAudioTracks().filter((t) => t.readyState === "live").pop();
        if (!tr || tr === this.curTrack) return;
        this.curTrack = tr;
        try { this.reader && this.reader.cancel(); } catch (e) {}
        const rd = (this.reader = new MediaStreamTrackProcessor({ track: tr }).readable.getReader());
        const gen = this.readGen;
        (async () => {
          try {
            while (gen === this.readGen) {
              const { value: a, done } = await rd.read();
              if (done) break;
              try {
                if (!this.sr) this.sr = a.sampleRate;
                if (a.sampleRate === this.sr && gen === this.readGen) {
                  this.onAudio(toMono(a));
                }
              } finally {
                a.close();
              }
            }
          } catch (e) { /* 통로가 닫힘 */ }
        })();
      };
      this.curTrack = null;
      attach();
      stream.addEventListener("addtrack", attach);
      stream.addEventListener("removetrack", attach);
      this.reattach = attach;
    }

    closeAudio() {
      this.readGen = (this.readGen || 0) + 1;
      try { this.reader && this.reader.cancel(); } catch (e) {}
      this.reader = null;
      try { for (const n of this.nodes || []) n.disconnect(); } catch (e) {}
      try { this.src && this.src.disconnect(); } catch (e) {}
      this.src = null;
      this.reattach = null;
      try { this.ctx && this.ctx.close(); } catch (e) {}
      this.nodes = null;
      this.ctx = null;
    }

    onAudio(data) {
      if (this.state !== "listening" || this.v.paused || this.v.seeking) return;
      // 건너뛰기·재생 시작 직후 0.4초는 버림: 그 전 위치의 소리가 통로에 남아 있다가 새 위치 소리처럼 섞여 들어옴
      if (performance.now() < (this.settleUntil || 0)) return;
      if (this.inAd()) { this.rateFixes = 0; return; } // 광고 소리는 안 모음, 배속도 안 건드림
      if (this.auto) {
        const t = this.v.currentTime, [, e] = this.auto.seg, s = this.partFrom();
        // 맡은 구간 밖이면 (광고 뒤 처음으로 돌아감 등) 안 모으고 구간 시작으로
        if (this.jumped(t)) return;
        if (t < s - 1 || t > e + OVERLAP + 10) { this.seekPart(); return; }
        if (!this.auto.last && t >= e + OVERLAP) { this.finish(); return; }
        if (t > this.pos + 0.01) { this.pos = t; this.movedAt = Date.now(); }
      }
      if (!(this.tabMute && this.tabMute.ok) && !this.v.muted) this.v.muted = true; // 탭 음소거가 안 될 때만
      const c = new Float32Array(data);
      this.chunks.push(c);
      this.chunkLen += c.length;
      this.samples += c.length;
      this.pairs.push([this.samples, this.v.currentTime]);
      let peak = 0;
      for (let i = 0; i < c.length; i += 16) peak = Math.max(peak, Math.abs(c[i]));
      if (peak > 0.0005) this.heard = true;
      if (this.chunkLen >= (this.sr || 48000)) this.send(); // 1초마다
      // 플레이어가 배속을 되돌리면 다시
      const want = this.auto ? AUTO_RATE : RATE;
      if (this.v.preservesPitch !== false) this.v.preservesPitch = false;
      if (this.v.playbackRate !== want && !this.rateGaveUp) {
        this.rateFixes = (this.rateFixes || 0) + 1;
        if (this.rateFixes > 20) this.rateGaveUp = true;
        else setRate(this.v, want);
      }
      if (this.v.duration && this.v.currentTime >= this.v.duration - 0.25) this.finish();
    }

    // 듣던 곳(pos)에서 갑자기 앞으로 건너뛰었나? 사이트가 처음에 한 번 옮기는 것(이어 보기 등)이면 되돌리고,
    // 되돌려도 또 건너뛰면 사이트가 못 보게 하는 곳(시작 전 대기 화면·휴식 시간)이니 받아들인다.
    // (예전엔 끝없이 되돌리다 그 토막이 안 끝나 작업 전체가 실패하거나, 앞부분을 말없이 빠뜨렸다)
    jumped(t) {
      if (t <= this.pos + 5) return false;
      const now = Date.now();
      if (now - (this.jumpAt || 0) < 1000) return true;       // 방금 되돌림 → 자리 잡을 틈
      if (now - (this.jumpAt || 0) > 30000) this.jumps = 0;    // 한참 전 일은 따로 셈
      if ((this.jumps = (this.jumps || 0) + 1) <= 3) {
        this.jumpAt = now;
        try { this.v.currentTime = this.pos; } catch (e) {}
        return true;
      }
      this.jumps = 0;
      this.movedAt = now;
      if (t >= this.auto.seg[1]) { this.finish(); return true; }     // 맡은 구간 끝까지 통째로 건너뜀
      this.pos = t;
      return false;
    }

    // 듣기가 한참 제자리면: 살짝 다시 이동 → 그래도면 새 탭으로 → 새 탭도 그러면 들은 데까지만
    checkStuck() {
      const v = this.v, still = Date.now() - this.movedAt;
      if (this.inAd()) { this.movedAt = Date.now(); return; }
      // 사이트가 끝 시각에서 영상을 멈춰 두는 경우 (다시 틀어도 바로 멈춤)
      if (still > 15000 && v.paused && this.auto.last && this.pos > this.auto.seg[0] + (this.auto.seg[1] - this.auto.seg[0]) * 0.5) {
        this.finish();
      } else if (still > 15000 && !this.auto.last && this.pos >= this.auto.seg[1]) {
        this.finish();                    // 맡은 구간은 다 들었고 겹쳐 듣는 몇 초에서 막힘
      } else if (still > 60000) {
        if (this.auto.final) this.finish();
        else this.fail("듣기가 멈춤");
      } else if (still > 25000 && !this.nudged) {
        this.nudged = true;
        try { v.currentTime = this.pos; } catch (e) {}
        v.play().catch(() => {});
      } else if (still < 5000) this.nudged = false;
    }

    async send(final = false) {
      if (this.sending && !final) return;
      while (this.sending) await new Promise((r) => setTimeout(r, 50));
      if (!this.chunkLen) return;
      this.sending = true;
      const chunks = this.chunks, len = this.chunkLen, pairs = this.pairs;
      this.chunks = []; this.chunkLen = 0; this.pairs = [];
      // 잠깐 못 보냈다고 그 토막을 버리지 않게 몇 번 다시 (end 로 앱이 같은 조각을 두 번 넣지 않음)
      const body = { id: this.sid, pcm: toInt16Base64(chunks, len), pairs, sr: this.sr,
        end: (this.sentEnd = (this.sentEnd || 0) + len) };
      let r;
      for (let k = 0; k < 6; k++) {
        r = await api("POST", "/audio", body);
        if (!r || r.error !== "noapp" || this.state === "error") break;
        await new Promise((s) => setTimeout(s, 500 * (k + 1)));
      }
      this.sending = false;
      if (r && r.error && this.state === "listening") this.fail("자막 메이커 앱과 연결이 끊겼어요.");
    }

    restore() {
      const v = this.v;
      if (this.onEnded) v.removeEventListener("ended", this.onEnded);
      if (this.onPause) v.removeEventListener("pause", this.onPause);
      this.onPause = null;
      delete document.documentElement.dataset.jpsubListening;
      v.pause();
      v.playbackRate = this.saved ? this.saved.rate : 1;
      v.preservesPitch = !(this.saved && this.saved.pitch === false);
      v.muted = this.saved ? this.saved.muted : false;
      if (this.tabMute && this.tabMute.ok) muteTab("restore", this.tabMute.was);
      this.tabMute = null;
      try { v.currentTime = 0; } catch (e) {}
    }

    async finish() {
      if (this.state !== "listening") return;
      this.state = "processing";
      this.procMsg = "자막 만드는 중…";
      this.procProg = 0;
      await this.send(true);
      this.closeAudio();
      this.restore();
      if (!this.heard && !this.auto) {       // 나눠 듣기는 조용한 토막도 있을 수 있음 (모두 조용하면 앱이 알려 줌)
        api("POST", "/cancel", { id: this.sid });
        this.fail("소리가 들리지 않았어요. 이 사이트는 소리를 가져올 수 없는 것 같아요.");
        return;
      }
      await api("POST", "/finish", { id: this.sid, silent: !this.heard });
      if (this.auto) { msg({ type: "autoPartDone" }); return; }
      this.poll();
    }

    async stop() {
      if (this.state === "listening") {
        this.closeAudio();
        this.restore();
        await api("POST", "/cancel", { id: this.sid });
      } else if (this.state === "processing") {
        await api("POST", "/cancel", { id: this.sid });
      }
      this.state = "idle";
      this.render();
    }

    async poll() {
      while (this.state === "processing") {
        const r = await api("GET", "/status?id=" + this.sid);
        if (r.status === "ready") {
          this.state = "idle";
          this.key = null;
          await this.loadSubs();
          if (this.state === "ready") {
            if (!this.readyMsg) this.readyMsg = "✔ 자막 준비 완료 — 재생하세요";
            this.render();
          }
          return;
        }
        if (r.status === "error" || r.status === "cancelled" || r.status === "none" || r.error) {
          this.fail(r.message || (r.error ? "자막 메이커 앱과 연결이 끊겼어요." : "자막을 만들지 못했어요."));
          return;
        }
        if (r.status === "translate") {
          // 받아쓰기가 끝났으면 바로 볼 수 있게: 번역은 앞에서부터 재생보다 훨씬 빨리 채워진다
          const s = await api("GET", "/subs?key=" + encodeURIComponent(this.key));
          if (s && s.status === "ready") {
            this.mainDur = this.v.duration;
            this.applyCues(s.lines, s.mode);
            this.state = "ready";
            this.render();
            this.followTranslation();
            return;
          }
        }
        const name = { queued: "차례 기다리는 중", asr: "받아쓰기", translate: "번역" }[r.status] || "처리 중";
        this.procMsg = `${name} ${r.status === "queued" ? "" : Math.round((r.progress || 0) * 100) + "%"}`;
        this.procProg = r.progress || 0;
        await new Promise((res) => setTimeout(res, 1000));
      }
    }

    // 번역이 끝날 때까지 2초마다 새로 번역된 줄을 자막에 반영 (재생 중이어도 됨).
    // 자막 파일의 partial 이 풀릴 때까지 따라간다 — 예전엔 상태 확인이 한 번만 실패해도 멈춰서
    // 앞부분만 한국어이고 뒤는 끝까지 원문으로 남았다
    async followTranslation() {
      if (this.following) return;
      this.following = true;
      const key = this.key;
      let fails = 0, lastDone = -1, still = Date.now();
      try {
        while (this.state === "ready" && this.key === key) {
          await new Promise((res) => setTimeout(res, 2000));
          const s = await api("GET", "/subs?key=" + encodeURIComponent(key));
          if (!s || s.status !== "ready" || !s.lines) {      // 앱이 잠깐 응답 안 함 → 조금 더 기다림
            if (++fails >= 60) { this.readyMsg = "자막 메이커 앱과 연결이 끊겼어요 — 페이지를 새로 고침해 주세요"; break; }
            continue;
          }
          fails = 0;
          if (this.key !== key || this.state !== "ready") break;
          this.updateCues(s.lines, s.mode);
          if (!s.partial) { this.readyMsg = subsMsg(s) || "✔ 자막 준비 완료"; break; }
          const done = s.lines.filter((l) => (l.ko || "").trim()).length;
          if (s.note && !done) {                              // 내 컴퓨터 번역: 처음엔 모델 받는 중·불러오는 중
            still = Date.now();
            this.readyMsg = s.note + " — 원문 자막은 지금 볼 수 있어요";
            this.render();
            continue;
          }
          if (done !== lastDone) { lastDone = done; still = Date.now(); }
          if (Date.now() - still > 5 * 60 * 1000) {          // 5분 넘게 그대로 = 앱이 꺼졌거나 번역이 멈춤
            this.readyMsg = "번역이 멈춘 것 같아요 — 앱 목록에서 [번역] 을 누르면 남은 줄을 이어서 해요";
            break;
          }
          this.readyMsg = `번역 중 ${Math.round(done * 100 / Math.max(1, s.lines.length))}% — 지금 재생해도 돼요`;
          this.render();
        }
      } finally {
        this.following = false;
        this.render();
      }
    }

    cueText(l, mode) {
      const ko = l.ko || "";
      return mode === "both" && ko ? `${esc(ko)}\n<c.ja>${esc(l.ja)}</c>` : esc(ko || l.ja);
    }

    // 줄 수가 같으면 바뀐 글자만 바꿈 (보고 있는 자막이 깜빡이지 않게)
    updateCues(lines, mode) {
      const cues = this.track ? Array.from(this.track.cues || []) : [];
      if (cues.length !== lines.length || this.lines.length !== lines.length) return this.applyCues(lines, mode);
      const sorted = lines.slice().sort((a, b) => a.s - b.s);
      sorted.forEach((l, i) => {
        this.lines[i] = l;
        const text = this.cueText(l, mode);
        if (cues[i].text !== text) cues[i].text = text;
      });
      this.renderCap();
    }

    fail(text) {
      if (this.state === "listening") { this.closeAudio(); this.restore(); }
      this.state = "error";
      this.errMsg = text;
      this.render();
      if (this.auto) msg({ type: "autoFail", msg: text });
    }

    // ---------- 나눠 듣기: 맡은 구간만 (최소화된 창, 클릭 없이)
    async startPart(role) {
      const v = this.v;
      this.auto = role;
      this.saved = { muted: true, rate: 1, time: 0 };
      this.key = role.key;
      this.chunks = []; this.chunkLen = 0; this.samples = 0; this.sentEnd = 0; this.pairs = [];
      this.sending = false; this.heard = false; this.seeks = [];
      try {
        await this.openAudio();
      } catch (e) {
        this.fail(e.message || "이 영상은 소리를 가져올 수 없어요.");
        return;
      }
      const r = await api("POST", "/start", {
        key: role.key, title: role.title, url: location.href, duration: role.duration,
        rate: AUTO_RATE, plain: true, sampleRate: this.sr || 0, auto: role.job, part: role.part,
      });
      if (!r || !r.id) { this.closeAudio(); this.fail("자막 메이커 앱에 연결하지 못했어요."); return; }
      this.sid = r.id;
      this.mainDur = role.duration;
      this.state = "listening";
      this.startedAt = this.movedAt = Date.now();
      this.pos = this.partFrom();         // 여기까지 들음
      this.tabMute = { ok: false };       // 탭 소리는 확장 프로그램이 이미 꺼 둠 (되돌리지 않음)
      document.documentElement.dataset.jpsubListening = "1";
      v.muted = true;                     // 클릭 없이 재생하려면 영상 소리를 꺼야 함 (소리는 그래도 받아짐)
      if (role.part > 0) { this.watchSettle(); this.seekPart(true); }
      else await this.toStart();
      if (this.state !== "listening") return;
      this.movedAt = Date.now();
      setRate(v, AUTO_RATE);
      v.play().catch(() => {});
      this.onEnded = () => { if (!this.inAd()) this.finish(); };
      v.addEventListener("ended", this.onEnded);
      this.resumes = [];
      this.onPause = () => {
        if (this.state !== "listening" || v.ended) return;
        setTimeout(() => {
          if (this.state !== "listening" || !v.paused || v.ended) return;
          const now = Date.now();
          this.resumes = this.resumes.filter((t) => now - t < 10000);
          if (this.resumes.length >= 8) return;
          this.resumes.push(now);
          v.play().catch(() => {});
        }, 300);
      };
      v.addEventListener("pause", this.onPause);
    }

    // 다른 위치로 건너뛴 뒤에만 0.4초를 버린다. 예전엔 재생이 (다시) 시작될 때마다 버려서,
    // 영상이 끊겼다 이어질 때마다 대사가 0.8초(2배속)씩 빠졌다 — 그때 통로에 남은 소리는 바로 앞 소리라 버리면 안 됨
    watchSettle() {
      const v = this.v;
      const drop = () => { this.settleUntil = performance.now() + 400; };
      this.jumpedTo = true;
      drop();
      if (this.onSettle) return;
      this.onSettle = (e) => {
        if (e.type !== "playing") { this.jumpedTo = true; drop(); }
        else if (this.jumpedTo) { this.jumpedTo = false; drop(); }
      };
      for (const ev of ["seeking", "seeked", "playing"]) v.addEventListener(ev, this.onSettle);
    }

    // 맨 앞부터 들을 때: 멈춰 둔 채 처음으로 옮기고, 통로에 남은 소리가 다 빠진 뒤 재생한다 → 첫마디를 안 버려도 됨
    async toStart() {
      const v = this.v, wait = (ms) => new Promise((r) => setTimeout(r, ms));
      this.watchSettle();
      if (this.inAd()) { try { v.currentTime = 0; } catch (e) {} return; }
      this.settleUntil = Infinity;
      const quiet = v.paused && v.currentTime < 0.05;        // 아직 튼 적 없음 → 남은 소리도 없음
      if (!quiet) {
        v.pause();
        try { v.currentTime = 0; } catch (e) {}
        for (let i = 0; i < 30 && (v.seeking || v.currentTime > 0.05); i++) await wait(100);
        await wait(500);
      }
      const ok = v.paused && !v.seeking && v.currentTime < 0.05;    // 그사이 사이트가 다시 틀었으면 예전처럼 0.4초 버림
      this.jumpedTo = !ok;
      this.settleUntil = ok ? 0 : performance.now() + 400;
    }

    seekPart(first) {
      const now = Date.now();
      this.seeks = (this.seeks || []).filter((t) => now - t < 3000);
      if (!first && this.seeks.length) return;     // 3초에 한 번까지만
      this.seeks.push(now);
      try { this.v.currentTime = this.partFrom(); } catch (e) {}
      setRate(this.v, AUTO_RATE);
    }

    // 첫 구간이 아니면 경계보다 조금 앞에서부터 듣는다 (앞 구간과 겹쳐서 문장이 안 잘리게)
    partFrom() {
      return this.auto.part > 0 ? Math.max(0, this.auto.seg[0] - OVERLAP) : 0;
    }

    tick() {
      if (!this.v.isConnected) { this.bar.remove(); this.cap.remove(); return false; }
      if (this.state === "listening") {
        if (this.reattach && (!this.curTrack || this.curTrack.readyState !== "live")) this.reattach();
        if (this.auto) { this.checkStuck(); if (this.state !== "listening") return true; }
        const v = this.v, d = this.mainDur || v.duration || 1;
        // 사이트가 끝 시각에서 자꾸 멈춰 세움 (영상 파일은 조금 더 남았지만 다 들은 것)
        // (멈춘 횟수로는 못 잼: 가려진 탭은 크롬이 타이머를 1초에 한 번으로 늦춘다)
        if (!this.auto) {
          if (v.currentTime > (this.farT || 0) + 0.5 || this.inAd()) { this.farT = v.currentTime; this.farAt = Date.now(); }
          else if (v.paused && v.currentTime > d * 0.95 && Date.now() - this.farAt > 15000) { this.finish(); return true; }
        }
        const left = (d - v.currentTime) / (v.playbackRate || 1);
        const hint = "";
        this.ui({
          text: `미리 듣는 중 ${Math.round((v.currentTime / d) * 100)}% · 약 ${fmtMin(left)} 남음${hint}`,
          prog: v.currentTime / d,
          a: { label: "중지", fn: () => this.stop() },
        });
        if (this.auto && v.paused && !v.ended && Date.now() - (this.lastKick || 0) > 5000) {
          this.lastKick = Date.now();
          v.muted = true;
          v.play().catch(() => {});
        }
        if (this.inAd())
          this.tText.textContent = "광고 중 — 끝나면 이어서 들어요";
        else if (v.paused && !v.ended && Date.now() - this.startedAt > 3000)
          this.tText.textContent = (this.resumes || []).length >= 8
            ? "이 사이트가 영상을 계속 멈춰요 — 이 탭을 띄워 두세요"
            : "일시정지됨 — 재생하면 이어서 들어요";
      } else if (this.state === "processing") {
        this.ui({ text: this.procMsg, prog: this.procProg, a: { label: "취소", fn: () => this.stop() } });
      }
      this.renderCap();                              // 멈춰 있을 때·창 크기 바뀔 때도 자리 맞춤
      this.position();
      return true;
    }
  }

  // ---------- 켜기·끄기 (툴바 아이콘). 꺼진 페이지는 막대·자막을 숨기고 미리 듣기를 멈춘다.
  // 앱의 "주소만 넣기"(나눠 듣는 창)는 사용자가 직접 시킨 것이라 꺼져 있어도 그대로.
  let OFF = false;
  const topHost = (() => {
    try {
      const a = location.ancestorOrigins;
      return a && a.length ? new URL(a[a.length - 1]).host : location.host;
    } catch (e) { return location.host; }
  })();
  async function applyOff() {
    const { off = false, offSites = [] } = await chrome.storage.local.get(["off", "offSites"]).catch(() => ({}));
    OFF = !!off || offSites.includes(topHost);
    if (OFF) document.documentElement.dataset.jpsubOff = "1";
    else delete document.documentElement.dataset.jpsubOff;
    for (const [, c] of ctrls) {
      if (OFF && !c.auto && c.state === "listening") c.stop();
      c.renderCap();
    }
    if (window === top) msg({ type: "offState", off: OFF });
  }
  async function applyCap() {
    const { capSize, capPos } = await chrome.storage.local.get(["capSize", "capPos"]).catch(() => ({}));
    CAP.size = capSize >= 0.5 && capSize <= 3 ? capSize : 1;
    CAP.pos = CUE_LINE[capPos] ? capPos : "low";
    for (const [, c] of ctrls) c.restyle();
  }
  chrome.storage.onChanged.addListener((ch, area) => {
    if (area !== "local") return;
    if (ch.off || ch.offSites) applyOff();
    if (ch.capSize || ch.capPos) applyCap();
  });

  // ---------- 영상 찾기
  const ctrls = new Map();
  function scan() {
    for (const v of document.querySelectorAll("video")) if (!ctrls.has(v)) {
      ctrls.set(v, new Ctrl(v));
      ctrls.get(v).restyle();
    }
    for (const [v, c] of ctrls) if (!c.tick()) ctrls.delete(v);
  }
  setInterval(scan, 250);
  applyOff();
  applyCap();
  document.addEventListener("mousemove", (e) => {
    for (const [v, c] of ctrls) {
      const r = v.getBoundingClientRect();
      if (e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom) {
        c.lastHover = Math.max(c.lastHover, Date.now());
      }
    }
  }, { passive: true, capture: true });

  // ---------- 나눠 듣기 (앱이 주소를 주면 확장 프로그램이 연 최소화된 창)
  async function autoMain() {
    // 앱이 크롬에 연 넘겨받기 페이지 → 확장 프로그램이 작업을 맡음
    if (location.host === "127.0.0.1:47321" && location.pathname.startsWith("/auto/")) {
      const s = window.screen;      // 듣는 창을 이 화면 오른쪽 아래 구석에 놓으려고
      if (window === top) msg({ type: "autoClaim", id: location.pathname.split("/")[2],
        screen: { w: s.availWidth, h: s.availHeight, x: s.availLeft || 0, y: s.availTop || 0 } });
      return;
    }
    let role = await msg({ type: "autoRole" });
    if (!role || !role.job) return;
    document.documentElement.dataset.jpsubListening = "1";
    if (window === top) msg({ type: "autoTitle", title: document.title || "" });
    const reported = new Set();
    const kicked = new Set();
    const t0 = Date.now();
    while (true) {
      // 길이를 아직 모르는 영상은 소리 끈 채로 재생해 불러오게 (소리 끈 재생은 클릭 없이 됨)
      for (const [v] of ctrls) {
        if (!(v.duration > 0) && !kicked.has(v)) {
          kicked.add(v);
          v.muted = true;
          v.play().catch(() => {});
        }
      }
      if (role.phase === "probe") {
        for (const [v] of ctrls) {
          if (v.duration >= MIN_DUR && isFinite(v.duration) && !reported.has(v)) {
            reported.add(v);
            msg({ type: "autoProbe", duration: v.duration, key: videoKey(v), title: document.title || "" });
          }
        }
        if (window === top && Date.now() - t0 > 90000) {
          msg({ type: "autoFail", msg: "이 페이지에서 영상을 찾지 못했어요. 크롬에서 영상을 열고 직접 [자막 만들기]를 눌러 주세요." });
          return;
        }
      } else {
        for (const [v, c] of ctrls) {
          if (isFinite(v.duration) && Math.abs(v.duration - role.duration) < 2 && c.state !== "listening") {
            msg({ type: "autoLive" });
            c.startPart(role);
            return;
          }
        }
        if (window === top && Date.now() - t0 > 120000) {
          msg({ type: "autoFail", msg: "나눠 듣는 창에서 영상이 열리지 않았어요. 크롬에서 직접 [자막 만들기]를 눌러 주세요." });
          return;
        }
      }
      await new Promise((r) => setTimeout(r, 1000));
      if (role.phase === "probe") {
        const r2 = await msg({ type: "autoRole" });
        if (!r2 || !r2.job) return;          // 작업이 끝났거나 취소됨
        role = r2;
      }
    }
  }
  autoMain();

  // 시험용: 주소 끝에 #jpsub-autotest 가 있으면 첫 영상에서 바로 시작
  if (location.hash.includes("jpsub-autotest")) {
    const t = setInterval(() => {
      for (const [, c] of ctrls) {
        if (c.v.duration >= MIN_DUR) {
          clearInterval(t);
          if (c.state !== "ready") c.start();
          return;
        }
      }
    }, 500);
  }
})();
