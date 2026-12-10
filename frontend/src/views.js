// Pure render helpers: data in, HTML string out. Every value from the API is escaped.

export const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const STRATEGY_COLORS = { exact: "var(--ink)", whitespace: "#8fd0f2", reindent: "var(--sky)", fuzzy: "var(--accent)" };
const CODE_LABELS = {
  VALIDATION_FAILED: "Blocked: would break syntax",
  STALE_FILE: "Conflict: lost update prevented",
  STALE_REGION: "Conflict: region changed underneath",
  AMBIGUOUS_MATCH: "Rejected: ambiguous anchor",
  NO_MATCH: "Rejected: search text not found",
  FILE_NOT_FOUND: "Rejected: file not found",
  FILE_EXISTS: "Rejected: file already exists",
  NO_CHANGES: "Rejected: no changes",
  OCCURRENCE_OUT_OF_RANGE: "Rejected: occurrence out of range",
};

const time = (iso) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
};
const pct = (x) => (x == null ? "–" : `${Math.round(x * 100)}%`);

export function heroSummary(ws, m) {
  const t = m.transactions;
  const stopped = t.rejected + t.conflict;
  const s = m.applied_replace_edits_by_strategy;
  const total = Object.values(s).reduce((a, b) => a + b, 0) || 1;
  const bar = Object.entries(s)
    .filter(([, n]) => n > 0)
    .map(([k, n]) => `<i style="width:${(n / total) * 100}%;background:${STRATEGY_COLORS[k]}" title="${k}: ${n}"></i>`)
    .join("");
  const legend = Object.entries(s)
    .map(([k, n]) => `<span><i style="background:${STRATEGY_COLORS[k]}"></i>${k} ${n}</span>`)
    .join("");
  return `
    <div class="loaded">
      <h1 class="finding">${t.total} agent transactions: ${t.committed} committed, ${stopped} rejected with nothing half-applied</h1>
      <p class="sub">Workspace <b>${esc(ws.name)}</b> · head at checkpoint #${ws.head_seq} · ${ws.file_count} files${ws.is_demo ? " · demo data from a scripted two-agent replay, processed by the real engine" : ""}</p>
      <div class="kpis">
        <div class="kpi"><b>${pct(t.commit_rate)}</b><span>commit rate</span></div>
        <div class="kpi"><b>${m.recovered_by_tolerant_matching}</b><span>edits recovered by tolerant matching</span></div>
        <div class="kpi attn"><b>${m.broken_commits_blocked}</b><span>syntax-breaking commits blocked</span></div>
        <div class="kpi attn"><b>${m.lost_updates_prevented}</b><span>lost updates prevented</span></div>
        <div class="kpi"><b>${m.auto_rebased_edits}</b><span>edits auto-rebased onto newer head</span></div>
        <div class="kpi"><b>${m.latency_ms.p95 ?? "–"}<small> ms</small></b><span>p95 plan + commit time</span></div>
      </div>
      <div class="lower">
      <div class="strategy">
        <b>How applied search/replace edits were matched</b>
        <div class="strategy-bar">${bar}</div>
        <div class="legend">${legend}</div>
      </div>
      <div class="hero-actions">
        <button class="btn" id="rerun-demo">Run the demo again (new workspace)</button>
        <span class="progress" id="progress" role="status"></span>
      </div>
      </div>
    </div>`;
}

export function ledgerList(entries, selectedKey) {
  if (!entries.length) return `<li class="empty">No activity yet.</li>`;
  return entries
    .map((e) => {
      const current = e.key === selectedKey;
      if (e.kind === "tx") {
        const tx = e.tx;
        const code = tx.error?.code;
        const strategies = [...new Set(tx.edits.filter((x) => x.status === "applied" || x.status === "discarded").map((x) => x.strategy))]
          .filter((s) => s && s !== "exact")
          .map((s) => `<span class="pill s-${esc(s)}">${esc(s)}</span>`)
          .join("");
        const rebased = tx.edits.some((x) => x.rebased && x.status === "applied") ? `<span class="pill rebased">rebased</span>` : "";
        return `<li><button class="entry" data-key="${esc(e.key)}" aria-current="${current}">
          <span class="dot ${esc(tx.status)}"></span>
          <span class="entry-title">${esc(tx.message)}</span>
          <span class="seq">${tx.checkpoint_seq != null ? `#${tx.checkpoint_seq}` : "—"}</span>
          <span class="entry-meta">${esc(tx.agent_id)} · ${time(tx.created_at)} ${code ? `<span class="pill ${esc(tx.status)}">${esc(code)}</span>` : ""}${strategies}${rebased}</span>
        </button></li>`;
      }
      const cp = e.cp;
      return `<li><button class="entry" data-key="${esc(e.key)}" aria-current="${current}">
        <span class="dot ${esc(cp.kind)}"></span>
        <span class="entry-title">${esc(cp.message)}</span>
        <span class="seq">#${cp.seq}</span>
        <span class="entry-meta">${esc(cp.agent_id)} · ${time(cp.created_at)} · ${cp.kind === "rollback" ? "rollback" : `${cp.files_changed} files`}</span>
      </button></li>`;
    })
    .join("");
}

export function reportView(tx, { headSeq, showRestore = true } = {}) {
  const err = tx.error;
  const statusLabel = tx.dry_run ? (tx.status === "would_commit" ? "dry run: would commit" : `dry run: ${tx.status}`) : tx.status;
  const restore =
    showRestore && tx.checkpoint_seq != null && tx.checkpoint_seq !== headSeq
      ? `<button class="btn small warn" data-restore="${tx.checkpoint_seq}">Restore workspace to #${tx.checkpoint_seq}</button>`
      : "";
  return `
    <div class="card">
      <div class="detail-head">
        <span class="pill ${esc(tx.status)}">${esc(statusLabel)}</span>
        <h3>${esc(tx.message)}</h3>
        ${restore}
      </div>
      <div class="facts">
        <span>agent <b>${esc(tx.agent_id)}</b></span>
        <span>based on <b>#${tx.base_seq}</b>, head was <b>#${tx.head_seq_before}</b></span>
        ${tx.checkpoint_seq != null ? `<span>created <b>#${tx.checkpoint_seq}</b></span>` : ""}
        <span>${tx.edits.length} edit${tx.edits.length === 1 ? "" : "s"} · ${esc(tx.match_policy)} policy</span>
        <span>${tx.duration_ms} ms${tx.attempts > 1 ? ` · ${tx.attempts} attempts` : ""}</span>
        ${tx.stats.files_changed ? `<span><b class="add-n">+${tx.stats.lines_added}</b> <b class="del-n">−${tx.stats.lines_removed}</b></span>` : ""}
      </div>
    </div>
    ${err ? errorCallout(tx) : ""}
    ${tx.warnings?.length ? `<div class="card"><h3>Warnings (not blocking)</h3>${tx.warnings.map((w) => `<p class="mono">${esc(w.path)}${w.line ? `:${w.line}` : ""} — ${esc(w.message)}</p>`).join("")}</div>` : ""}
    <div class="card">
      <h3>Edits</h3>
      <div style="overflow-x:auto"><table class="edits-table">
        <thead><tr><th>#</th><th>Op</th><th>Path</th><th>Outcome</th><th>Match</th><th class="num">Lines</th></tr></thead>
        <tbody>${tx.edits.map(editRow).join("")}</tbody>
      </table></div>
    </div>`;
}

function editRow(e) {
  const match = e.strategy
    ? `<span class="pill s-${esc(e.strategy)}">${esc(e.strategy)}${e.confidence != null && e.confidence < 1 ? ` ${e.confidence}` : ""}</span>${e.rebased ? ` <span class="pill rebased">rebased</span>` : ""}`
    : "—";
  const matched = e.matched_text
    ? `<details class="matched"><summary>What the file actually contained</summary><pre>${esc(e.matched_text)}</pre></details>`
    : "";
  return `<tr>
    <td>${e.index}</td><td>${esc(e.op)}</td>
    <td class="mono" style="overflow-wrap:anywhere">${esc(e.path)}${matched}</td>
    <td><span class="pill ${esc(e.status)}">${esc(e.status)}</span></td>
    <td>${match}</td>
    <td class="num">${e.lines ? (e.lines[0] === e.lines[1] ? e.lines[0] : `${e.lines[0]}–${e.lines[1]}`) : "—"}</td>
  </tr>`;
}

function errorCallout(tx) {
  const err = tx.error;
  const d = err.details || {};
  let hint = "";
  if (d.candidates?.length) {
    hint = `<div class="hint">Matches at: ${d.candidates.map((c) => `line ${c.line_start}${c.similarity ? ` (${c.similarity})` : ""}`).join(", ")}</div>`;
  }
  if (d.closest_match) {
    hint += `<div class="hint">Closest region, lines ${d.closest_match.line_start}–${d.closest_match.line_end} (similarity ${d.closest_match.similarity}):<pre>${esc(d.closest_match.text)}</pre></div>`;
  }
  if (d.snippet) {
    const errLine = d.issue?.line;
    const rows = d.snippet.lines
      .map((l, i) => {
        const n = d.snippet.start_line + i;
        return `<span class="${n === errLine ? "err-line" : ""}">${String(n).padStart(4)}  ${esc(l)}</span>`;
      })
      .join("\n");
    hint += `<div class="hint">${esc(d.path)} after the edit:<pre>${rows}</pre></div>`;
  }
  return `<div class="callout ${tx.status === "conflict" ? "conflict" : ""}">
    <span class="code">${esc(err.code)}</span> · <b>${esc(CODE_LABELS[err.code] || "Rejected")}</b>
    <p>${esc(err.message)}</p>
    <p class="muted" style="font-size:14px">Nothing from this transaction was written. The agent receives this report and can retry.</p>
    ${hint}
  </div>`;
}

export function checkpointView(cp, headSeq, fileCount) {
  const restore =
    cp.seq !== headSeq ? `<button class="btn small warn" data-restore="${cp.seq}">Restore workspace to #${cp.seq}</button>` : "";
  const what =
    cp.kind === "init"
      ? `Initial import of ${fileCount ?? cp.files_changed} files.`
      : `Restored the files of checkpoint #${cp.restored_from}. History is kept: this rollback is itself checkpoint #${cp.seq}, so it can be undone too.`;
  return `<div class="card">
    <div class="detail-head"><span class="pill">${esc(cp.kind)}</span><h3>${esc(cp.message)}</h3>${restore}</div>
    <div class="facts"><span>checkpoint <b>#${cp.seq}</b></span><span>by <b>${esc(cp.agent_id)}</b></span>
    <span><b class="add-n">+${cp.lines_added}</b> <b class="del-n">−${cp.lines_removed}</b></span></div>
    <p>${esc(what)}</p>
  </div>`;
}

export function diffView(diff) {
  if (!diff || !diff.files.length) return "";
  return `<div class="card"><h3>Changes in #${diff.to_seq} (compared with #${diff.from_seq})</h3>${diff.files.map(fileDiff).join("")}</div>`;
}

function fileDiff(f) {
  let oldN = 0;
  let newN = 0;
  const rows = [];
  for (const line of f.diff.split("\n")) {
    if (line.startsWith("---") || line.startsWith("+++")) continue;
    const h = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/);
    if (h) {
      oldN = +h[1];
      newN = +h[2];
      rows.push(`<tr class="hunk"><td colspan="3">${esc(line)}</td></tr>`);
    } else if (line.startsWith("+")) {
      rows.push(`<tr class="add"><td class="ln"></td><td class="ln">${newN++}</td><td>${esc(line)}</td></tr>`);
    } else if (line.startsWith("-")) {
      rows.push(`<tr class="del"><td class="ln">${oldN++}</td><td class="ln"></td><td>${esc(line)}</td></tr>`);
    } else if (line.length) {
      rows.push(`<tr><td class="ln">${oldN++}</td><td class="ln">${newN++}</td><td>${esc(line)}</td></tr>`);
    }
  }
  return `<div class="diff"><div class="diff-head"><span>${esc(f.path)}</span><span>${esc(f.status)} <span class="add-n">+${f.lines_added}</span> <span class="del-n">−${f.lines_removed}</span>${f.truncated ? " · truncated" : ""}</span></div>
    <div class="diff-body"><table>${rows.join("")}</table></div></div>`;
}

export function filesView({ seqs, seq, files, path, content }) {
  const options = seqs.map((s) => `<option value="${s}" ${s === seq ? "selected" : ""}>#${s}</option>`).join("");
  const list = files
    .map((f) => `<li><button data-path="${esc(f.path)}" aria-current="${f.path === path}">${esc(f.path)} <span class="muted">${f.size} B</span></button></li>`)
    .join("");
  const code =
    content == null
      ? `<div class="empty">Pick a file to view it at checkpoint #${seq}.</div>`
      : `<div class="code-view"><table>${content
          .split("\n")
          .map((l, i) => `<tr><td class="ln">${i + 1}</td><td>${esc(l)}</td></tr>`)
          .join("")}</table></div>`;
  return `<div class="card">
    <div class="actions" style="margin-bottom:12px"><label style="display:flex;align-items:center;gap:8px">Checkpoint <select id="file-seq" style="width:auto">${options}</select></label></div>
    <div class="files"><ul class="file-list">${list}</ul>${code}</div>
  </div>`;
}

export function tryForm(f, { seqs, paths, headSeq }) {
  const opt = (v, cur, label = v) => `<option value="${esc(v)}" ${String(v) === String(cur) ? "selected" : ""}>${esc(label)}</option>`;
  const isReplace = f.op === "replace";
  const needsContent = f.op === "create" || f.op === "write";
  return `<div class="card">
    <h3>Send an edit transaction as an agent</h3>
    <p class="muted" style="margin-top:0">Fill the form or start from a preset. Each preset reproduces a failure mode real coding agents hit.</p>
    <div class="presets">
      <button class="btn small" data-preset="reindent">Indentation drift</button>
      <button class="btn small" data-preset="typo">Wrong identifier</button>
      <button class="btn small" data-preset="ambiguous">Ambiguous anchor</button>
      <button class="btn small" data-preset="syntax">Break the syntax</button>
      <button class="btn small" data-preset="stale">Stale overwrite</button>
    </div>
  </div>
  <form class="card form" id="try-form" novalidate>
    <div class="row">
      <label>Agent id<input name="agent_id" value="${esc(f.agent_id)}" maxlength="64" required></label>
      <label>Based on checkpoint<select name="base_seq">${seqs.map((s) => opt(s, f.base_seq, s === headSeq ? `#${s} (head)` : `#${s}`)).join("")}</select></label>
      <label>Operation<select name="op">${["replace", "create", "write", "delete"].map((o) => opt(o, f.op)).join("")}</select></label>
      <label>Match policy<select name="match_policy">${["exact", "whitespace", "reindent", "fuzzy"].map((o) => opt(o, f.match_policy, o === "fuzzy" ? "fuzzy (all tiers)" : `${o} and stricter`)).join("")}</select></label>
    </div>
    <label>File path<input name="path" list="paths" value="${esc(f.path)}" required><datalist id="paths">${paths.map((p) => `<option value="${esc(p)}">`).join("")}</datalist></label>
    ${isReplace ? `<div class="row"><label>Search for<textarea name="search" spellcheck="false">${esc(f.search)}</textarea></label><label>Replace with<textarea name="replace" spellcheck="false">${esc(f.replace)}</textarea></label></div>` : ""}
    ${needsContent ? `<label>File content<textarea name="content" spellcheck="false">${esc(f.content)}</textarea></label>` : ""}
    <label>Commit message<input name="message" value="${esc(f.message)}" maxlength="300"></label>
    <div class="actions">
      <label class="check"><input type="checkbox" name="dry_run" ${f.dry_run ? "checked" : ""}> Dry run (plan only, write nothing)</label>
      <button class="btn primary" type="submit">Submit transaction</button>
    </div>
  </form>
  <div id="try-result"></div>`;
}
