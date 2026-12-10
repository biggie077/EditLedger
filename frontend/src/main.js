import { createApi } from "./api.js";
import { HttpTransport, PyodideTransport } from "./transport.js";
import { checkpointView, diffView, esc, filesView, heroSummary, ledgerList, reportView, tryForm } from "./views.js";

// The static live demo injects window.EDITLEDGER_PY_SOURCES (the Python package);
// when served by FastAPI we talk to the HTTP API instead.
const $ = (id) => document.getElementById(id);
const setProgress = (msg) => {
  const el = $("progress");
  if (el) el.textContent = msg;
};
const pySources = window.EDITLEDGER_PY_SOURCES;
const transport = pySources ? new PyodideTransport(pySources, setProgress) : new HttpTransport();
const api = createApi(transport);

const state = {
  ws: null,
  token: null,
  transactions: [],
  checkpoints: [],
  metrics: null,
  selected: null,
  tab: "details",
  files: { seq: null, path: null },
  form: null,
  busy: false,
};

const PRESETS = {
  reindent: {
    message: "Trim titles on create",
    search: "todos.append(todo)\nreturn todo",
    replace: "todo.title = todo.title.strip()\ntodos.append(todo)\nreturn todo",
    path: "backend/server.py",
  },
  typo: {
    message: "Rename list handler",
    search: "def list_todoz():",
    replace: "def get_all_todos():",
    path: "backend/server.py",
  },
  ambiguous: {
    message: "Iterate over a copy",
    search: "for todo in todos:",
    replace: "for todo in list(todos):",
    path: "backend/server.py",
  },
  syntax: {
    message: "Refactor create handler",
    search: "def create_todo(todo: Todo):",
    replace: "def create_todo(todo: Todo)",
    path: "backend/server.py",
  },
  stale: {
    message: "Reset dependencies",
    op: "write",
    base: 1,
    path: "backend/requirements.txt",
    content: "fastapi==0.115.0\nuvicorn==0.30.6\n",
  },
};

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (el.hidden = true), 5000);
}

function remember() {
  try {
    if (!pySources && state.ws) localStorage.setItem("editledger:last", JSON.stringify({ id: state.ws.id, token: state.token }));
  } catch {
    /* storage unavailable: fine, nothing to restore later */
  }
}

// ------------------------------------------------------------------ loading data

async function loadWorkspace(id) {
  const [ws, transactions, checkpoints, metrics] = await Promise.all([
    api.workspace(id),
    api.transactions(id),
    api.checkpoints(id),
    api.metrics(id),
  ]);
  Object.assign(state, { ws, transactions, checkpoints, metrics });
  if (!state.selected || !entries().some((e) => e.key === state.selected)) state.selected = entries()[0]?.key ?? null;
  if (state.files.seq == null || state.files.seq > ws.head_seq) state.files.seq = ws.head_seq;
  render();
}

function entries() {
  const list = [
    ...state.transactions.map((tx) => ({ key: `tx:${tx.transaction_id}`, kind: "tx", at: tx.created_at, tx })),
    ...state.checkpoints.filter((c) => c.kind !== "edit").map((cp) => ({ key: `cp:${cp.seq}`, kind: "cp", at: cp.created_at, cp })),
  ];
  return list.sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
}

async function runDemo() {
  const btn = $("run-demo") || $("rerun-demo");
  if (btn) btn.disabled = true;
  try {
    setProgress("Replaying two agents against the engine…");
    const { workspace, token } = await api.runDemo();
    state.token = token;
    state.selected = null;
    state.files = { seq: null, path: null };
    state.form = null;
    remember();
    await loadWorkspace(workspace.id);
    setProgress("");
  } catch (err) {
    toast(`Demo failed: ${err.message}`);
    if (btn) btn.disabled = false;
  }
}

async function restore(seq) {
  if (state.busy) return;
  state.busy = true;
  try {
    const cp = await api.rollback(state.ws.id, state.token, seq);
    toast(`Workspace restored to #${seq} as new checkpoint #${cp.seq}.`);
    state.selected = `cp:${cp.seq}`;
    await loadWorkspace(state.ws.id);
  } catch (err) {
    toast(err.message);
  } finally {
    state.busy = false;
  }
}

// ------------------------------------------------------------------ rendering

function render() {
  if (!state.ws) return;
  $("hero-inner").innerHTML = heroSummary(state.ws, state.metrics);
  $("hero-inner").classList.add("is-loaded");
  $("rerun-demo").addEventListener("click", runDemo);
  $("workspace").hidden = false;
  $("ws-name").textContent = `head #${state.ws.head_seq}`;
  $("ledger").innerHTML = ledgerList(entries(), state.selected);
  for (const b of document.querySelectorAll(".tabs button")) b.setAttribute("aria-selected", String(b.dataset.tab === state.tab));
  renderPanel();
}

async function renderPanel() {
  const panel = $("panel");
  const token = (renderPanel.token = Symbol());
  const stillCurrent = () => renderPanel.token === token;
  try {
    if (state.tab === "details") {
      const html = await detailsHtml();
      if (stillCurrent()) panel.innerHTML = html;
    } else if (state.tab === "files") {
      const html = await filesHtml();
      if (stillCurrent()) panel.innerHTML = html;
    } else {
      panel.innerHTML = tryHtml();
    }
  } catch (err) {
    if (stillCurrent()) panel.innerHTML = `<div class="empty">Could not load this view: ${esc(err.message)}</div>`;
  }
}

async function detailsHtml() {
  const entry = entries().find((e) => e.key === state.selected);
  if (!entry) return `<div class="empty">Select an entry in the ledger.</div>`;
  const head = state.ws.head_seq;
  if (entry.kind === "tx") {
    const tx = entry.tx;
    let diff = "";
    if (tx.checkpoint_seq != null) diff = diffView(await api.diff(state.ws.id, tx.checkpoint_seq - 1, tx.checkpoint_seq));
    return reportView(tx, { headSeq: head }) + diff + rawJson(tx);
  }
  const cp = entry.cp;
  if (cp.kind === "init") return checkpointView(cp, head, cp.files_changed);
  return checkpointView(cp, head) + diffView(await api.diff(state.ws.id, cp.parent_seq, cp.seq));
}

async function filesHtml() {
  const seq = state.files.seq;
  const { files } = await api.files(state.ws.id, seq);
  if (state.files.path && !files.some((f) => f.path === state.files.path)) state.files.path = null;
  const content = state.files.path ? (await api.file(state.ws.id, state.files.path, seq)).content : null;
  const seqs = state.checkpoints.map((c) => c.seq);
  return filesView({ seqs, seq, files, path: state.files.path, content });
}

function tryHtml() {
  const head = state.ws.head_seq;
  if (!state.form) {
    state.form = { agent_id: "my-agent", base_seq: head, op: "replace", match_policy: "fuzzy", path: "backend/server.py", search: "", replace: "", content: "", message: "", dry_run: false };
  }
  const paths = [...new Set(state.transactions.flatMap((t) => t.edits.map((e) => e.path)))].sort();
  return tryForm(state.form, { seqs: state.checkpoints.map((c) => c.seq), paths, headSeq: head });
}

function rawJson(obj) {
  return `<details class="raw"><summary>Raw API response (what the agent receives)</summary><pre>${esc(JSON.stringify(obj, null, 2))}</pre></details>`;
}

function readForm(form) {
  const data = new FormData(form);
  const f = state.form;
  for (const key of ["agent_id", "op", "match_policy", "path", "search", "replace", "content", "message"]) {
    if (data.has(key)) f[key] = data.get(key);
  }
  f.base_seq = Number(data.get("base_seq"));
  f.dry_run = data.get("dry_run") === "on";
}

async function submitForm(form) {
  readForm(form);
  const f = state.form;
  const edit = { op: f.op, path: f.path };
  if (f.op === "replace") Object.assign(edit, { search: f.search, replace: f.replace });
  if (f.op === "create" || f.op === "write") edit.content = f.content;
  const body = { agent_id: f.agent_id, base_seq: f.base_seq, message: f.message || `${f.op} ${f.path}`, match_policy: f.match_policy, dry_run: f.dry_run, edits: [edit] };
  const out = $("try-result");
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const report = await api.submit(state.ws.id, state.token, body);
    out.innerHTML = reportView(report, { headSeq: state.ws.head_seq, showRestore: false }) + curlFor(body) + rawJson(report);
    if (!report.dry_run) {
      if (report.transaction_id) state.selected = `tx:${report.transaction_id}`;
      const keep = out.innerHTML;
      await loadWorkspace(state.ws.id); // re-renders the panel; put the result back
      if (state.tab === "try") $("try-result").innerHTML = keep;
    }
  } catch (err) {
    out.innerHTML = `<div class="callout"><span class="code">${esc(err.code)}</span><p>${esc(err.message)}</p></div>`;
  } finally {
    const b = document.querySelector("#try-form button[type=submit]");
    if (b) b.disabled = false;
  }
}

function curlFor(body) {
  const json = JSON.stringify(body, null, 2).replace(/'/g, "'\\''");
  return `<details class="raw"><summary>Same request with curl</summary><pre>curl -X POST "$EDITLEDGER_URL/api/workspaces/${esc(state.ws.id)}/transactions" \\
  -H "Authorization: Bearer $WORKSPACE_TOKEN" \\
  -H "Content-Type: application/json" \\
  -H "Idempotency-Key: $(uuidgen)" \\
  -d '${esc(json)}'</pre></details>`;
}

// ------------------------------------------------------------------ events

document.addEventListener("click", (event) => {
  const t = event.target.closest("button");
  if (!t) return;
  if (t.matches(".entry")) {
    state.selected = t.dataset.key;
    state.tab = "details";
    render();
  } else if (t.dataset.tab) {
    state.tab = t.dataset.tab;
    render();
  } else if (t.dataset.restore) {
    // Two-step confirmation (browser confirm() dialogs are not available everywhere).
    if (t.dataset.armed) {
      restore(Number(t.dataset.restore));
    } else {
      t.dataset.armed = "1";
      t.textContent = `Click again to restore #${t.dataset.restore}`;
      setTimeout(() => {
        if (t.isConnected) {
          delete t.dataset.armed;
          t.textContent = `Restore workspace to #${t.dataset.restore}`;
        }
      }, 4000);
    }
  } else if (t.dataset.path) {
    state.files.path = t.dataset.path;
    renderPanel();
  } else if (t.dataset.preset) {
    const p = PRESETS[t.dataset.preset];
    Object.assign(state.form, { op: "replace", base_seq: state.ws.head_seq, match_policy: "fuzzy", search: "", replace: "", content: "", dry_run: false });
    Object.assign(state.form, p);
    if (p.base !== undefined) state.form.base_seq = Math.min(p.base, state.ws.head_seq);
    renderPanel();
  }
});

document.addEventListener("change", (event) => {
  if (event.target.id === "file-seq") {
    state.files.seq = Number(event.target.value);
    renderPanel();
  } else if (event.target.name === "op" && event.target.form?.id === "try-form") {
    readForm(event.target.form);
    renderPanel();
  }
});

document.addEventListener("submit", (event) => {
  if (event.target.id === "try-form") {
    event.preventDefault();
    submitForm(event.target);
  }
});

// ------------------------------------------------------------------ boot

async function boot() {
  $("mode").textContent = transport.label;
  $("foot-note").textContent = pySources
    ? "Live demo: the Python engine runs in this tab; data resets when you reload."
    : "Data is stored in the server's SQLite database.";
  const button = $("run-demo");
  button.addEventListener("click", runDemo);
  try {
    await api.ready();
    if (!pySources) {
      let saved = null;
      try {
        saved = JSON.parse(localStorage.getItem("editledger:last") || "null");
      } catch {
        saved = null;
      }
      if (saved?.id) {
        try {
          state.token = saved.token;
          await loadWorkspace(saved.id);
          return;
        } catch {
          state.token = null; // workspace gone (e.g. fresh database): fall through to the landing state
        }
      }
    }
    button.disabled = false;
    button.textContent = "Try the demo: replay two agents";
  } catch (err) {
    setProgress(`Could not start the engine: ${err.message}`);
  }
}

boot();
