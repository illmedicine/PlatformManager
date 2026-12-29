// Runs only on the Platform Manager address. It hands the pairing code the page asks for to the extension; nothing else crosses.
const CFG = /*CONFIG*/ null;
const say = (m) => window.postMessage({ source: "ppm-ext", ...m }, location.origin);
window.addEventListener("message", (ev) => {
  if (ev.source !== window || ev.origin !== location.origin) return;
  const d = ev.data;
  if (!d || d.source !== "ppm-page") return;
  if (d.type === "hello") say({ type: "present", version: CFG.version });
  if (d.type === "pair" && typeof d.code === "string" && d.code.length <= 16) {
    chrome.runtime.sendMessage({ type: "pair", code: d.code }, (r) => say({ type: "paired", ok: !!(r && r.ok), error: (r && r.error) || (chrome.runtime.lastError && chrome.runtime.lastError.message) || "" }));
  }
});
say({ type: "present", version: CFG.version });
