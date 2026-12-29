// Platform Manager Browser Agent. Carries out commands from Platform Manager in a tab this extension opened itself.
// It never runs code the server sends: the commands are the fixed set below, and it only reads or drives pages on the Microsoft hosts in its manifest.
const CFG = /*CONFIG*/ null;
const SNAPSHOT = /*SNAPSHOT*/ null; // reads the page's visible controls and numbers them; the password values are never read
const MARK = /*MARK*/ null; // draws the numbered boxes for a picture

const S = chrome.storage.session;
const sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));
const hostOk = (u) => { try { const x = new URL(u); return x.protocol === "https:" && CFG.hosts.some((h) => x.hostname === h || x.hostname.endsWith("." + h)); } catch { return false; } };
const getTok = async () => (await S.get("tok")).tok || "";
const tabsMap = async () => (await S.get("tabs")).tabs || {};
async function setTab(sid, id) { const m = await tabsMap(); if (id == null) delete m[sid]; else m[sid] = id; await S.set({ tabs: m }); }

async function api(path, body, token) {
  const tok = token === undefined ? await getTok() : token;
  return fetch(CFG.server + path, { method: body === undefined ? "GET" : "POST", headers: { "X-PPM": "1", "Content-Type": "application/json", ...(tok ? { Authorization: "Bearer " + tok } : {}) }, body: body === undefined ? undefined : JSON.stringify(body) });
}

async function pair(code) {
  const r = await api("/edge/pair", { code }, "");
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "Pairing failed.");
  await S.set({ tok: j.token, upn: j.upn });
  loop();
  return j.upn;
}

// -- the command loop: ask the server for work (it answers at once when there is some), do it, report back
let running = false;
async function loop() {
  if (running) return;
  running = true;
  try {
    await api("/edge/hello", { version: CFG.version }).catch(() => null);
    for (;;) {
      if (!(await getTok())) return;
      let r;
      try { r = await api("/edge/poll"); } catch { await sleep(3000); continue; }
      if (r.status === 401) { await S.remove(["tok", "upn"]); return; }
      if (!r.ok) { await sleep(3000); continue; }
      const { cmd } = await r.json().catch(() => ({}));
      if (cmd) await handle(cmd);
    }
  } finally { running = false; }
}

async function handle(cmd) {
  let body;
  try { body = { id: cmd.id, ok: true, data: await run(String(cmd.op), cmd.args || {}) }; } catch (e) { body = { id: cmd.id, ok: false, error: String((e && e.message) || e).slice(0, 280) }; }
  await api("/edge/result", body).catch(() => null);
}

async function run(op, a) {
  const sid = String(a.sid || "");
  if (!/^[0-9a-f]{32}$/.test(sid)) throw new Error("That window id is not valid.");
  if (op === "open") return open(sid, String(a.url || ""));
  const tab = await tabOf(sid);
  if (op === "close") return close(sid, tab);
  if (op === "info") return { url: tab.url || "", title: tab.title || "" };
  if (op === "snapshot") return snapshot(tab);
  if (op === "mark") return mark(tab);
  if (op === "act") return act(tab, a.step || {});
  throw new Error("That command is not known.");
}

async function tabOf(sid) {
  const id = (await tabsMap())[sid];
  if (id == null) throw new Error("closed: That window is not open.");
  try { return await chrome.tabs.get(id); } catch { await setTab(sid, null); throw new Error("closed: You closed the tab in Edge."); }
}

const guard = (tab) => { if (!hostOk(tab.url || "")) throw new Error("The tab is not on a Microsoft page, so Platform Manager will not act on it."); };

async function open(sid, url) {
  if (!hostOk(url)) throw new Error("That address is not a Microsoft page this extension may open.");
  const t = await chrome.tabs.create({ url, active: true });
  await setTab(sid, t.id);
  try { await chrome.windows.update(t.windowId, { focused: true }); } catch { /* the tab is open either way */ }
  return {};
}

async function snapshot(tab) {
  const empty = { url: tab.url || "", title: tab.title || "", text: "", elements: [] };
  if (!hostOk(tab.url || "")) return empty;
  try { const [r] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: SNAPSHOT }); return r.result || empty; } catch { return empty; } // a page that is still loading has nothing to read yet
}

// -- trusted input and pictures go through Edge's debugger interface: Edge shows its "being debugged" bar for as long as the window is open
const attached = new Set();
chrome.debugger.onDetach.addListener((src) => attached.delete(src.tabId));
async function dbg(tabId) {
  if (attached.has(tabId)) return;
  try { await chrome.debugger.attach({ tabId }, "1.3"); } catch (e) { if (!/already attached/i.test(String((e && e.message) || e))) throw new Error("Edge would not let Platform Manager control this tab: " + e.message); }
  attached.add(tabId);
}
const send = (tabId, method, params) => chrome.debugger.sendCommand({ tabId }, method, params || {});

async function mark(tab) {
  guard(tab);
  await dbg(tab.id);
  await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: MARK });
  try { return { jpeg: (await send(tab.id, "Page.captureScreenshot", { format: "jpeg", quality: 65 })).data }; } finally {
    try { await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: () => document.querySelectorAll("[data-ppm-mark]").forEach((e) => e.remove()) }); } catch { /* the page moved on; the layer went with it */ }
  }
}

async function locate(tabId, i) {
  const [r] = await chrome.scripting.executeScript({ target: { tabId }, args: [Number(i)], func: (n) => {
    const e = document.querySelector('[data-ppm-i="' + n + '"]');
    if (!e) return null;
    e.scrollIntoView({ block: "center", inline: "center" });
    const b = e.getBoundingClientRect();
    return { x: Math.round(b.left + b.width / 2), y: Math.round(b.top + b.height / 2), type: (e.getAttribute("type") || "").toLowerCase() };
  } });
  if (!r.result) throw new Error("The control is no longer on the page.");
  return r.result;
}

async function click(tabId, x, y) {
  await send(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
  await send(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
  await send(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
}

const KEYS = { Enter: [13, "\r"], Tab: [9], Escape: [27], Backspace: [8], ArrowDown: [40], ArrowUp: [38], ArrowLeft: [37], ArrowRight: [39] };

async function act(tab, step) {
  guard(tab);
  const a = String(step.action || "");
  if (a === "wait") { await sleep(1500); return {}; }
  await dbg(tab.id);
  if (a === "click" || a === "type") {
    const p = await locate(tab.id, step.element);
    if (a === "click") await click(tab.id, p.x, p.y);
    else {
      if (p.type === "password") throw new Error("Typing into a password field is never allowed.");
      const text = String(step.typed || "").slice(0, 500);
      if (!text) throw new Error("There was nothing to type.");
      await click(tab.id, p.x, p.y);
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, args: [Number(step.element)], func: (n) => {
        const e = document.querySelector('[data-ppm-i="' + n + '"]');
        if (!e) return;
        e.focus();
        if (typeof e.select === "function") e.select();
        else if (e.isContentEditable) { const r = document.createRange(); r.selectNodeContents(e); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }
      } });
      await send(tab.id, "Input.insertText", { text });
    }
  } else if (a === "press") {
    const name = String(step.key || ""), k = KEYS[name];
    if (!k) throw new Error("That key is not allowed.");
    const base = { key: name, code: name, windowsVirtualKeyCode: k[0], nativeVirtualKeyCode: k[0] };
    await send(tab.id, "Input.dispatchKeyEvent", { type: k[1] ? "keyDown" : "rawKeyDown", ...base, ...(k[1] ? { text: k[1] } : {}) });
    await send(tab.id, "Input.dispatchKeyEvent", { type: "keyUp", ...base });
  } else if (a === "scroll") {
    const [r] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: () => [innerWidth, innerHeight] });
    await send(tab.id, "Input.dispatchMouseEvent", { type: "mouseWheel", x: Math.round(r.result[0] / 2), y: Math.round(r.result[1] / 2), deltaX: 0, deltaY: step.direction === "up" ? -600 : 600 });
  } else throw new Error("That action is not known.");
  await sleep(700);
  return {};
}

async function close(sid, tab) {
  try { await chrome.debugger.detach({ tabId: tab.id }); } catch { /* not attached */ }
  attached.delete(tab.id);
  try { await chrome.tabs.remove(tab.id); } catch { /* already closed */ }
  await setTab(sid, null);
  return {};
}

// -- messages from the page's content script (pairing) and from the popup
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m || sender.id !== chrome.runtime.id) return;
  const fromServerPage = typeof sender.url === "string" && sender.url.startsWith(CFG.server + "/");
  const fromPopup = typeof sender.url === "string" && sender.url.startsWith("chrome-extension://") || typeof sender.url === "string" && sender.url.startsWith("extension://");
  if (m.type === "pair" && typeof m.code === "string" && (fromServerPage || fromPopup)) {
    pair(m.code).then((upn) => reply({ ok: true, upn }), (e) => reply({ ok: false, error: String((e && e.message) || e) }));
    return true;
  }
  if (m.type === "status" && fromPopup) { S.get(["tok", "upn"]).then((v) => reply({ paired: !!v.tok, upn: v.upn || "", server: CFG.server, version: CFG.version })); return true; }
  if (m.type === "disconnect" && fromPopup) { api("/edge/disconnect", {}).catch(() => null).then(() => S.remove(["tok", "upn"])).then(() => reply({ ok: true })); return true; }
});

chrome.alarms.create("ppm-loop", { periodInMinutes: 0.5 }); // wakes the loop if Edge stopped this worker
chrome.alarms.onAlarm.addListener(() => loop());
chrome.runtime.onStartup.addListener(() => loop());
chrome.runtime.onInstalled.addListener(() => loop());
loop();
