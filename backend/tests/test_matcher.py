import pytest

from editledger.errors import EditRejected
from editledger.matcher import apply_edit

SOURCE = """def add(a, b):
    return a + b


def greet(name):
    message = "hello " + name
    print(message)
    return message
"""


def test_exact_match_replaces_once():
    new, m = apply_edit(SOURCE, "return a + b", "return b + a")
    assert m.strategy == "exact" and m.confidence == 1.0
    assert "return b + a" in new and "return a + b" not in new
    assert (m.line_start, m.line_end) == (2, 2)


def test_trailing_whitespace_drift_uses_whitespace_tier():
    content = "x = 1   \ny = 2\n"
    new, m = apply_edit(content, "x = 1\ny = 2", "x = 10\ny = 2")
    assert m.strategy == "whitespace"
    assert new == "x = 10\ny = 2\n"


def test_missing_indentation_is_reindented():
    new, m = apply_edit(SOURCE, 'message = "hello " + name\nprint(message)', 'message = f"hello {name}"\nprint(message)')
    assert m.strategy == "reindent"
    assert '    message = f"hello {name}"\n    print(message)\n' in new


def test_reindent_requires_consistent_offset():
    content = "if x:\n    a = 1\n        b = 2\n"
    # search has the same relative layout broken differently -> not a clean reindent
    with pytest.raises(EditRejected):
        apply_edit(content, "a = 1\nb = 2", "a = 3\nb = 4", max_tier="reindent")


def test_fuzzy_match_on_multiline_block_reports_actual_text():
    search = """def greet(name):
    message = "hi " + name
    print(message)
    return message"""
    new, m = apply_edit(SOURCE, search, search.replace("print(message)", "log(message)"))
    assert m.strategy == "fuzzy" and 0.88 <= m.confidence < 1
    assert "log(message)" in new
    assert '"hello " + name' in m.actual  # what the file really contained


def test_fuzzy_never_applies_to_short_identifier_search():
    with pytest.raises(EditRejected) as exc:
        apply_edit(SOURCE, "def greeet(name):", "def welcome(name):")
    assert exc.value.code == "NO_MATCH"
    assert exc.value.details["closest_match"]["line_start"] == 5  # helpful hint, but no edit


def test_ambiguous_exact_match_is_rejected_with_candidates():
    content = "a = 1\nb = 1\na = 1\n"
    with pytest.raises(EditRejected) as exc:
        apply_edit(content, "a = 1", "a = 2")
    assert exc.value.code == "AMBIGUOUS_MATCH"
    assert [c["line_start"] for c in exc.value.details["candidates"]] == [1, 3]


def test_occurrence_selects_one_match():
    new, _ = apply_edit("a = 1\nb = 1\na = 1\n", "a = 1", "a = 2", occurrence=2)
    assert new == "a = 1\nb = 1\na = 2\n"


def test_occurrence_out_of_range():
    with pytest.raises(EditRejected) as exc:
        apply_edit("a = 1\n", "a = 1", "a = 2", occurrence=3)
    assert exc.value.code == "OCCURRENCE_OUT_OF_RANGE"


def test_replace_all_requires_exact():
    new, m = apply_edit("x x x", "x", "y", replace_all=True)
    assert new == "y y y" and len(m.spans) == 3
    with pytest.raises(EditRejected):
        apply_edit("x  \n", "z", "y", replace_all=True)


def test_crlf_files_keep_crlf_line_endings():
    content = "a = 1\r\nb = 2\r\n"
    new, _ = apply_edit(content, "a = 1\nb = 2", "a = 1\nb = 3")
    assert new == "a = 1\r\nb = 3\r\n"


def test_strict_policy_disables_tolerant_tiers():
    with pytest.raises(EditRejected):
        apply_edit(SOURCE, 'message = "hello " + name\nprint(message)', "x", max_tier="exact")


def test_empty_search_rejected():
    with pytest.raises(EditRejected) as exc:
        apply_edit("abc", "   ", "x")
    assert exc.value.code == "EMPTY_SEARCH"


def test_deleting_lines_with_empty_replacement():
    new, _ = apply_edit("a\nb\nc\n", "  b", "")  # whitespace tier, whole line removed
    assert new == "a\nc\n"


def test_fuzzy_ambiguity_between_similar_blocks():
    block = "for item in items:\n    total += item.price\n    count += 1\n"
    content = f"def one():\n{block}\n\ndef two():\n{block.replace('price', 'cost')}"
    search = "for item in items:\n    total += item.amount\n    count += 1"
    # Both blocks clear the threshold (0.94 vs 0.89); neither is decisive, so refuse to guess.
    with pytest.raises(EditRejected) as exc:
        apply_edit(content, search, "pass")
    assert exc.value.code == "AMBIGUOUS_MATCH"
    assert len(exc.value.details["candidates"]) == 2


def _large_file():
    import random
    import string

    rng = random.Random(1)
    word = lambda: "".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 10)))  # noqa: E731
    return [
        f"def {word()}_{i}({word()}):\n    {word()} = {word()}.{word()}()\n    if {word()} > {i}:\n"
        f"        return {word()}({word()}, {i})\n    return None\n\n"
        for i in range(700)
    ]


def test_fuzzy_finds_drifted_block_deep_in_a_large_file():
    # Regression: a linear scan used to run out of its time budget before reaching
    # line ~2400 and reported a wrong "closest match". Best-first search finds it.
    funcs = _large_file()
    search = funcs[400].replace("return None", "return 0").replace("if ", "if not ")
    new, m = apply_edit("".join(funcs), search, "pass\n")
    assert m.strategy == "fuzzy" and (m.line_start, m.line_end) == (2401, 2405)


def test_window_bound_never_underestimates_similarity():
    # The pruning bound must be >= the exact ratio for every window, or matches could be skipped.
    from collections import Counter
    from difflib import SequenceMatcher

    lines = [ln.strip() for ln in "".join(_large_file()[:40]).splitlines()]
    needle = "\n".join(lines[50:55]).replace("return", "yield")
    need = Counter(needle.replace("\n", ""))
    for start in range(len(lines) - 5):
        window = "\n".join(lines[start : start + 5])
        common = sum((Counter(window.replace("\n", "")) & need).values()) + min(4, needle.count("\n"))
        bound = 2 * common / (len(window) + len(needle))
        assert bound + 1e-9 >= SequenceMatcher(None, window, needle, autojunk=False).ratio()
