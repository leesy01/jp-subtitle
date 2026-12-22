// 페이지(content.js)는 사이트 주소로 요청하게 돼서 내 컴퓨터(127.0.0.1)로 바로 못 보낸다 →
// 확장 프로그램 쪽에서 대신 보내 준다.
// + 나눠 듣기: 앱이 주소만 주면 최소화된 창을 열어 영상을 여러 구간으로 나눠 동시에 듣게 한다.
const BASE = "http://127.0.0.1:47321";
const MAX_PARTS = 15;        // 2배속 × 15토막 (2시간 30분 → 듣기 약 5분). 탭은 1초 간격으로 열어 사이트 부담을 줄임
const PARKS = 6;             // 영상이 안 열려 차례를 기다리게 한 토막을 다시 열어 보는 횟수
const STUCK_MS = 25000;       // 토막 탭이 이만큼 지나도 듣기를 시작 못 하면 차례를 기다리게
const RETRY = 1;             // 토막 하나가 실패하면 그 토막만 새 탭으로 한 번 더
const PART_MIN = 150;       // 구간 하나가 이보다 짧아지게는 안 나눔 (초). 17분 영상은 7토막 → 듣기 약 2분 30초

const call = (method, path, body) =>
  fetch(BASE + path, method === "POST"
    ? { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) }
    : {}).then((r) => r.json()).catch(() => ({ error: "noapp" }));

// ---------- 나눠 듣기 상태 (서비스 워커가 쉬었다 깨도 남게 storage.session 에)
let JOBS = null;            // id → {url, windowId, tabs: {tabId: part|-1}, probes: [], planned, plan}
const load = async () => {
  if (!JOBS) JOBS = (await chrome.storage.session.get("jobs")).jobs || {};
  return JOBS;
};
const save = () => chrome.storage.session.set({ jobs: JOBS });
const jobOfTab = (tabId) => {
  for (const [id, j] of Object.entries(JOBS || {})) if (j.tabs && tabId in j.tabs) return [id, j];
  return [null, null];
};

async function claim(id, claimTabId, scr) {
  await load();
  if (JOBS[id]) return;
  const info = await call("GET", "/auto/info?id=" + id);
  if (!info || !info.ok) return;
  // 처음부터 최소화하면 크롬이 영상 불러오기를 미룬다 (한 번도 보인 적 없는 탭) →
  // 화면 구석에 작게, 입력은 안 빼앗게 열었다가 토막마다 영상이 시작되면 최소화
  // (창이 화면 밖이면 크롬이 만들기를 거부하므로 화면 안 오른쪽 아래)
  const W = 420, H = 260, s = scr && scr.w ? scr : { w: 1280, h: 720, x: 0, y: 0 };
  const win = await chrome.windows.create({ url: info.url, state: "normal", focused: false, width: W, height: H,
    left: Math.round(s.x + s.w - W), top: Math.round(s.y + s.h - H) }).catch(() => null);
  if (!win) {
    await call("POST", "/auto/fail", { id, msg: "크롬에서 듣는 창을 열지 못했어요." });
    return;
  }
  const tabId = win.tabs[0].id;
  // 탭이 "내 역할이 뭐지?" 하고 묻기 전에 먼저 적어 둔다 (빨리 뜨는 페이지면 역할 없음으로 끝나 버림)
  JOBS[id] = { url: info.url, windowId: win.id, tabs: { [tabId]: -1 }, probes: [], planned: false,
    force: info.parts || 0, plan: null, done: [], title: "" };
  await save();
  await chrome.tabs.update(tabId, { muted: true }).catch(() => {});
  setTimeout(() => chrome.tabs.remove(claimTabId).catch(() => {}), 300);
  // 구석 창이 다른 창에 완전히 가려지면 크롬은 그것도 "안 보임"으로 쳐서 영상을 안 불러온다 →
  // 2.5초 안에 영상을 못 찾으면 그때만 창을 앞으로 (토막 탭을 다 열고 나면 다시 최소화)
  setTimeout(async () => {
    await load();
    const j = JOBS[id];
    if (j && !j.probes.length) {
      j.needFocus = true;
      await save();
      chrome.windows.update(j.windowId, { focused: true }).catch(() => {});
    }
  }, 2500);
}

async function plan(id) {
  await load();
  const j = JOBS[id];
  if (!j || j.planned) return;
  // 가장 긴 영상이 본편 (광고·미리보기는 짧다)
  const best = j.probes.slice().sort((a, b) => b.duration - a.duration)[0];
  if (!best) return;
  j.planned = true;
  const d = best.duration;
  const n = j.force || Math.max(1, Math.min(MAX_PARTS, Math.ceil(d / PART_MIN)));
  const segs = [];
  for (let k = 0; k < n; k++) segs.push([(d * k) / n, (d * (k + 1)) / n]);
  j.plan = { key: best.key, duration: d, title: j.title || best.title, segs };
  const r = await call("POST", "/auto/plan", { id, key: best.key, duration: d, title: j.plan.title, segs });
  if (!r || !r.ok) return fail(id, null);
  j.tabs[best.tabId] = 0;                       // 처음 연 탭이 첫 구간
  await save();
  for (let k = 1; k < n; k++) {
    await new Promise((r) => setTimeout(r, 1000));
    if (!JOBS[id]) return;
    await openPart(id, k);
  }
  await hideSoon(id);
}

// 새 탭을 잠깐 앞에 보여 줘야 영상이 시작된다 → 다 열고 몇 초 뒤 창을 최소화
async function hideSoon(id) {        // (토막을 여는 중이면 다 열고 나서 내린다)
  await new Promise((r) => setTimeout(r, 3000));
  const j = JOBS[id];
  if (j && !FILLING.has(id)) chrome.windows.update(j.windowId, { state: "minimized" }).catch(() => {});
}

async function openPart(id, k) {
  const j = JOBS[id];
  let why = "";
  const t = await chrome.tabs.create({ windowId: j.windowId, url: j.url, active: true })
    .catch((e) => { why = String(e && e.message || e); return null; });
  if (!t) return fail(id, "나눠 듣는 탭을 열지 못했어요. (" + why + ")");
  j.tabs[t.id] = k;                             // 역할 먼저 (위 claim 과 같은 이유)
  await save();
  await chrome.tabs.update(t.id, { muted: true }).catch(() => {});
  setTimeout(() => checkLive(id, t.id), STUCK_MS);
}

// 연 지 한참 됐는데 듣기를 시작 못 한 탭 (연결이 꽉 차면 페이지조차 안 열려서 탭 안에서는 알릴 수 없다)
async function checkLive(id, tabId) {
  await load();
  const j = JOBS[id];
  if (!j || !(tabId in j.tabs) || (j.live || {})[tabId]) return;
  if (await park(id, tabId)) fill(id);
}

// 맡은 토막을 못 들은 탭: 한 번은 새 탭으로 그 토막만 다시 (사이트가 동시 재생을 잠깐 막는 경우)
async function partFailed(id, tabId, msg) {
  if (await over(id)) return fail(id, null);    // 앱에서 취소했으면 다시 열지 않고 창을 닫는다
  if (!JOBS[id]) return;
  const j = JOBS[id];
  const part = j.tabs[tabId];
  j.retries = j.retries || {};
  if (part == null || part < 0 || !j.plan || (j.retries[part] || 0) >= RETRY) return fail(id, msg);
  j.retries[part] = (j.retries[part] || 0) + 1;
  call("POST", "/auto/note", { id, msg });
  delete j.tabs[tabId];
  await save();
  const only = !Object.keys(j.tabs).length;     // 하나 남은 탭을 닫으면 창까지 닫힘 → 새 탭을 연 뒤에 닫는다
  if (!only) chrome.tabs.remove(tabId).catch(() => {});
  await new Promise((r) => setTimeout(r, 5000));
  if (!JOBS[id]) return;
  // 최소화돼 있으면 새 탭 영상이 안 시작되니 잠깐 작게 되살림 (입력은 안 빼앗음)
  await chrome.windows.update(JOBS[id].windowId, { state: "normal", focused: !!JOBS[id].needFocus }).catch(() => {});
  await openPart(id, part);
  if (only) chrome.tabs.remove(tabId).catch(() => {});
  await hideSoon(id);
}

// ---------- 사이트가 동시에 주는 만큼만
// 크롬은 (HTTP/1.1) 사이트 한 곳에 연결을 6개까지만 열고, 사이트가 막기도 한다. 그러면 나머지 탭은 영상이 안 열린다 →
// 그때 듣고 있던 수를 한도로 삼고, 못 연 토막은 닫아 두었다가 자리가 날 때마다 연다.
const active = (j) => Object.values(j.tabs).filter((k) => k >= 0).length;

async function park(id, tabId) {
  const j = JOBS[id];
  const part = j.tabs[tabId];
  if (part == null || part < 0 || !j.plan) return false;
  const live = Object.entries(j.tabs).filter(([t, k]) => +t !== tabId && k >= 0 && (j.live || {})[t]).length;
  if (!live) return false;                      // 듣고 있는 다른 토막이 없으면 연결 수 문제가 아님 → 더 기다림
  j.parks = j.parks || {};
  if ((j.parks[part] || 0) >= PARKS) return false;
  j.parks[part] = (j.parks[part] || 0) + 1;
  j.cap = j.cap ? Math.max(live, j.cap - 1) : live;    // 한 번 안 열렸다고 한도를 확 낮추지 않게
  call("POST", "/auto/note", { id, msg: "동시에 " + live + "개까지만 열림" });
  (j.waiting = j.waiting || []).push(part);
  delete j.tabs[tabId];
  await save();
  chrome.tabs.remove(tabId).catch(() => {});
  return true;
}

const FILLING = new Set();
async function fill(id) {
  const room = () => {
    const j = JOBS[id];
    return !!(j && j.waiting && j.waiting.length && active(j) < Math.max(1, j.cap || 1));
  };
  if (FILLING.has(id) || !room()) return;
  FILLING.add(id);
  try {
    await new Promise((r) => setTimeout(r, 1000));      // 앞 탭이 연결을 놓을 틈
    // 최소화돼 있으면 새 탭 영상이 안 시작되니 잠깐 되살림 (입력은 안 빼앗음)
    if (JOBS[id]) await chrome.windows.update(JOBS[id].windowId, { state: "normal", focused: !!JOBS[id].needFocus }).catch(() => {});
    // 토막들은 비슷한 때 끝난다 → 여는 동안 자리가 더 나면 이어서 열고, 더 열 게 없을 때 창을 내린다
    do {
      while (room()) {
        await openPart(id, JOBS[id].waiting.shift());
        await new Promise((r) => setTimeout(r, 1000));
      }
      await new Promise((r) => setTimeout(r, 4000));
    } while (room());
  } finally {
    FILLING.delete(id);
  }
  if (JOBS[id]) { await save(); await hideSoon(id); }
}

async function fail(id, msg) {
  await load();
  const j = JOBS[id];
  if (!j) return;
  if (msg) await call("POST", "/auto/fail", { id, msg });
  delete JOBS[id];
  await save();
  chrome.windows.remove(j.windowId).catch(() => {});
}

async function role(tabId) {
  await load();
  const [id, j] = jobOfTab(tabId);
  if (!j) return null;
  const part = j.tabs[tabId];
  if (part < 0 || !j.plan) return { job: id, phase: "probe" };
  const p = j.plan;
  return { job: id, phase: "part", part, seg: p.segs[part], last: part === p.segs.length - 1,
    final: ((j.retries || {})[part] || 0) >= RETRY,        // 이미 새 탭으로 다시 해 본 토막 → 또 막히면 들은 데까지만
    duration: p.duration, key: p.key, title: p.title };
}

chrome.runtime.onMessage.addListener((m, sender, send) => {
  const tabId = sender.tab && sender.tab.id;
  // 미리 듣기 중엔 영상이 아니라 "탭" 소리를 끈다 (소리 꺼진 영상은 크롬이 뒤에서 멈추기도 함)
  if (m && m.type === "muteTab" && sender.tab) {
    chrome.tabs.get(tabId, (t) => {
      const was = !!(t && t.mutedInfo && t.mutedInfo.muted);
      const want = m.muted === "restore" ? !!m.was : !!m.muted;
      chrome.tabs.update(tabId, { muted: want }, () => send({ ok: !chrome.runtime.lastError, was }));
    });
    return true;
  }
  // 이 탭에서 꺼져 있으면 툴바 아이콘에 OFF 표시
  if (m && m.type === "offState" && tabId != null) {
    chrome.action.setBadgeBackgroundColor({ tabId, color: "#8a3b3b" }).catch(() => {});
    chrome.action.setBadgeText({ tabId, text: m.off ? "OFF" : "" }).catch(() => {});
    send({ ok: true });
    return;
  }
  if (m && m.type === "autoClaim" && tabId != null) {
    claim(m.id, tabId, m.screen).then(() => send({ ok: true }));
    return true;
  }
  if (m && m.type === "autoRole" && tabId != null) {
    role(tabId).then(send);
    return true;
  }
  if (m && m.type === "autoTitle" && tabId != null) {
    load().then(() => {
      const [, j] = jobOfTab(tabId);
      if (j && !j.title) { j.title = m.title; save(); }
      send({ ok: true });
    });
    return true;
  }
  if (m && m.type === "autoProbe" && tabId != null) {
    load().then(async () => {
      const [id, j] = jobOfTab(tabId);
      if (j && !j.planned) {
        j.probes.push({ tabId, duration: m.duration, key: m.key, title: m.title });
        await save();
        // 여러 영상(광고 등)이 잡힐 수 있어 잠깐 더 모았다가 가장 긴 것으로
        if (j.probes.length === 1) setTimeout(() => plan(id), 3000);
      }
      send({ ok: true });
    });
    return true;
  }
  if (m && m.type === "autoPartDone" && tabId != null) {
    load().then(async () => {
      const [id, j] = jobOfTab(tabId);
      if (j) {
        j.done.push(j.tabs[tabId]);
        const all = j.plan && j.done.length >= j.plan.segs.length;
        delete j.tabs[tabId];
        if (all) delete JOBS[id];
        await save();
        if (all) chrome.windows.remove(j.windowId).catch(() => {});
        else {
          if (!active(j) && j.waiting && j.waiting.length) {     // 마지막 탭을 닫으면 창까지 닫힘 → 먼저 하나 연다
            await chrome.windows.update(j.windowId, { state: "normal", focused: !!j.needFocus }).catch(() => {});
            await openPart(id, j.waiting.shift());
            hideSoon(id);
          }
          chrome.tabs.remove(tabId).catch(() => {});
          fill(id);                         // 자리가 났으니 기다리던 토막을 연다
        }
      }
      send({ ok: true });
    });
    return true;
  }
  if (m && m.type === "autoLive" && tabId != null) {        // 이 토막이 듣기 시작함
    load().then(async () => {
      const [, j] = jobOfTab(tabId);
      if (j) { (j.live = j.live || {})[tabId] = 1; await save(); }
      send({ ok: true });
    });
    return true;
  }
  if (m && m.type === "autoFail" && tabId != null) {
    load().then(async () => {
      const [id] = jobOfTab(tabId);
      if (id) await partFailed(id, tabId, m.msg);
      send({ ok: true });
    });
    return true;
  }
  if (!m || m.type !== "api") return;
  call(m.method || "GET", m.path, m.body).then(send);
  return true; // 비동기 응답
});

// 나눠 듣는 탭에서 사이트가 띄우는 팝업 광고 창·탭은 바로 닫는다
chrome.tabs.onCreated.addListener(async (t) => {
  if (t.openerTabId == null) return;
  await load();
  const [, j] = jobOfTab(t.openerTabId);
  if (j) chrome.tabs.remove(t.id).catch(() => {});
});

// 사용자가 듣는 창을 직접 닫으면 작업도 멈춤
chrome.windows.onRemoved.addListener(async (wid) => {
  await load();
  for (const [id, j] of Object.entries(JOBS)) {
    if (j.windowId === wid) {
      await call("POST", "/auto/fail", { id, msg: "듣던 크롬 창이 닫혔어요." });
      delete JOBS[id];
      await save();
    }
  }
});

// ---------- 자동 새로 고침: 자막 메이커 폴더의 확장 프로그램 파일이 바뀌면 (새 버전으로 덮어쓰면)
// chrome://extensions 에서 ↻ 를 누르지 않아도 스스로 다시 불러온다.
// 불러온 순간의 파일 지문을 저장해 두고, 앱이 알려 주는 지금 파일 지문과 1분마다 비교.
const EXT_FILES = ["manifest.json", "bg.js", "content.js", "content.css", "page.js", "popup.html", "popup.js"];

async function filesHash() {
  const enc = new TextEncoder();
  const parts = [];
  for (const f of EXT_FILES) {
    parts.push(enc.encode(f + "\n"));
    parts.push(new Uint8Array(await (await fetch(chrome.runtime.getURL(f))).arrayBuffer()));
  }
  const all = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let o = 0;
  for (const p of parts) { all.set(p, o); o += p.length; }
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", all));
  return Array.from(h, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function remember() {
  await chrome.storage.local.set({ loadedHash: await filesHash() });
  chrome.alarms.create("update", { periodInMinutes: 1 });
  // 새로 고침하는 사이 앱이 열어 둔 넘겨받기 탭이 있으면 이어서 맡는다
  const tabs = await chrome.tabs.query({ url: BASE + "/auto/*" }).catch(() => []);
  for (const t of tabs) {
    const id = new URL(t.url).pathname.split("/")[2];
    if (id) claim(id, t.id);
  }
}
chrome.runtime.onInstalled.addListener(remember);    // 처음 설치 · 새로 고침 · 업데이트
chrome.runtime.onStartup.addListener(remember);      // 크롬을 켰을 때 (그때 디스크에서 새로 불러옴)

// 앱에서 이미 끝난 작업(취소·실패·앱을 껐다 켬)인데 남아 있는 듣는 창을 닫는다.
// (예전엔 창이 남고, 그 작업이 '듣는 중'으로 보여 자동 새로 고침도 영영 미뤄졌다)
async function over(id) {
  const r = await call("GET", "/auto/status?id=" + id);
  return !!r && (r.error === "no job" || ["ready", "error", "cancelled"].includes(r.status));
}
async function sweep() {
  await load();
  for (const id of Object.keys(JOBS)) if (await over(id)) await fail(id, null);
}

async function checkUpdate() {
  await sweep();
  const { loadedHash } = await chrome.storage.local.get("loadedHash");
  const r = await call("GET", "/ping?loaded=" + (loadedHash || ""));
  if (!r || !r.ext) return;
  if (!loadedHash || r.ext === loadedHash) return;
  if (r.busy) return;                                 // 크롬에서 듣거나 받아쓰는 중이면 끝난 뒤에
  await load();
  if (Object.keys(JOBS).length) return;               // 나눠 듣는 중이면 끝난 뒤에
  chrome.runtime.reload();
}
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "update") checkUpdate(); });
chrome.alarms.get("update", (a) => { if (!a) chrome.alarms.create("update", { periodInMinutes: 1 }); });
