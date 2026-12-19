from __future__ import annotations

import os
import re
from dataclasses import dataclass

from exegesis_engine.drafting.service import DraftingService
from exegesis_shared.contracts.generation_limits import MAX_GENERATED_TEXT_CHARS

MAX_DIFF_OUTPUT_CHARS = 20_000
MAX_DIFF_OUTPUT_CHARS_ENV = "EXEGESIS_DIFF_MAX_OUTPUT_CHARS"
IGNORE_TRAILING_WHITESPACE_ENV = "EXEGESIS_DIFF_IGNORE_TRAILING_WHITESPACE"
SUPPRESS_FILE_HEADERS_ENV = "EXEGESIS_DIFF_SUPPRESS_FILE_HEADERS"
INCLUDE_SUMMARY_ENV = "EXEGESIS_DIFF_INCLUDE_SUMMARY"
SUMMARY_ONLY_ENV = "EXEGESIS_DIFF_SUMMARY_ONLY"
INCLUDE_SUMMARY_DETAILS_ENV = "EXEGESIS_DIFF_INCLUDE_SUMMARY_DETAILS"
INCLUDE_OPTIONS_BANNER_ENV = "EXEGESIS_DIFF_INCLUDE_OPTIONS_BANNER"
TRUNCATION_STRATEGY_ENV = "EXEGESIS_DIFF_TRUNCATION_STRATEGY"
STRIP_ANSI_ENV = "EXEGESIS_DIFF_STRIP_ANSI"
CANONICALIZE_INLINE_WHITESPACE_ENV = "EXEGESIS_DIFF_CANONICALIZE_INLINE_WHITESPACE"
IGNORE_CASE_ENV = "EXEGESIS_DIFF_IGNORE_CASE"
IGNORE_EDGE_BLANK_LINES_ENV = "EXEGESIS_DIFF_IGNORE_EDGE_BLANK_LINES"
IGNORE_ALL_BLANK_LINES_ENV = "EXEGESIS_DIFF_IGNORE_ALL_BLANK_LINES"
IGNORE_WHITESPACE_ENV = "EXEGESIS_DIFF_IGNORE_WHITESPACE"
LARGE_PATCH_THRESHOLD_ENV = "EXEGESIS_DIFF_LARGE_PATCH_THRESHOLD"
MAX_INPUT_CHARS_ENV = "EXEGESIS_DIFF_MAX_INPUT_CHARS"
TRUNCATION_MARKER_ENV = "EXEGESIS_DIFF_TRUNCATION_MARKER"
ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")

_TRUNCATION_STRATEGIES = frozenset({"middle", "tail", "head", "none"})


@dataclass(frozen=True)
class _TextPairInput:
    """An original and a proposed text, both strings without null bytes."""

    original: str
    proposed: str

    def __post_init__(self) -> None:
        if not isinstance(self.original, str):
            raise TypeError("original must be a string")
        if not isinstance(self.proposed, str):
            raise TypeError("proposed must be a string")
        if "\x00" in self.original:
            raise ValueError("original cannot contain null bytes")
        if "\x00" in self.proposed:
            raise ValueError("proposed cannot contain null bytes")


@dataclass(frozen=True)
class DiffPreviewInput(_TextPairInput):
    pass


@dataclass(frozen=True)
class PatchApplyInput(_TextPairInput):
    pass


@dataclass(frozen=True)
class PatchRejectInput(_TextPairInput):
    pass


def _normalize_text(value: str) -> str:
    # Normalize newlines so diff output is stable across platforms.
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _env_enabled(name: str) -> bool:
    value = os.getenv(name)
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _positive_int_env(name: str, default: int) -> int:
    """Return the variable as a positive integer, or ``default`` when unset or invalid."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    if parsed <= 0:
        return default
    return parsed


def _truncation_strategy_env() -> str:
    raw = os.getenv(TRUNCATION_STRATEGY_ENV)
    if raw is None:
        return "middle"
    value = raw.strip().lower()
    return value if value in _TRUNCATION_STRATEGIES else "middle"


def _truncation_marker_env() -> str | None:
    custom = os.getenv(TRUNCATION_MARKER_ENV)
    if custom is None or not custom.strip():
        return None
    return custom.strip()


@dataclass(frozen=True)
class _DiffOptions:
    """Every EXEGESIS_DIFF_* option, read from the environment once per preview."""

    max_input_chars: int
    strip_ansi: bool
    canonicalize_inline_whitespace: bool
    ignore_case: bool
    ignore_edge_blank_lines: bool
    ignore_all_blank_lines: bool
    ignore_whitespace: bool
    ignore_trailing_whitespace: bool
    suppress_file_headers: bool
    include_options_banner: bool
    include_summary: bool
    include_summary_details: bool
    summary_only: bool
    max_output_chars: int
    truncation_strategy: str
    truncation_marker: str | None
    truncation_marker_label: str
    large_patch_threshold: int

    @classmethod
    def from_env(cls) -> _DiffOptions:
        return cls(
            max_input_chars=_positive_int_env(MAX_INPUT_CHARS_ENV, 0),
            strip_ansi=_env_enabled(STRIP_ANSI_ENV),
            canonicalize_inline_whitespace=_env_enabled(CANONICALIZE_INLINE_WHITESPACE_ENV),
            ignore_case=_env_enabled(IGNORE_CASE_ENV),
            ignore_edge_blank_lines=_env_enabled(IGNORE_EDGE_BLANK_LINES_ENV),
            ignore_all_blank_lines=_env_enabled(IGNORE_ALL_BLANK_LINES_ENV),
            ignore_whitespace=_env_enabled(IGNORE_WHITESPACE_ENV),
            ignore_trailing_whitespace=_env_enabled(IGNORE_TRAILING_WHITESPACE_ENV),
            suppress_file_headers=_env_enabled(SUPPRESS_FILE_HEADERS_ENV),
            include_options_banner=_env_enabled(INCLUDE_OPTIONS_BANNER_ENV),
            include_summary=_env_enabled(INCLUDE_SUMMARY_ENV),
            include_summary_details=_env_enabled(INCLUDE_SUMMARY_DETAILS_ENV),
            summary_only=_env_enabled(SUMMARY_ONLY_ENV),
            max_output_chars=_positive_int_env(MAX_DIFF_OUTPUT_CHARS_ENV, MAX_DIFF_OUTPUT_CHARS),
            truncation_strategy=_truncation_strategy_env(),
            truncation_marker=_truncation_marker_env(),
            truncation_marker_label=os.getenv(TRUNCATION_MARKER_ENV) or "default",
            large_patch_threshold=_positive_int_env(LARGE_PATCH_THRESHOLD_ENV, 0),
        )


def _normalize_trailing_whitespace(value: str) -> str:
    lines = value.splitlines(keepends=True)
    normalized: list[str] = []
    for line in lines:
        if line.endswith("\n"):
            normalized.append(line[:-1].rstrip(" \t") + "\n")
        else:
            normalized.append(line.rstrip(" \t"))
    return "".join(normalized)


def _strip_ansi(value: str) -> str:
    return ANSI_ESCAPE_RE.sub("", value)


def _canonicalize_inline_whitespace(value: str) -> str:
    lines = value.splitlines(keepends=True)
    normalized: list[str] = []
    for line in lines:
        newline = "\n" if line.endswith("\n") else ""
        body = line[:-1] if newline else line
        body = re.sub(r"[ \t]+", " ", body)
        normalized.append(body + newline)
    return "".join(normalized)


def _normalize_case(value: str) -> str:
    return value.casefold()


def _strip_edge_blank_lines(value: str) -> str:
    lines = value.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _strip_all_blank_lines(value: str) -> str:
    lines = [line for line in value.splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _strip_all_whitespace(value: str) -> str:
    lines = value.splitlines(keepends=True)
    normalized: list[str] = []
    for line in lines:
        newline = "\n" if line.endswith("\n") else ""
        body = line[:-1] if newline else line
        body = re.sub(r"[ \t\r]+", "", body)
        normalized.append(body + newline)
    return "".join(normalized)


def _normalize_for_diff(value: str, options: _DiffOptions) -> str:
    """Apply the enabled input normalizations in their fixed order.

    Order: strip ANSI escapes, canonicalize inline whitespace, ignore case,
    drop leading and trailing blank lines, drop all blank lines, remove all
    whitespace, then strip trailing whitespace.
    """
    if options.strip_ansi:
        value = _strip_ansi(value)
    if options.canonicalize_inline_whitespace:
        value = _canonicalize_inline_whitespace(value)
    if options.ignore_case:
        value = _normalize_case(value)
    if options.ignore_edge_blank_lines:
        value = _strip_edge_blank_lines(value)
    if options.ignore_all_blank_lines:
        value = _strip_all_blank_lines(value)
    if options.ignore_whitespace:
        value = _strip_all_whitespace(value)
    if options.ignore_trailing_whitespace:
        value = _normalize_trailing_whitespace(value)
    return value


def _suppress_file_headers(diff: str) -> str:
    lines = diff.splitlines(keepends=True)
    if len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ "):
        return "".join(lines[2:])
    return diff


def _count_changes(diff: str) -> tuple[int, int, int]:
    """Return (added, removed, hunks) for a unified diff, ignoring its file headers."""
    added = 0
    removed = 0
    hunks = 0
    for line in _suppress_file_headers(diff).splitlines():
        if line.startswith("@@ "):
            hunks += 1
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed, hunks


def _summarize_diff(diff: str, *, include_details: bool) -> str:
    added, removed, hunks = _count_changes(diff)
    summary = f"Diff summary: +{added} -{removed} (hunks: {hunks})"
    if include_details:
        changed = added + removed
        net = added - removed
        summary = f"{summary} [changed: {changed}, net: {net:+d}]"
    return summary


def _options_banner(options: _DiffOptions) -> str:
    return (
        "Diff options: "
        f"ignore_trailing_whitespace={str(options.ignore_trailing_whitespace).lower()}, "
        f"ignore_whitespace={str(options.ignore_whitespace).lower()}, "
        f"suppress_file_headers={str(options.suppress_file_headers).lower()}, "
        f"strip_ansi={str(options.strip_ansi).lower()}, "
        f"canonicalize_inline_whitespace={str(options.canonicalize_inline_whitespace).lower()}, "
        f"ignore_case={str(options.ignore_case).lower()}, "
        f"ignore_edge_blank_lines={str(options.ignore_edge_blank_lines).lower()}, "
        f"ignore_all_blank_lines={str(options.ignore_all_blank_lines).lower()}, "
        f"max_output_chars={options.max_output_chars}, "
        f"truncation_strategy={options.truncation_strategy}, "
        f"truncation_marker={options.truncation_marker_label}, "
        f"large_patch_threshold={options.large_patch_threshold}, "
        f"max_input_chars={options.max_input_chars}"
    )


def _truncation_marker(omitted: int, custom: str | None) -> str:
    if custom is not None:
        if "{omitted}" in custom:
            try:
                return custom.format(omitted=omitted)
            except (ValueError, KeyError, IndexError, AttributeError, TypeError):
                # A malformed template falls back to its literal text.
                pass
        return custom
    return f"... diff truncated ({omitted} characters omitted) ..."


def _truncate_diff(diff: str, max_chars: int, *, strategy: str, marker: str | None) -> str:
    if strategy == "none":
        return diff
    if strategy == "tail":
        omitted = len(diff) - max_chars
        return f"{diff[:max_chars]}\n{_truncation_marker(omitted, marker)}"
    elif strategy == "head":
        omitted = len(diff) - max_chars
        return f"{_truncation_marker(omitted, marker)}\n{diff[-max_chars:]}"

    head_chars = max_chars // 2
    tail_chars = max_chars - head_chars
    omitted = len(diff) - (head_chars + tail_chars)
    return (
        f"{diff[:head_chars]}"
        f"{_truncation_marker(omitted, marker)}"
        f"{diff[-tail_chars:]}"
    )


def run_patch_apply(payload: PatchApplyInput) -> str:
    """Accept the proposed changes; delegate actual write to the caller."""
    return _normalize_text(payload.proposed)


def run_patch_reject(payload: PatchRejectInput) -> str:
    """Decline the proposed changes; retain original text."""
    return _normalize_text(payload.original)


def run_diff_preview(payload: DiffPreviewInput) -> str:
    """Return a unified diff preview shaped by the EXEGESIS_DIFF_* options.

    The options are read once.  Inputs longer than the input limit are refused;
    the rest are normalized in the order documented on ``_normalize_for_diff``.
    The diff is then optionally stripped of its file headers, reduced to a
    summary (summary-only wins over everything below), truncated to the output
    limit, followed by a summary, preceded by an options banner, and finally
    followed by a large-patch warning.
    """
    options = _DiffOptions.from_env()
    if max(len(payload.original), len(payload.proposed)) > MAX_GENERATED_TEXT_CHARS:
        return f"Error: each diff input must be at most {MAX_GENERATED_TEXT_CHARS:,} characters."

    original = _normalize_text(payload.original)
    proposed = _normalize_text(payload.proposed)

    max_in_chars = options.max_input_chars
    if max_in_chars > 0:
        if len(original) > max_in_chars or len(proposed) > max_in_chars:
            return f"Error: input length ({len(original)} or {len(proposed)}) exceeds maximum allowed limit ({max_in_chars} characters)."

    original = _normalize_for_diff(original, options)
    proposed = _normalize_for_diff(proposed, options)

    if not original and not proposed:
        return "No diff: both inputs are empty."

    if original == proposed:
        return "No diff: inputs are identical after normalization."

    drafting = DraftingService()
    diff = drafting.propose_diff(original, proposed)
    summary_source = diff
    if options.suppress_file_headers:
        diff = _suppress_file_headers(diff)
    if not diff:
        return "No diff: inputs are identical."
    max_chars = options.max_output_chars
    banner = ""
    if options.include_options_banner:
        banner = _options_banner(options) + "\n\n"
    added, removed, _hunks = _count_changes(summary_source)
    total_changes = added + removed
    threshold = options.large_patch_threshold
    warning = ""
    if threshold > 0 and total_changes > threshold:
        warning = f"\nWarning: large patch detected ({total_changes} changes exceed threshold of {threshold})"

    if options.summary_only:
        summary = _summarize_diff(summary_source, include_details=options.include_summary_details)
        return f"{banner}{summary}{warning}"

    output = diff
    if len(diff) > max_chars:
        output = _truncate_diff(
            diff,
            max_chars,
            strategy=options.truncation_strategy,
            marker=options.truncation_marker,
        )

    if options.include_summary:
        summary = _summarize_diff(summary_source, include_details=options.include_summary_details)
        res = f"{banner}{output}\n\n{summary}"
    else:
        res = f"{banner}{output}"

    if warning:
        res = f"{res}{warning}"
    return res
