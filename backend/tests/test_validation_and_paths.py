import pytest

from editledger.errors import LimitExceeded, ValidationError
from editledger.paths import normalize_path
from editledger.schemas import parse_transaction
from editledger.validators import validate


@pytest.mark.parametrize("raw,expected", [("src/app.py", "src/app.py"), ("./src//app.py", "src/app.py"), ("a/./b.txt", "a/b.txt")])
def test_paths_are_normalised(raw, expected):
    assert normalize_path(raw) == expected


@pytest.mark.parametrize("raw", ["../etc/passwd", "/etc/passwd", "a/../../b", "a\\b", "", "~/x", "a\x00b", "a/b?c", "."])
def test_unsafe_paths_rejected(raw):
    with pytest.raises(ValidationError):
        normalize_path(raw)


def test_python_gate_reports_line():
    issues = validate("app.py", "def f()\n    return 1\n")
    assert issues[0].level == "error" and issues[0].line == 1


def test_python_gate_does_not_execute_code(tmp_path):
    marker = tmp_path / "ran"
    validate("evil.py", f"open({str(marker)!r}, 'w').write('x')\n")
    assert not marker.exists()


def test_json_and_toml_gates():
    assert validate("p.json", '{"a": 1,}')[0].level == "error"
    assert validate("p.json", '{"a": 1}') == []
    assert validate("c.toml", "a = \n")[0].level == "error"


def test_js_delimiter_check_is_a_warning_only():
    issues = validate("App.jsx", "function f() {\n  return (<p>Don't</p>;\n}\n")
    assert issues and all(i.level == "warning" for i in issues)
    assert validate("App.jsx", "const s = '}';\nfunction f() { return [1, 2]; }\n") == []


def test_unknown_extensions_are_not_validated():
    assert validate("notes.md", "{{{") == []


def test_transaction_validation_errors():
    with pytest.raises(ValidationError):
        parse_transaction({"edits": []})
    with pytest.raises(ValidationError):
        parse_transaction({"edits": [{"op": "rename", "path": "a"}]})
    with pytest.raises(ValidationError):
        parse_transaction({"edits": [{"op": "replace", "path": "a", "search": "x"}]})
    with pytest.raises(ValidationError):
        parse_transaction({"agent_id": "bad id!", "edits": [{"op": "delete", "path": "a"}]})
    with pytest.raises(ValidationError):
        parse_transaction({"base_seq": -1, "edits": [{"op": "delete", "path": "a"}]})
    with pytest.raises(LimitExceeded):
        parse_transaction({"edits": [{"op": "delete", "path": f"f{i}"} for i in range(51)]})
    with pytest.raises(LimitExceeded):
        parse_transaction({"edits": [{"op": "write", "path": "big.txt", "content": "x" * (300 * 1024)}]})
