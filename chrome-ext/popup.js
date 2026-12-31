// 툴바 아이콘 → 켜기·끄기. 끄면 영상 위 막대와 자막이 안 보임 (앱의 "주소만 넣기"는 그대로 됨)
(async () => {
  const $ = (id) => document.getElementById(id);
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  let host = "";
  try { const u = new URL(tab && tab.url || ""); if (/^https?:$/.test(u.protocol)) host = u.host; } catch (e) {}

  async function show() {
    const { off = false, offSites = [] } = await chrome.storage.local.get(["off", "offSites"]);
    const siteOff = !!host && offSites.includes(host);
    $("all").checked = !off;
    $("site").checked = !siteOff;
    $("host").textContent = host || "이 페이지는 해당 없음";
    $("site").disabled = !host || off;
    $("siteRow").className = !host || off ? "dis" : "";
    const st = $("st");
    if (off) { st.textContent = "꺼져 있어요 (모든 사이트)"; st.className = "st off"; }
    else if (siteOff) { st.textContent = "이 사이트에서는 꺼져 있어요"; st.className = "st off"; }
    else { st.textContent = "켜져 있어요"; st.className = "st"; }
  }

  $("all").addEventListener("change", async () => {
    await chrome.storage.local.set({ off: !$("all").checked });
    show();
  });
  $("site").addEventListener("change", async () => {
    if (!host) return;
    const { offSites = [] } = await chrome.storage.local.get("offSites");
    const next = offSites.filter((h) => h !== host);
    if (!$("site").checked) next.push(host);
    await chrome.storage.local.set({ offSites: next });
    show();
  });
  // 자막 크기·위치: 누르면 보고 있는 영상의 자막이 바로 바뀐다
  async function choices(id, key, first, options) {
    const saved = (await chrome.storage.local.get(key))[key];
    let now = options.some(([, v]) => v === saved) ? saved : first;
    const draw = () => { for (const b of $(id).children) {
      b.className = b.value === String(now) ? "on" : "";
      b.setAttribute("aria-pressed", b.value === String(now));
    } };
    for (const [name, v] of options) {
      const b = document.createElement("button");
      b.textContent = name;
      b.value = String(v);
      b.addEventListener("click", async () => { now = v; draw(); await chrome.storage.local.set({ [key]: v }); });
      $(id).appendChild(b);
    }
    draw();
  }
  choices("size", "capSize", 1, [["작게", 0.8], ["보통", 1], ["크게", 1.3], ["아주 크게", 1.6]]);
  choices("pos", "capPos", "low", [["아래", "low"], ["조금 위", "mid"], ["맨 위", "top"]]);
  show();
})();
