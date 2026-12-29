// Platform Manager bridge: polls Platform Manager on this PC for Triage questions, investigates each with VS Code's Copilot model,
// and posts the answer back. The model's only tool is one read-only GET that Platform Manager itself performs (it holds the Microsoft token, this extension never sees it).
const vscode = require("vscode");
const fs = require("fs");
const path = require("path");
const http = require("http");

const LOCAL = new Set(["127.0.0.1", "localhost", "[::1]"]);
let timer = null, busy = false, enabled = true, bar = null, lastProblem = "", allowed = false, nextAllowCheck = 0;

const cfg = () => vscode.workspace.getConfiguration("ppmBridge");

function tokenFile() {
  const set = cfg().get("tokenFile");
  if (set) return set;
  const folder = (vscode.workspace.workspaceFolders || [])[0];
  return folder ? path.join(folder.uri.fsPath, "data", "vscode-bridge-token.txt") : "";
}

function token() {
  try { return fs.readFileSync(tokenFile(), "utf8").trim(); } catch { return ""; }
}

function call(method, route, body) {
  return new Promise((resolve, reject) => {
    let u;
    try { u = new URL(cfg().get("url") + route); } catch (e) { return reject(e); }
    if (!LOCAL.has(u.hostname)) return reject(new Error("The bridge only talks to this PC."));
    const data = body === undefined ? null : JSON.stringify(body);
    const headers = { Authorization: "Bearer " + token(), "Content-Type": "application/json" };
    if (data) headers["Content-Length"] = Buffer.byteLength(data);
    const req = http.request(u, { method, headers, timeout: 180000 }, (res) => {
      let buf = "";
      res.on("data", (c) => { buf += c; });
      res.on("end", () => {
        let j = {};
        try { j = JSON.parse(buf || "{}"); } catch { /* not JSON */ }
        if (res.statusCode >= 300) return reject(new Error(j.error || "HTTP " + res.statusCode));
        resolve(j);
      });
    });
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("The request timed out.")));
    if (data) req.write(data);
    req.end();
  });
}

function show(text, tip) {
  bar.text = "$(plug) PPM bridge: " + text;
  bar.tooltip = tip || "Platform Manager bridge";
}

// One question: the model reads through the single tool until it answers in JSON.
async function investigate(job) {
  const family = cfg().get("modelFamily");
  const models = await vscode.lm.selectChatModels(family ? { vendor: "copilot", family } : { vendor: "copilot" });
  if (!models.length) throw new Error("No Copilot chat model is available in VS Code. Sign in to GitHub Copilot.");
  const model = models[0];
  const tools = [{
    name: "read", description: job.toolDescription,
    inputSchema: { type: "object", properties: { url: { type: "string" }, pages: { type: "number" }, text: { type: "boolean" }, why: { type: "string" } }, required: ["url"] },
  }];
  const max = Math.max(1, Math.min(Number(job.maxSteps) || 10, Number(cfg().get("maxSteps")) || 10));
  const messages = [vscode.LanguageModelChatMessage.User(job.system + "\n\n" + job.request)];
  const cancel = new vscode.CancellationTokenSource();
  let reads = 0;
  for (let turn = 0; turn < max + 1; turn++) {
    const last = reads >= max;
    const resp = await model.sendRequest(messages, last ? {} : { tools }, cancel.token);
    let text = "";
    const calls = [];
    for await (const part of resp.stream) {
      if (part instanceof vscode.LanguageModelTextPart) text += part.value;
      else if (part instanceof vscode.LanguageModelToolCallPart) calls.push(part);
    }
    if (!calls.length || last) return text;
    messages.push(vscode.LanguageModelChatMessage.Assistant([...(text ? [new vscode.LanguageModelTextPart(text)] : []), ...calls]));
    const results = [];
    for (const c of calls) {
      reads++;
      const a = c.input || {};
      const out = await call("POST", `/bridge/${job.id}/read`, { url: a.url, pages: a.pages, text: a.text, say: a.why || text.slice(0, 200) });
      results.push(new vscode.LanguageModelToolResultPart(c.callId, [new vscode.LanguageModelTextPart(out.text)]));
    }
    messages.push(vscode.LanguageModelChatMessage.User(results));
    if (reads >= max) messages.push(vscode.LanguageModelChatMessage.User("No more reads are allowed. Give the final JSON answer now."));
  }
  return "";
}

function parseAnswer(text) {
  const a = text.indexOf("{"), b = text.lastIndexOf("}");
  if (a >= 0 && b > a) { try { return JSON.parse(text.slice(a, b + 1)); } catch { /* fall through */ } }
  return { summary: text.slice(0, 1200), areas: [], confidence: "low" };
}

// VS Code asks once, the first time an extension uses Copilot, and remembers the answer. Asking at start-up, not at the first question, means nobody has to be there for a question.
async function ensureAllowed() {
  if (allowed) return true;
  if (Date.now() < nextAllowCheck) return false;
  nextAllowCheck = Date.now() + 60000;
  try {
    const [model] = await vscode.lm.selectChatModels({ vendor: "copilot" });
    if (!model) { show("no Copilot", "No Copilot chat model is available. Sign in to GitHub Copilot in VS Code."); return false; }
    const resp = await model.sendRequest([vscode.LanguageModelChatMessage.User("Reply with the single word OK.")], {}, new vscode.CancellationTokenSource().token);
    for await (const part of resp.stream) { void part; }
    allowed = true;
    return true;
  } catch (e) {
    const needs = e instanceof vscode.LanguageModelError && e.code === "NoPermissions";
    show(needs ? "needs Allow" : "no Copilot", needs ? "Click Allow when VS Code asks whether the Platform Manager bridge may use Copilot. It is asked once." : String(e.message || e));
    return false;
  }
}

async function tick() {
  if (busy || !enabled) return;
  if (!token()) { show("no token", "Open the Platform Manager folder in VS Code, or set ppmBridge.tokenFile. Platform Manager creates data/vscode-bridge-token.txt when triage.vscode.enabled is true."); return; }
  if (!(await ensureAllowed())) return;
  let job;
  try {
    job = (await call("GET", "/bridge/next")).job;
    lastProblem = "";
    show(job ? "working" : "ready");
  } catch (e) {
    if (e.message !== lastProblem) { lastProblem = e.message; show("not connected", e.message); }
    return;
  }
  if (!job) return;
  busy = true;
  try {
    const answer = parseAnswer(await investigate(job));
    await call("POST", `/bridge/${job.id}/result`, answer);
  } catch (e) {
    if (e instanceof vscode.LanguageModelError && e.code === "NoPermissions") allowed = false;
    try { await call("POST", `/bridge/${job.id}/fail`, { error: String(e.message || e).slice(0, 300) }); } catch { /* the server will time the question out */ }
  } finally {
    busy = false;
    show("ready");
  }
}

function activate(context) {
  bar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 10);
  bar.command = "ppmBridge.toggle";
  bar.show();
  show("starting");
  context.subscriptions.push(bar, vscode.commands.registerCommand("ppmBridge.toggle", () => {
    enabled = !enabled;
    show(enabled ? "ready" : "off");
  }));
  timer = setInterval(() => { tick().catch(() => { busy = false; }); }, 3000);
  context.subscriptions.push({ dispose: () => clearInterval(timer) });
}

function deactivate() { if (timer) clearInterval(timer); }

module.exports = { activate, deactivate };
