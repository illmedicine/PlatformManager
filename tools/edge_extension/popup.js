const CFG = /*CONFIG*/ null;
const $ = (id) => document.getElementById(id);
async function refresh() {
  const r = await chrome.runtime.sendMessage({ type: "status" });
  $("state").textContent = r && r.paired ? `Connected to ${CFG.server} as ${r.upn}.` : `Not connected to ${CFG.server}.`;
}
$("pair").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "pair", code: $("code").value });
  $("msg").textContent = r && r.ok ? "Connected." : (r && r.error) || "Could not connect.";
  refresh();
});
$("off").addEventListener("click", async () => { await chrome.runtime.sendMessage({ type: "disconnect" }); refresh(); });
refresh();
