// 사이트 자체 코드와 같은 곳(MAIN world)에서 돈다.
// "미리 듣기" 중이거나(<html data-jpsub-listening="1">) 자막을 띄운 동안(data-jpsub-keep="1") 사이트가 "창을 벗어남 / 탭이 가려짐"을
// 알아채 영상을 멈추지 못하게 한다. 미리 듣기가 끝나면 원래대로.
(() => {
  if (window.__jpsubPage) return;
  window.__jpsubPage = true;
  const on = () => {
    const d = document.documentElement && document.documentElement.dataset;
    // 미리 듣기 중이거나, 자막 메이커 자막을 띄운 영상이 있을 때 (사이트별로 확장을 꺼 두면 안 함)
    return !!d && (d.jpsubListening === "1" || (d.jpsubKeep === "1" && d.jpsubOff === undefined));
  };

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
