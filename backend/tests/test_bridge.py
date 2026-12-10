"""The in-browser bridge must speak the same protocol as the HTTP API."""

import json

from editledger import bridge


def call(method, **args):
    out = json.loads(bridge.call(method, json.dumps(args)))
    return out["status"], out["body"]


def test_bridge_mirrors_http_statuses():
    status, demo = call("demo")
    assert status == 201
    ws, token = demo["workspace"]["id"], demo["token"]

    status, report = call("submit", workspace_id=ws, token=token, body={"edits": [{"op": "delete", "path": "nope.txt"}]})
    assert status == 422 and report["error"]["code"] == "FILE_NOT_FOUND"

    status, err = call("submit", workspace_id=ws, token=None, body={"edits": [{"op": "delete", "path": "x"}]})
    assert status == 401 and err["error"]["code"] == "MISSING_TOKEN"

    status, cp = call("rollback", workspace_id=ws, token=token, body={"target_seq": 0})
    assert status == 201 and cp["kind"] == "rollback"

    status, body = call("metrics", workspace_id=ws)
    assert status == 200 and body["rollbacks"] == 1


def test_bridge_reports_unexpected_errors_as_500():
    status, body = call("getWorkspace")  # missing workspace_id -> KeyError inside the handler
    assert status == 500 and body["error"]["code"] == "INTERNAL"
