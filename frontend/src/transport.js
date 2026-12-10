// Two ways to reach the same engine. Both return { status, body } with the HTTP API's
// status codes and JSON bodies, so the rest of the UI doesn't care which one is used.

const PYODIDE_VERSION = "0.29.5";

// Talks to the FastAPI server (production / local development).
export class HttpTransport {
  label = "Connected to API server";

  async ready() {}

  async call(method, a = {}) {
    const ws = a.workspace_id ? encodeURIComponent(a.workspace_id) : "";
    const qs = (params) => {
      const p = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) p.set(k, v);
      const s = p.toString();
      return s ? `?${s}` : "";
    };
    const routes = {
      demo: ["POST", "/api/demo"],
      createWorkspace: ["POST", "/api/workspaces", a.body],
      getWorkspace: ["GET", `/api/workspaces/${ws}`],
      checkpoints: ["GET", `/api/workspaces/${ws}/checkpoints`],
      files: ["GET", `/api/workspaces/${ws}/files${qs({ seq: a.seq })}`],
      file: ["GET", `/api/workspaces/${ws}/file${qs({ path: a.path, seq: a.seq })}`],
      diff: ["GET", `/api/workspaces/${ws}/diff${qs({ from_seq: a.from_seq, to_seq: a.to_seq })}`],
      transactions: ["GET", `/api/workspaces/${ws}/transactions${qs({ limit: a.limit })}`],
      submit: ["POST", `/api/workspaces/${ws}/transactions`, a.body],
      rollback: ["POST", `/api/workspaces/${ws}/rollback`, a.body],
      metrics: ["GET", `/api/workspaces/${ws}/metrics`],
    };
    const [verb, path, body] = routes[method];
    const headers = { "Content-Type": "application/json" };
    if (a.token) headers.Authorization = `Bearer ${a.token}`;
    if (a.idempotency_key) headers["Idempotency-Key"] = a.idempotency_key;
    let res;
    try {
      res = await fetch(path, { method: verb, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch {
      return { status: 0, body: { error: { code: "NETWORK", message: "Could not reach the API server." } } };
    }
    let json;
    try {
      json = await res.json();
    } catch {
      json = { error: { code: "BAD_RESPONSE", message: `Unexpected response (HTTP ${res.status})` } };
    }
    return { status: res.status, body: json };
  }
}

// Runs the real Python engine inside the browser with Pyodide (CPython compiled to
// WebAssembly) and an in-memory SQLite database. Used by the static live demo.
export class PyodideTransport {
  label = "Engine running in your browser (Python → WebAssembly)";

  constructor(sources, onProgress = () => {}) {
    this.sources = sources;
    this.onProgress = onProgress;
    this.bridge = null;
    this.loading = null;
  }

  ready() {
    if (!this.loading) this.loading = this.#boot();
    return this.loading;
  }

  async #boot() {
    this.onProgress("Downloading the Python runtime (WebAssembly, ~10 MB)…");
    await loadScript(`https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/pyodide.js`);
    const py = await window.loadPyodide({ indexURL: `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/` });
    this.onProgress("Loading SQLite…");
    await py.loadPackage("sqlite3");
    this.onProgress("Starting the EditLedger engine…");
    for (const [path, source] of Object.entries(this.sources)) {
      const full = `/app/${path}`;
      py.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
      py.FS.writeFile(full, source);
    }
    py.runPython("import sys; sys.path.insert(0, '/app')");
    this.bridge = py.pyimport("editledger.bridge");
    this.onProgress("");
  }

  async call(method, a = {}) {
    await this.ready();
    return JSON.parse(this.bridge.call(method, JSON.stringify(a)));
  }
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = resolve;
    s.onerror = () => reject(new Error(`Could not load ${src}`));
    document.head.appendChild(s);
  });
}
