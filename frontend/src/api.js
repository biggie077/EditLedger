// Typed-ish client over a transport. Transaction reports come back with 409/422 when an
// edit is rejected; those are results to show, not exceptions, so they are returned.

export class ApiError extends Error {
  constructor(status, error = {}) {
    super(error.message || `Request failed (${status})`);
    this.status = status;
    this.code = error.code || `HTTP_${status}`;
    this.details = error.details || {};
  }
}

export function createApi(transport) {
  async function call(method, args = {}) {
    const { status, body } = await transport.call(method, args);
    const isReport = body && Array.isArray(body.edits) && typeof body.status === "string";
    if ((status >= 400 || status === 0) && !isReport) throw new ApiError(status, body && body.error);
    return body;
  }

  return {
    transport,
    ready: () => transport.ready(),
    runDemo: () => call("demo"),
    workspace: (id) => call("getWorkspace", { workspace_id: id }),
    checkpoints: (id) => call("checkpoints", { workspace_id: id }).then((r) => r.checkpoints),
    transactions: (id) => call("transactions", { workspace_id: id, limit: 200 }).then((r) => r.transactions),
    metrics: (id) => call("metrics", { workspace_id: id }),
    files: (id, seq) => call("files", { workspace_id: id, seq }),
    file: (id, path, seq) => call("file", { workspace_id: id, path, seq }),
    diff: (id, from_seq, to_seq) => call("diff", { workspace_id: id, from_seq, to_seq }),
    submit: (id, token, body, idempotency_key) => call("submit", { workspace_id: id, token, body, idempotency_key }),
    rollback: (id, token, target_seq) => call("rollback", { workspace_id: id, token, body: { target_seq, agent_id: "user" } }),
  };
}
