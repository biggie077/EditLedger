"""Locate an agent's search block inside a file and apply its replacement.

LLM coding agents describe edits as "find this text, replace it with that text".
In practice the search text is often slightly wrong: trailing whitespace differs,
the block was copied without its indentation, a comment was paraphrased, or the
file uses CRLF line endings. A strict str.replace() fails on all of these; a naive
fuzzy match silently edits the wrong place.

The matcher tries progressively more tolerant tiers and stops at the first tier
that finds a match. Every tier refuses to guess when more than one location
matches equally well (AMBIGUOUS_MATCH), because a wrong edit is worse than a
rejected one: a rejection comes back to the agent with candidate line numbers
and it can retry with more context.

    exact       byte-for-byte substring match (after line-ending normalisation)
    whitespace  line-by-line match ignoring trailing whitespace
    reindent    line-by-line match ignoring indentation, if the indentation
                offset is consistent; the replacement is re-indented to fit
    fuzzy       similarity over line windows (difflib), above a threshold and
                clearly better than the next non-overlapping candidate; only for
                search blocks of 3+ non-blank lines, where surrounding context
                (not one identifier) dominates the similarity score
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from .errors import EditRejected

TIERS = ("exact", "whitespace", "reindent", "fuzzy")
TIER_CONFIDENCE = {"exact": 1.0, "whitespace": 0.99, "reindent": 0.97}

FUZZY_THRESHOLD = 0.88  # minimum similarity to accept a fuzzy match
FUZZY_MARGIN = 0.04  # best must beat the next non-overlapping window by this much
FUZZY_DECISIVE = 0.95  # ...and if a rival also clears the threshold, best must be near-exact
FUZZY_HINT_FLOOR = 0.55  # below this we don't even report a "closest match" hint
FUZZY_MIN_SEARCH_LINES = 3  # short anchors are identifiers; a near-miss there is a different symbol
FUZZY_MAX_FILE_LINES = 5000
FUZZY_MAX_SEARCH_LINES = 150
FUZZY_TIME_BUDGET_S = 0.25
MAX_CANDIDATES_REPORTED = 8


@dataclass
class Span:
    start: int  # character offsets into the file content
    end: int
    replacement: str
    line_start: int  # 1-based, inclusive
    line_end: int


@dataclass
class MatchResult:
    strategy: str
    confidence: float
    spans: list[Span]
    actual: str | None = None  # what the file really contained, when it differed from the search text

    @property
    def line_start(self) -> int:
        return self.spans[0].line_start

    @property
    def line_end(self) -> int:
        return self.spans[-1].line_end


def apply_edit(
    content: str,
    search: str,
    replace: str,
    *,
    occurrence: int | None = None,
    replace_all: bool = False,
    max_tier: str = "fuzzy",
) -> tuple[str, MatchResult]:
    """Return (new_content, match) or raise EditRejected."""
    match = find_match(content, search, replace, occurrence=occurrence, replace_all=replace_all, max_tier=max_tier)
    new_content = content
    for span in sorted(match.spans, key=lambda s: s.start, reverse=True):
        new_content = new_content[: span.start] + span.replacement + new_content[span.end :]
    return new_content, match


def find_match(
    content: str,
    search: str,
    replace: str,
    *,
    occurrence: int | None = None,
    replace_all: bool = False,
    max_tier: str = "fuzzy",
) -> MatchResult:
    if max_tier not in TIERS:
        raise ValueError(f"unknown tier {max_tier!r}")
    if not search.strip():
        raise EditRejected("EMPTY_SEARCH", "search text is empty; use a 'write' or 'create' edit to set whole-file content")

    eol = "\r\n" if "\r\n" in content else "\n"
    search = _to_eol(search, eol)
    replace = _to_eol(replace, eol)
    allowed = TIERS[: TIERS.index(max_tier) + 1]

    exact = _exact(content, search, replace, occurrence, replace_all)
    if exact:
        return exact
    if replace_all:
        # Bulk replacement is only safe when we know exactly what we're replacing.
        raise EditRejected("NO_MATCH", "replace_all requires an exact match and the search text was not found")

    lines = content.splitlines(keepends=True)
    offsets = _line_offsets(lines)
    search_lines = _trim_blank_lines(search.split(eol))
    replace_lines = replace.strip("\r\n").split(eol) if replace.strip("\r\n") else []

    if "whitespace" in allowed:
        found = _whitespace(lines, offsets, search_lines, replace_lines, eol, occurrence)
        if found:
            return found
    if "reindent" in allowed:
        found = _reindent(lines, offsets, search_lines, replace_lines, eol, occurrence)
        if found:
            return found

    hint = None
    if "fuzzy" in allowed and occurrence is None:
        found, hint = _fuzzy(lines, offsets, search_lines, replace_lines, eol)
        if found:
            return found

    details: dict = {"tiers_tried": list(allowed)}
    if hint:
        details["closest_match"] = hint
    message = "search text not found in file"
    if hint:
        message += f" (closest region: lines {hint['line_start']}-{hint['line_end']}, similarity {hint['similarity']:.2f})"
    raise EditRejected("NO_MATCH", message, details)


# --------------------------------------------------------------------------- tiers


def _exact(content: str, search: str, replace: str, occurrence: int | None, replace_all: bool) -> MatchResult | None:
    positions = []
    i = content.find(search)
    while i != -1:
        positions.append(i)
        i = content.find(search, i + len(search))
    if not positions:
        return None

    def span_at(pos: int) -> Span:
        first = content.count("\n", 0, pos) + 1
        last = first + search.count("\n") - (1 if search.endswith("\n") else 0)
        return Span(pos, pos + len(search), replace, first, max(first, last))

    if replace_all:
        return MatchResult("exact", 1.0, [span_at(p) for p in positions])
    chosen = _choose(positions, occurrence, lambda p: content.count("\n", 0, p) + 1, "exact")
    return MatchResult("exact", 1.0, [span_at(chosen)])


def _whitespace(lines, offsets, search_lines, replace_lines, eol, occurrence) -> MatchResult | None:
    target = [s.rstrip() for s in search_lines]
    keys = [ln.rstrip("\r\n").rstrip() for ln in lines]
    starts = _window_matches(keys, target)
    if not starts:
        return None
    start = _choose(starts, occurrence, lambda s: s + 1, "whitespace")
    return _line_result("whitespace", lines, offsets, start, len(target), replace_lines, eol, indent_delta=0)


def _reindent(lines, offsets, search_lines, replace_lines, eol, occurrence) -> MatchResult | None:
    target = [s.strip() for s in search_lines]
    keys = [ln.strip() for ln in lines]
    candidates = []
    for start in _window_matches(keys, target):
        delta = _consistent_indent_delta(lines[start : start + len(target)], search_lines)
        if delta is not None:
            candidates.append((start, delta))
    if not candidates:
        return None
    start = _choose([c[0] for c in candidates], occurrence, lambda s: s + 1, "reindent")
    delta = dict(candidates)[start]
    return _line_result("reindent", lines, offsets, start, len(target), replace_lines, eol, indent_delta=delta)


def _fuzzy(lines, offsets, search_lines, replace_lines, eol) -> tuple[MatchResult | None, dict | None]:
    n = len(search_lines)
    if len(lines) > FUZZY_MAX_FILE_LINES or n > FUZZY_MAX_SEARCH_LINES or not lines:
        return None, None
    too_short = sum(1 for s in search_lines if s.strip()) < FUZZY_MIN_SEARCH_LINES

    stripped = [ln.strip() for ln in lines]
    needle = "\n".join(s.strip() for s in search_lines)
    matcher = SequenceMatcher(None, autojunk=False)
    matcher.set_seq2(needle)
    deadline = time.monotonic() + FUZZY_TIME_BUDGET_S

    scored: list[tuple[float, int, int]] = []  # (ratio, start, size)
    best_so_far = 0.0
    complete = True
    need = Counter(needle.replace("\n", ""))
    need_newlines = needle.count("\n")

    bounds: list[tuple[float, int, int]] = []
    for size in sorted({max(1, n - 1), n, n + 1}):
        if size > len(lines):
            continue
        # Sliding multiset of the window's characters. `common` is the size of the
        # multiset intersection with the needle, which bounds the number of matching
        # characters, so 2*common/total is an upper bound on SequenceMatcher.ratio()
        # (the same bound quick_ratio() computes, maintained in O(line length) per step).
        have: Counter = Counter()
        common = chars = 0
        for start in range(len(lines) - size + 1):
            entering = stripped[start + size - 1 : start + size] if start else stripped[:size]
            leaving = stripped[start - 1] if start else ""
            for ch in leaving:
                have[ch] -= 1
                chars -= 1
                if have[ch] < need[ch]:
                    common -= 1
            for line in entering:
                for ch in line:
                    if have[ch] < need[ch]:
                        common += 1
                    have[ch] += 1
                    chars += 1
            newlines = size - 1
            bound = 2 * (common + min(newlines, need_newlines)) / (chars + newlines + len(needle))
            if bound >= FUZZY_HINT_FLOOR:
                bounds.append((bound, start, size))

    # Best-first branch and bound: evaluate windows in order of their upper bound. The
    # real match is usually found first, which lifts the cut-off to the threshold; once
    # the next bound falls below max(floor, min(best, threshold)) no remaining window can
    # be the best match or a rival above the threshold, so the scan is complete.
    bounds.sort(reverse=True)
    for bound, start, size in bounds:
        if bound < max(FUZZY_HINT_FLOOR, min(best_so_far, FUZZY_THRESHOLD)):
            break
        if time.monotonic() > deadline:
            complete = False  # bounded work: a pathological file can't stall the API
            break
        matcher.set_seq1("\n".join(stripped[start : start + size]))
        ratio = matcher.ratio()
        best_so_far = max(best_so_far, ratio)
        scored.append((ratio, start, size))
    if not scored:
        return None, None

    # Prefer higher similarity, then windows whose size equals the search block.
    scored.sort(key=lambda c: (c[0], c[2] == n), reverse=True)
    best_ratio, best_start, best_size = scored[0]
    hint = {
        "line_start": best_start + 1,
        "line_end": best_start + best_size,
        "similarity": round(best_ratio, 3),
        "text": "".join(lines[best_start : best_start + best_size])[:1500],
        "scan_complete": complete,
    }
    if best_ratio < FUZZY_THRESHOLD or too_short or not complete:
        # Short searches still get a "closest match" hint, but are never applied fuzzily.
        # Neither is an incomplete scan: an unscanned region could hold a rival match.
        return None, hint

    best_end = best_start + best_size
    rivals = [c for c in scored[1:] if c[1] >= best_end or c[1] + c[2] <= best_start]
    contested = rivals and rivals[0][0] >= FUZZY_THRESHOLD
    if contested and (best_ratio - rivals[0][0] < FUZZY_MARGIN or best_ratio < FUZZY_DECISIVE):
        raise EditRejected(
            "AMBIGUOUS_MATCH",
            "search text is similar to several regions; include more surrounding context",
            {
                "strategy": "fuzzy",
                "candidates": [
                    {"line_start": s + 1, "line_end": s + z, "similarity": round(r, 3)}
                    for r, s, z in [scored[0], rivals[0]]
                ],
            },
        )

    window = lines[best_start:best_end]
    delta = _first_indent_delta(window, search_lines)
    result = _line_result("fuzzy", lines, offsets, best_start, best_size, replace_lines, eol, indent_delta=delta)
    result.confidence = round(best_ratio, 3)
    result.actual = "".join(window)
    return result, hint


# --------------------------------------------------------------------------- helpers


def _choose(candidates: list[int], occurrence: int | None, line_of, strategy: str) -> int:
    if occurrence is not None:
        if occurrence < 1 or occurrence > len(candidates):
            raise EditRejected(
                "OCCURRENCE_OUT_OF_RANGE",
                f"occurrence {occurrence} requested but the search text matches {len(candidates)} time(s)",
                {"matches": len(candidates)},
            )
        return candidates[occurrence - 1]
    if len(candidates) > 1:
        raise EditRejected(
            "AMBIGUOUS_MATCH",
            f"search text matches {len(candidates)} locations; add surrounding context or set 'occurrence'",
            {
                "strategy": strategy,
                "candidates": [{"line_start": line_of(c)} for c in candidates[:MAX_CANDIDATES_REPORTED]],
                "matches": len(candidates),
            },
        )
    return candidates[0]


def _window_matches(keys: list[str], target: list[str]) -> list[int]:
    n = len(target)
    if n == 0 or n > len(keys):
        return []
    first = target[0]
    return [i for i in range(len(keys) - n + 1) if keys[i] == first and keys[i : i + n] == target]


def _line_result(strategy, lines, offsets, start, size, replace_lines, eol, indent_delta) -> MatchResult:
    window = lines[start : start + size]
    use_tabs = any(ln.startswith("\t") for ln in window)
    new_lines = [_shift_indent(ln, indent_delta, use_tabs) for ln in replace_lines]
    replacement = eol.join(new_lines)
    last_line = window[-1]
    if new_lines and (last_line.endswith("\n")):
        replacement += eol
    span = Span(offsets[start], offsets[start + size], replacement, start + 1, start + size)
    actual = "".join(window)
    return MatchResult(strategy, TIER_CONFIDENCE.get(strategy, 0.0), [span], actual=actual)


def _indent_width(line: str) -> int:
    indent = line[: len(line) - len(line.lstrip(" \t"))]
    return len(indent.expandtabs(4))


def _consistent_indent_delta(window: list[str], search_lines: list[str]) -> int | None:
    delta = None
    for actual, expected in zip(window, search_lines):
        if not actual.strip():
            continue
        d = _indent_width(actual) - _indent_width(expected)
        if delta is None:
            delta = d
        elif d != delta:
            return None
    return delta or 0


def _first_indent_delta(window: list[str], search_lines: list[str]) -> int:
    actual = next((ln for ln in window if ln.strip()), None)
    expected = next((ln for ln in search_lines if ln.strip()), None)
    if actual is None or expected is None:
        return 0
    return _indent_width(actual) - _indent_width(expected)


def _shift_indent(line: str, delta: int, use_tabs: bool) -> str:
    if delta == 0 or not line.strip():
        return line
    body = line.lstrip(" \t")
    width = max(0, _indent_width(line) + delta)
    indent = ("\t" * (width // 4) + " " * (width % 4)) if use_tabs else " " * width
    return indent + body


def _trim_blank_lines(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _line_offsets(lines: list[str]) -> list[int]:
    offsets = [0]
    for ln in lines:
        offsets.append(offsets[-1] + len(ln))
    return offsets


def _to_eol(text: str, eol: str) -> str:
    text = text.replace("\r\n", "\n")
    return text.replace("\n", eol) if eol != "\n" else text
