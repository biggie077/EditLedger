import threading

import pytest

from editledger.errors import AuthError, ForbiddenError, NotFoundError, ValidationError
from editledger.engine import EditLedger
from editledger.store import Database

from .conftest import replace


def submit(ledger, ws, body, key=None):
    return ledger.submit(ws[0], ws[1], body, key)


def test_commit_creates_checkpoint_and_persists(ledger, workspace, tmp_path):
    r = submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 10")]})
    assert r["status"] == "committed" and r["checkpoint_seq"] == 1
    # a fresh engine on the same database file sees the committed state
    reopened = EditLedger(Database(str(tmp_path / "test.db")))
    assert "return 10" in reopened.read_file(workspace[0], "server.py")["content"]
    assert reopened.get_workspace(workspace[0])["head_seq"] == 1


def test_transaction_is_all_or_nothing(ledger, workspace):
    r = submit(ledger, workspace, {"edits": [
        replace("server.py", "return 1", "return 10"),
        replace("server.py", "does not exist", "x"),
    ]})
    assert r["status"] == "rejected" and r["error"]["code"] == "NO_MATCH"
    assert [e["status"] for e in r["edits"]] == ["discarded", "rejected"]
    assert ledger.get_workspace(workspace[0])["head_seq"] == 0
    assert "return 1\n" in ledger.read_file(workspace[0], "server.py")["content"]


def test_rejected_transactions_are_recorded(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "nope nope", "x")]})
    txs = ledger.list_transactions(workspace[0])
    assert len(txs) == 1 and txs[0]["status"] == "rejected" and txs[0]["checkpoint_seq"] is None


def test_validation_gate_blocks_syntax_errors(ledger, workspace):
    r = submit(ledger, workspace, {"edits": [replace("server.py", "def a():", "def a()")]})
    assert r["status"] == "rejected" and r["error"]["code"] == "VALIDATION_FAILED"
    assert r["error"]["details"]["issue"]["line"] == 7
    r = submit(ledger, workspace, {"edits": [replace("data.json", '"a": 1', '"a": 1,')]})
    assert r["error"]["code"] == "VALIDATION_FAILED"


def test_gate_does_not_block_files_that_were_already_broken(ledger, workspace):
    submit(ledger, workspace, {"edits": [{"op": "write", "path": "broken.py", "content": "x = 1\n"}]})
    created = ledger.create_workspace({"name": "b", "files": {"broken.py": "def f(:\n    pass\n"}})
    ws = (created["workspace"]["id"], created["token"])
    r = submit(ledger, ws, {"edits": [replace("broken.py", "pass", "return 1")]})
    assert r["status"] == "committed"
    assert "pre-existing" in r["warnings"][0]["message"]


def test_stale_edit_on_untouched_region_is_rebased(ledger, workspace):
    submit(ledger, workspace, {"base_seq": 0, "edits": [replace("server.py", "return 1", "return 10")]})
    r = submit(ledger, workspace, {"base_seq": 0, "edits": [replace("server.py", "return 2", "return 20")]})
    assert r["status"] == "committed" and r["edits"][0]["rebased"] is True
    content = ledger.read_file(workspace[0], "server.py")["content"]
    assert "return 10" in content and "return 20" in content


def test_stale_edit_on_changed_region_conflicts(ledger, workspace):
    submit(ledger, workspace, {"base_seq": 0, "edits": [replace("server.py", "return 1", "return 10")]})
    r = submit(ledger, workspace, {"base_seq": 0, "edits": [replace("server.py", "    return 1\n", "    return 100\n")]})
    assert r["status"] == "conflict" and r["error"]["code"] == "STALE_REGION"


def test_whole_file_write_on_stale_file_is_a_lost_update(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("requirements.txt", "fastapi\n", "fastapi\npytest\n")]})
    r = submit(ledger, workspace, {"base_seq": 0, "edits": [{"op": "write", "path": "requirements.txt", "content": "flask\n"}]})
    assert r["status"] == "conflict" and r["error"]["code"] == "STALE_FILE"
    assert "pytest" in ledger.read_file(workspace[0], "requirements.txt")["content"]


def test_fuzzy_disabled_on_stale_files(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "return 2", "return 20")]})
    fuzzy_search = '@app.get("/a")\ndef a():\n    return 1  # one'
    r = submit(ledger, workspace, {"base_seq": 0, "edits": [replace("server.py", fuzzy_search, "x = 1")]})
    assert r["status"] != "committed"
    r = submit(ledger, workspace, {"base_seq": 1, "edits": [replace("server.py", fuzzy_search, '@app.get("/a")\ndef a():\n    return 5')]})
    assert r["status"] == "committed" and r["edits"][0]["strategy"] == "fuzzy"


def test_create_write_delete(ledger, workspace):
    r = submit(ledger, workspace, {"edits": [
        {"op": "create", "path": "pkg/new.py", "content": "X = 1\n"},
        {"op": "delete", "path": "data.json"},
        {"op": "write", "path": "requirements.txt", "content": "fastapi\nuvicorn\n"},
    ]})
    assert r["status"] == "committed" and r["stats"]["files_changed"] == 3
    paths = {f["path"] for f in ledger.list_files(workspace[0])["files"]}
    assert paths == {"pkg/new.py", "requirements.txt", "server.py"}
    assert submit(ledger, workspace, {"edits": [{"op": "create", "path": "pkg/new.py", "content": "y"}]})["error"]["code"] == "FILE_EXISTS"
    assert submit(ledger, workspace, {"edits": [{"op": "delete", "path": "data.json"}]})["error"]["code"] == "FILE_NOT_FOUND"


def test_no_op_transaction_rejected(ledger, workspace):
    r = submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 1")]})
    assert r["error"]["code"] == "NO_CHANGES"


def test_dry_run_writes_nothing(ledger, workspace):
    r = submit(ledger, workspace, {"dry_run": True, "edits": [replace("server.py", "return 1", "return 10")]})
    assert r["status"] == "would_commit" and r["dry_run"] is True
    assert ledger.get_workspace(workspace[0])["head_seq"] == 0
    assert ledger.list_transactions(workspace[0]) == []


def test_idempotency_key_replays_without_double_commit(ledger, workspace):
    body = {"edits": [replace("server.py", "return 1", "return 10")]}
    first = submit(ledger, workspace, body, key="req-1")
    again = submit(ledger, workspace, body, key="req-1")
    assert again["idempotent_replay"] is True and again["transaction_id"] == first["transaction_id"]
    assert ledger.get_workspace(workspace[0])["head_seq"] == 1
    with pytest.raises(ValidationError) as exc:
        submit(ledger, workspace, {"edits": [replace("server.py", "return 2", "return 3")]}, key="req-1")
    assert exc.value.code == "IDEMPOTENCY_KEY_REUSED"


def test_auth_required_for_writes(ledger, workspace):
    body = {"edits": [replace("server.py", "return 1", "return 10")]}
    with pytest.raises(AuthError):
        ledger.submit(workspace[0], None, body)
    with pytest.raises(ForbiddenError):
        ledger.submit(workspace[0], "elt_wrong", body)
    other = ledger.create_workspace({"name": "other", "files": {"a.txt": "a"}})
    with pytest.raises(ForbiddenError):
        ledger.submit(workspace[0], other["token"], body)  # a token only works for its own workspace


def test_rollback_is_a_new_checkpoint_and_reversible(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 10")]})
    submit(ledger, workspace, {"edits": [{"op": "create", "path": "new.txt", "content": "n"}]})
    cp = ledger.rollback(workspace[0], workspace[1], {"target_seq": 0})
    assert cp["seq"] == 3 and cp["kind"] == "rollback" and cp["restored_from"] == 0
    assert ledger.list_files(workspace[0])["files"] == ledger.list_files(workspace[0], 0)["files"]
    ledger.rollback(workspace[0], workspace[1], {"target_seq": 2})  # undo the rollback
    assert "return 10" in ledger.read_file(workspace[0], "server.py")["content"]
    with pytest.raises(ValidationError):
        ledger.rollback(workspace[0], workspace[1], {"target_seq": 2})  # already there
    with pytest.raises(NotFoundError):
        ledger.rollback(workspace[0], workspace[1], {"target_seq": 99})


def test_history_is_immutable(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 10")]})
    assert "return 1\n" in ledger.read_file(workspace[0], "server.py", seq=0)["content"]
    diff = ledger.diff(workspace[0], 0, 1)
    assert diff["files"][0]["lines_added"] == 1 and diff["files"][0]["lines_removed"] == 1


def test_blobs_are_deduplicated(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 10")]})
    ledger.rollback(workspace[0], workspace[1], {"target_seq": 0})
    with ledger.db.read() as conn:
        blobs = conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
    assert blobs == 4  # 3 original files + 1 modified version; the rollback reuses blobs


def test_metrics_come_from_recorded_rows(ledger, workspace):
    submit(ledger, workspace, {"edits": [replace("server.py", "return 1", "return 10")]})
    submit(ledger, workspace, {"edits": [replace("server.py", "def a():", "def a()")]})
    submit(ledger, workspace, {"edits": [replace("server.py", '@app.get("/b")\ndef b():', '@app.get("/b")\ndef bee():')]})
    m = ledger.metrics(workspace[0])
    assert m["transactions"] == {"total": 3, "committed": 2, "rejected": 1, "conflict": 0, "commit_rate": 0.667}
    assert m["broken_commits_blocked"] == 1
    assert m["applied_replace_edits_by_strategy"]["exact"] == 2


def test_concurrent_writers_all_commit_without_lost_updates(tmp_path):
    db_path = str(tmp_path / "concurrent.db")
    ledger = EditLedger(Database(db_path))
    lines = "".join(f"value_{i} = {i}\n" for i in range(12))
    created = ledger.create_workspace({"name": "race", "files": {"values.py": lines}})
    ws, token = created["workspace"]["id"], created["token"]
    results, errors = [], []
    barrier = threading.Barrier(12)

    def agent(i):
        engine = EditLedger(Database(db_path))  # each agent has its own connection(s)
        barrier.wait()
        try:
            results.append(engine.submit(ws, token, {"agent_id": f"agent-{i}", "base_seq": 0, "edits": [
                replace("values.py", f"value_{i} = {i}\n", f"value_{i} = {i * 100 + 1}\n")
            ]}))
        except Exception as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=agent, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert all(r["status"] == "committed" for r in results)
    assert sorted(r["checkpoint_seq"] for r in results) == list(range(1, 13))  # no gaps, no duplicates
    content = ledger.read_file(ws, "values.py")["content"]
    assert all(f"value_{i} = {i * 100 + 1}\n" in content for i in range(12))  # nobody's edit was lost
    assert sum(r["edits"][0]["rebased"] for r in results) == 11


def test_concurrent_overwrites_exactly_one_wins(tmp_path):
    db_path = str(tmp_path / "overwrite.db")
    ledger = EditLedger(Database(db_path))
    created = ledger.create_workspace({"name": "race", "files": {"config.txt": "v0\n"}})
    ws, token = created["workspace"]["id"], created["token"]
    results = []
    barrier = threading.Barrier(6)

    def agent(i):
        engine = EditLedger(Database(db_path))
        barrier.wait()
        results.append(engine.submit(ws, token, {"base_seq": 0, "edits": [{"op": "write", "path": "config.txt", "content": f"v{i + 1}\n"}]}))

    threads = [threading.Thread(target=agent, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = sorted(r["status"] for r in results)
    assert statuses.count("committed") == 1 and statuses.count("conflict") == 5
