import pytest
from fastapi.testclient import TestClient

from editledger import api as api_module
from editledger.api import create_app


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(str(tmp_path / "api.db")))


@pytest.fixture
def demo(client):
    r = client.post("/api/demo")
    assert r.status_code == 201
    return r.json()["workspace"]["id"], r.json()["token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_demo_scenario_produces_expected_outcomes(client, demo):
    txs = client.get(f"/api/workspaces/{demo[0]}/transactions").json()["transactions"]
    codes = [t["error"]["code"] if t["error"] else t["status"] for t in reversed(txs)]
    assert codes == [
        "committed", "committed", "committed", "VALIDATION_FAILED", "committed",
        "committed", "STALE_FILE", "AMBIGUOUS_MATCH", "VALIDATION_FAILED", "committed",
    ]
    m = client.get(f"/api/workspaces/{demo[0]}/metrics").json()
    assert m["recovered_by_tolerant_matching"] == 2 and m["lost_updates_prevented"] == 1 and m["auto_rebased_edits"] == 1


def test_status_codes_for_reports(client, demo):
    ws, token = demo
    url = f"/api/workspaces/{ws}/transactions"
    ok = client.post(url, headers=auth(token), json={"edits": [{"op": "create", "path": "x.txt", "content": "x"}]})
    assert ok.status_code == 201 and ok.json()["status"] == "committed"
    rejected = client.post(url, headers=auth(token), json={"edits": [{"op": "delete", "path": "missing.txt"}]})
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "FILE_NOT_FOUND"
    conflict = client.post(url, headers=auth(token), json={"base_seq": 0, "edits": [{"op": "write", "path": "backend/requirements.txt", "content": "x\n"}]})
    assert conflict.status_code == 409


def test_idempotent_retry_over_http(client, demo):
    ws, token = demo
    url = f"/api/workspaces/{ws}/transactions"
    body = {"edits": [{"op": "create", "path": "once.txt", "content": "1"}]}
    headers = {**auth(token), "Idempotency-Key": "abc-123"}
    first = client.post(url, headers=headers, json=body)
    second = client.post(url, headers=headers, json=body)
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert client.get(f"/api/workspaces/{ws}").json()["head_seq"] == first.json()["checkpoint_seq"]


def test_auth_and_error_shapes(client, demo):
    ws, token = demo
    url = f"/api/workspaces/{ws}/transactions"
    body = {"edits": [{"op": "delete", "path": "frontend/package.json"}]}
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, headers=auth("elt_nope"), json=body).status_code == 403
    bad = client.post(url, headers=auth(token), json={"edits": [{"op": "delete", "path": "../x"}]})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_PATH"
    assert client.get("/api/workspaces/doesnotexist").status_code == 404
    assert client.get(f"/api/workspaces/{ws}/file", params={"path": "nope.py"}).status_code == 404
    assert client.post(f"/api/workspaces/{ws}/rollback", json={"target_seq": 0}).status_code == 401


def test_body_size_limit(client, demo, monkeypatch):
    big = "x" * (3 * 1024 * 1024)
    r = client.post(f"/api/workspaces/{demo[0]}/transactions", headers=auth(demo[1]),
                    json={"edits": [{"op": "write", "path": "big.txt", "content": big}]})
    assert r.status_code == 413


def test_rollback_and_diff_endpoints(client, demo):
    ws, token = demo
    r = client.post(f"/api/workspaces/{ws}/rollback", headers=auth(token), json={"target_seq": 0})
    assert r.status_code == 201 and r.json()["kind"] == "rollback"
    seq = r.json()["seq"]
    diff = client.get(f"/api/workspaces/{ws}/diff", params={"from_seq": seq - 1, "to_seq": seq}).json()
    assert {f["path"] for f in diff["files"]} >= {"backend/server.py", "backend/tests/test_todos.py"}


def test_create_rate_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "CREATE_LIMIT_PER_MINUTE", 2)
    client = TestClient(create_app(str(tmp_path / "rl.db")))
    body = {"name": "w", "files": {"a.txt": "a"}}
    assert [client.post("/api/workspaces", json=body).status_code for _ in range(3)] == [201, 201, 429]


def test_frontend_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "EditLedger" in r.text
