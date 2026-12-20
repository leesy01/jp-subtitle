// 사이트 자체 코드와 같은 곳(MAIN world)에서 돈다.
// "미리 듣기" 중에만(<html data-jpsub-listening="1">) 사이트가 "창을 벗어남 / 탭이 가려짐"을
// 알아채 영상을 멈추지 못하게 한다. 미리 듣기가 끝나면 원래대로.
(() => {
  if (window.__jpsubPage) return;
  window.__jpsubPage = true;
  const on = () => document.documentElement && document.documentElement.dataset.jpsubListening === "1";

  const desc = (o, k) => Object.getOwnPropertyDescriptor(o, k);
  const hidden = desc(Document.prototype, "hidden");
  const vis = desc(Document.prototype, "visibilityState");
  const hasFocus = Document.prototype.hasFocus;
  try {
    Object.defineProperty(Document.prototype, "hidden", {
      configurable: true, enumerable: true,
      get() { return on() ? false : hidden.get.call(this); },
    });
    Object.defineProperty(Document.prototype, "visibilityState", {
      configurable: true, enumerable: true,
      get() { return on() ? "visible" : vis.get.call(this); },
    });
    Document.prototype.hasFocus = function () { return on() ? true : hasFocus.call(this); };
  } catch (e) { /* 못 바꾸는 페이지면 자동 다시 재생에 맡김 */ }

  // document_start 에 먼저 걸어 두므로 사이트의 리스너보다 먼저 받아서 막을 수 있다
  const block = (e) => {
    if (!on()) return;
    if (e.type === "blur" && e.target !== window && e.target !== document) return; // 입력칸 등은 그대로
    e.stopImmediatePropagation();
  };
  for (const t of ["visibilitychange", "webkitvisibilitychange", "blur", "pagehide", "freeze"])
    window.addEventListener(t, block, true);
})();
