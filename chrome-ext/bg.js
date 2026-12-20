// 페이지(content.js)는 사이트 주소로 요청하게 돼서 내 컴퓨터(127.0.0.1)로 바로 못 보낸다 →
// 확장 프로그램 쪽에서 대신 보내 준다.
// + 나눠 듣기: 앱이 주소만 주면 최소화된 창을 열어 영상을 여러 구간으로 나눠 동시에 듣게 한다.
const BASE = "http://127.0.0.1:47321";
const MAX_PARTS = 4;
const PART_MIN = 300;       // 구간 하나가 이보다 짧아지게는 안 나눔 (초)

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

async function claim(id, claimTabId) {
  await load();
  if (JOBS[id]) return;
  const info = await call("GET", "/auto/info?id=" + id);
  if (!info || !info.ok) return;
  const win = await chrome.windows.create({ url: info.url, state: "minimized", focused: false });
  const tabId = win.tabs[0].id;
  await chrome.tabs.update(tabId, { muted: true }).catch(() => {});
  JOBS[id] = { url: info.url, windowId: win.id, tabs: { [tabId]: -1 }, probes: [], planned: false,
    force: info.parts || 0, plan: null, done: [], title: "" };
  await save();
  setTimeout(() => chrome.tabs.remove(claimTabId).catch(() => {}), 300);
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
  const n = j.force || Math.max(1, Math.min(MAX_PARTS, Math.round(d / PART_MIN)));
  const segs = [];
  for (let k = 0; k < n; k++) segs.push([(d * k) / n, (d * (k + 1)) / n]);
  j.plan = { key: best.key, duration: d, title: j.title || best.title, segs };
  const r = await call("POST", "/auto/plan", { id, key: best.key, duration: d, title: j.plan.title, segs });
  if (!r || !r.ok) return fail(id, null);
  j.tabs[best.tabId] = 0;                       // 처음 연 탭이 첫 구간
  for (let k = 1; k < n; k++) {
    const t = await chrome.tabs.create({ windowId: j.windowId, url: j.url, active: false });
    await chrome.tabs.update(t.id, { muted: true }).catch(() => {});
    j.tabs[t.id] = k;
  }
  await save();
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
  if (m && m.type === "autoClaim" && tabId != null) {
    claim(m.id, tabId).then(() => send({ ok: true }));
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
        else chrome.tabs.remove(tabId).catch(() => {});
      }
      send({ ok: true });
    });
    return true;
  }
  if (m && m.type === "autoFail" && tabId != null) {
    load().then(async () => {
      const [id] = jobOfTab(tabId);
      if (id) await fail(id, m.msg);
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
