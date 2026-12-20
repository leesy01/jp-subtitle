// 페이지(content.js)는 사이트 주소로 요청하게 돼서 내 컴퓨터(127.0.0.1)로 바로 못 보낸다 →
// 확장 프로그램 쪽에서 대신 보내 준다.
const BASE = "http://127.0.0.1:47321";

chrome.runtime.onMessage.addListener((m, sender, send) => {
  // 미리 듣기 중엔 영상이 아니라 "탭" 소리를 끈다 (소리 꺼진 영상은 크롬이 뒤에서 멈추기도 함)
  if (m && m.type === "muteTab" && sender.tab) {
    const id = sender.tab.id;
    chrome.tabs.get(id, (t) => {
      const was = !!(t && t.mutedInfo && t.mutedInfo.muted);
      const want = m.muted === "restore" ? !!m.was : !!m.muted;
      chrome.tabs.update(id, { muted: want }, () => send({ ok: !chrome.runtime.lastError, was }));
    });
    return true;
  }
  if (!m || m.type !== "api") return;
  const opt = { method: m.method || "GET" };
  if (opt.method === "POST") {
    opt.headers = { "Content-Type": "application/json" };
    opt.body = JSON.stringify(m.body || {});
  }
  fetch(BASE + m.path, opt)
    .then((r) => r.json())
    .then(send)
    .catch(() => send({ error: "noapp" }));
  return true; // 비동기 응답
});
