"""Scripted agent replay used by "Try demo".

Two agents (a builder and a tester) extend a small FastAPI + React todo app. The
script is fixed, but every request goes through the real engine: matching,
rebasing, validation gates and storage all run for real, and every number on the
dashboard is computed from what got recorded. The steps are chosen to show the
failure modes coding agents actually hit: drifted indentation, paraphrased search
text, syntax-breaking edits, ambiguous anchors and concurrent writers.
"""

from __future__ import annotations

from .engine import EditLedger

SERVER_PY = '''from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Todo API")


class Todo(BaseModel):
    id: int
    title: str
    done: bool = False


todos: list[Todo] = []


@app.get("/api/todos")
def list_todos():
    # return all todos
    return todos


@app.post("/api/todos")
def create_todo(todo: Todo):
    todos.append(todo)
    return todo


@app.patch("/api/todos/{todo_id}")
def toggle_todo(todo_id: int):
    for todo in todos:
        if todo.id == todo_id:
            todo.done = not todo.done
            return todo
    raise HTTPException(status_code=404, detail="Todo not found")


@app.delete("/api/todos/{todo_id}")
def delete_todo(todo_id: int):
    for todo in todos:
        if todo.id == todo_id:
            todos.remove(todo)
            return todo
    raise HTTPException(status_code=404, detail="Todo not found")
'''

REQUIREMENTS = "fastapi==0.115.0\nuvicorn==0.30.6\n"

PACKAGE_JSON = '''{
  "name": "todo-frontend",
  "private": true,
  "scripts": {
    "dev": "vite",
    "build": "vite build"
  },
  "dependencies": {
    "react": "^18.3.1",
    "react-dom": "^18.3.1"
  }
}
'''

APP_JSX = '''export default function TodoItem({ todo, onToggle }) {
  return (
    <li className={todo.done ? "done" : ""} onClick={() => onToggle(todo.id)}>
      <span className="title">{todo.title}</span>
    </li>
  );
}
'''

TEST_PY = '''from fastapi.testclient import TestClient

from server import app

client = TestClient(app)


def test_create_and_list():
    client.post("/api/todos", json={"id": 1, "title": "write tests", "priority": 2})
    assert client.get("/api/todos").json()[0]["title"] == "write tests"
'''


def _replace(path: str, search: str, replace: str, **extra) -> dict:
    return {"op": "replace", "path": path, "search": search, "replace": replace, **extra}


def run_demo(ledger: EditLedger) -> dict:
    created = ledger.create_workspace(
        {
            "name": "todo-app (demo)",
            "files": {
                "backend/server.py": SERVER_PY,
                "backend/requirements.txt": REQUIREMENTS,
                "frontend/package.json": PACKAGE_JSON,
                "frontend/src/TodoItem.jsx": APP_JSX,
            },
        },
        is_demo=True,
    )
    ws = created["workspace"]["id"]
    token = created["token"]

    def send(body: dict) -> dict:
        return ledger.submit(ws, token, body)

    # 1. Exact match: add a field to the model.
    send({
        "agent_id": "builder-agent", "base_seq": 0, "message": "Add priority field to Todo",
        "edits": [_replace("backend/server.py", "    done: bool = False\n", "    done: bool = False\n    priority: int = 0\n")],
    })

    # 2. The agent copied the function body without its indentation. Reindent tier recovers it.
    send({
        "agent_id": "builder-agent", "base_seq": 1, "message": "Sort todos by priority",
        "edits": [_replace(
            "backend/server.py",
            "# return all todos\nreturn todos",
            "# highest priority first\nreturn sorted(todos, key=lambda t: -t.priority)",
        )],
    })

    # 3. The agent remembers the error message wrong. Fuzzy tier finds the block; the
    #    report shows what the file really contained.
    send({
        "agent_id": "builder-agent", "base_seq": 2, "message": "Return 404 with the missing id",
        "edits": [_replace(
            "backend/server.py",
            '''def toggle_todo(todo_id: int):
    for todo in todos:
        if todo.id == todo_id:
            todo.done = not todo.done
            return todo
    raise HTTPException(status_code=404, detail="Not found")''',
            '''def toggle_todo(todo_id: int):
    for todo in todos:
        if todo.id == todo_id:
            todo.done = not todo.done
            return todo
    raise HTTPException(status_code=404, detail=f"Todo {todo_id} not found")''',
        )],
    })

    # 4. A syntax error (missing colon). The validation gate blocks the commit.
    broken = '''@app.get("/api/todos/{todo_id}")
def get_todo(todo_id: int)
    return next(t for t in todos if t.id == todo_id)


@app.delete("/api/todos/{todo_id}")'''
    send({
        "agent_id": "builder-agent", "base_seq": 3, "message": "Add GET /api/todos/{id}",
        "edits": [_replace("backend/server.py", '@app.delete("/api/todos/{todo_id}")', broken)],
    })

    # 5. The agent reads the gate's error report and retries with the fix.
    send({
        "agent_id": "builder-agent", "base_seq": 3, "message": "Add GET /api/todos/{id} (fixed syntax)",
        "edits": [_replace("backend/server.py", '@app.delete("/api/todos/{todo_id}")', broken.replace("int)\n", "int):\n", 1))],
    })

    # 6. A second agent has been working from checkpoint #1. server.py changed since then,
    #    but the line it edits did not, so its edit is rebased automatically.
    send({
        "agent_id": "test-agent", "base_seq": 1, "message": "Add API tests and test dependencies",
        "edits": [
            _replace("backend/server.py", 'app = FastAPI(title="Todo API")', 'app = FastAPI(title="Todo API", version="0.2.0")'),
            {"op": "create", "path": "backend/tests/test_todos.py", "content": TEST_PY},
            _replace("backend/requirements.txt", "uvicorn==0.30.6\n", "uvicorn==0.30.6\npytest==8.3.3\nhttpx==0.27.2\n"),
        ],
    })

    # 7. The builder, still on checkpoint #4, overwrites requirements.txt wholesale. That would
    #    silently drop the tester's dependencies: rejected as a lost update.
    send({
        "agent_id": "builder-agent", "base_seq": 4, "message": "Pin dependency versions",
        "edits": [{"op": "write", "path": "backend/requirements.txt", "content": "fastapi==0.115.0\nuvicorn==0.30.6\npydantic==2.9.2\n"}],
    })

    # 8. An anchor that appears in three functions. The engine refuses to guess.
    send({
        "agent_id": "builder-agent", "base_seq": 5, "message": "Log returned todo",
        "edits": [_replace("backend/server.py", "    return todo\n", "    print(todo)\n    return todo\n")],
    })

    # 9. A trailing comma makes package.json invalid JSON. Blocked by the gate.
    send({
        "agent_id": "builder-agent", "base_seq": 5, "message": "Add classnames dependency",
        "edits": [_replace("frontend/package.json", '"react-dom": "^18.3.1"', '"react-dom": "^18.3.1",\n    "classnames": "^2.5.1",')],
    })

    # 10. A clean multi-file change to finish.
    send({
        "agent_id": "builder-agent", "base_seq": 5, "message": "Show priority badge in UI",
        "edits": [
            _replace(
                "frontend/src/TodoItem.jsx",
                '      <span className="title">{todo.title}</span>\n',
                '      <span className="title">{todo.title}</span>\n'
                '      {todo.priority > 0 && <span className="badge">P{todo.priority}</span>}\n',
            ),
            _replace("frontend/package.json", '"react-dom": "^18.3.1"', '"react-dom": "^18.3.1",\n    "classnames": "^2.5.1"'),
        ],
    })
    return {"workspace": ledger.get_workspace(ws), "token": token}
