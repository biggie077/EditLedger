import pytest

from editledger.engine import EditLedger
from editledger.store import Database

SERVER = """from fastapi import FastAPI

app = FastAPI()


@app.get("/a")
def a():
    return 1


@app.get("/b")
def b():
    return 2
"""


@pytest.fixture
def ledger(tmp_path):
    return EditLedger(Database(str(tmp_path / "test.db")))


@pytest.fixture
def workspace(ledger):
    created = ledger.create_workspace({"name": "test", "files": {"server.py": SERVER, "requirements.txt": "fastapi\n", "data.json": '{"a": 1}\n'}})
    return created["workspace"]["id"], created["token"]


def replace(path, search, rep, **extra):
    return {"op": "replace", "path": path, "search": search, "replace": rep, **extra}
