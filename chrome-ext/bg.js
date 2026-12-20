// 페이지(content.js)는 사이트 주소로 요청하게 돼서 내 컴퓨터(127.0.0.1)로 바로 못 보낸다 →
// 확장 프로그램 쪽에서 대신 보내 준다.
const BASE = "http://127.0.0.1:47321";

chrome.runtime.onMessage.addListener((m, _sender, send) => {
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
