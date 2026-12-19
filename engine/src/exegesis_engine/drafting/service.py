from __future__ import annotations

import difflib
import re
from collections.abc import Iterator
from itertools import accumulate

from exegesis_shared.contracts.generation_limits import validate_proposal_text_size

# Ceiling on the line visits one diff may spend in difflib's matcher. Wherever
# lines repeat, the matcher's cost grows with the product of the two line
# counts, so text shaped for it (a provider reply, an imported document) could
# hold the caller for minutes. Ordinary edits stay far below this figure; a pair
# that passes it gets one replacement hunk instead of matched hunks. The ceiling
# counts work, not seconds, so the same pair always yields the same diff.
_MATCH_WORK_BUDGET = 5_000_000
# Lines of context around each hunk, matched and replacement alike; three is
# what ``difflib.unified_diff`` uses by default.
_CONTEXT_LINES = 3


class _MatchBudgetExceeded(Exception):
    """Matching one pair of texts would pass ``_MATCH_WORK_BUDGET``."""


class _BudgetedMatcher(difflib.SequenceMatcher):
    """``SequenceMatcher`` that stops once its matching work passes a budget.

    ``find_longest_match`` visits, for every line of its range in ``a``, each
    indexed position of that line in ``b``. Those visits are charged before the
    search runs, so the work spent on a pair is bounded however its lines repeat.
    """

    def __init__(self, a: list[str], b: list[str], budget: int) -> None:
        super().__init__(None, a, b)
        positions = self.b2j
        self._visits = list(accumulate((len(positions.get(line, ())) + 1 for line in a), initial=0))
        self._remaining = budget

    def find_longest_match(
        self,
        alo: int = 0,
        ahi: int | None = None,
        blo: int = 0,
        bhi: int | None = None,
    ) -> difflib.Match:
        if ahi is None:
            ahi = len(self.a)
        if bhi is None:
            bhi = len(self.b)
        self._remaining -= self._visits[ahi] - self._visits[alo]
        if self._remaining < 0:
            raise _MatchBudgetExceeded
        return super().find_longest_match(alo, ahi, blo, bhi)


def _hunk_range(start: int, stop: int) -> str:
    """Format a half-open line range the way a unified diff hunk header does."""

    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start + 1 if length else start},{length}"


def propose_diff(original: str, proposed: str) -> str:
    """Return the unified diff from ``original`` to ``proposed``, or ``""``.

    Both texts are compared as the lines ``_normalized_lines`` gives, so an
    empty result means the two texts differ only in what it ignores.
    """

    validate_proposal_text_size(original, proposed)
    before = _normalized_lines(original)
    after = _normalized_lines(proposed)
    if before == after:
        return ""
    matcher = _BudgetedMatcher(before, after, _MATCH_WORK_BUDGET)
    try:
        matcher.get_matching_blocks()
    except _MatchBudgetExceeded:
        return "".join(_replacement_diff(before, after))
    return "".join(_matched_diff(matcher))


def has_changes(original: str, proposed: str) -> bool:
    """Report whether ``propose_diff`` would return a non-empty diff, without building it.

    A proposal that differs from its original only in what ``_normalized_lines``
    ignores (line-break style, trailing spaces and tabs, one leading U+FEFF per
    line, a missing final newline) has no changes.
    """

    return _normalized_lines(original) != _normalized_lines(proposed)


class DraftingService:
    """Object form of ``propose_diff`` for callers that are handed the diff service.

    It holds no state; every call goes to the module-level ``propose_diff``.
    """

    def propose_diff(self, original: str, proposed: str) -> str:
        return propose_diff(original, proposed)


def _matched_diff(matcher: _BudgetedMatcher) -> Iterator[str]:
    """Yield the unified diff of a matcher that has finished matching.

    This is what ``difflib.unified_diff`` yields for the same two line lists
    with ``fromfile="original"``, ``tofile="proposed"`` and three lines of
    context, taken from the matcher that already ran under the budget instead
    of a second one that would repeat the matching.
    """

    before, after = matcher.a, matcher.b
    started = False
    for group in matcher.get_grouped_opcodes(_CONTEXT_LINES):
        if not started:
            started = True
            yield "--- original\n"
            yield "+++ proposed\n"
        first, last = group[0], group[-1]
        yield f"@@ -{_hunk_range(first[1], last[2])} +{_hunk_range(first[3], last[4])} @@\n"
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in before[i1:i2]:
                    yield f" {line}"
                continue
            if tag in {"replace", "delete"}:
                for line in before[i1:i2]:
                    yield f"-{line}"
            if tag in {"replace", "insert"}:
                for line in after[j1:j2]:
                    yield f"+{line}"


def _replacement_diff(before: list[str], after: list[str]) -> Iterator[str]:
    """Yield one hunk replacing everything between the shared first and last lines.

    This is the diff for a pair whose matching would pass the work budget. It
    takes one pass over the lines, and applying it to the original still
    gives the proposed text.
    """

    shared = min(len(before), len(after))
    head = 0
    while head < shared and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < shared - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    start = max(head - _CONTEXT_LINES, 0)
    before_stop = len(before) - tail
    after_stop = len(after) - tail
    trailing = min(tail, _CONTEXT_LINES)
    yield "--- original\n"
    yield "+++ proposed\n"
    yield (
        f"@@ -{_hunk_range(start, before_stop + trailing)}"
        f" +{_hunk_range(start, after_stop + trailing)} @@\n"
    )
    for line in before[start:head]:
        yield f" {line}"
    for line in before[head:before_stop]:
        yield f"-{line}"
    for line in after[head:after_stop]:
        yield f"+{line}"
    for line in before[before_stop : before_stop + trailing]:
        yield f" {line}"


# Every line break the diff recognizes: CRLF, a lone CR or LF, U+2028, U+2029
# and U+0085 (NEL). The vertical tab, form feed and the file, group and record
# separators, which ``str.splitlines`` also breaks on, stay inside their line:
# ``unified_diff`` would otherwise run the next diff line onto the same output
# line, so an added line would read as part of the line before it.
_LINE_BREAK = re.compile("\r\n|[\r\n\u2028\u2029\u0085]")


def _normalized_lines(value: str) -> list[str]:
    """Split ``value`` into the newline-terminated lines the diff compares.

    Each line loses one leading U+FEFF and then its trailing spaces and tabs.
    The text after the last line break counts as a line only when something
    is left of it after that cleaning, so a missing final newline, or a final
    line of spaces with no newline after it, makes no difference.
    """

    parts = _LINE_BREAK.split(value)
    last = _clean_line(parts.pop())
    lines = [f"{_clean_line(part)}\n" for part in parts]
    if last:
        lines.append(f"{last}\n")
    return lines


def _clean_line(line: str) -> str:
    if line.startswith("\ufeff"):
        line = line[1:]
    return line.rstrip(" \t")
