"""Recovery-safe JSON value normalization shared by the persisted stores.

Value contract
--------------
``_safe_json_value`` turns an arbitrary in-memory value into a snapshot the
standard JSON encoder accepts, preserving shape where it can:

* ``None``, ``bool``, ``str`` and ``int`` pass through; ``UserString`` becomes
  its ``str``; finite floats pass through and non-finite floats become their
  ``repr`` string. An ``int`` too long for decimal conversion becomes
  ``{"type": ..., "hex": ...}``.
* ``bytes``/``bytearray``/``memoryview`` become ``{"type": ..., "hex": ...}``;
  ``os.PathLike`` values become their ``os.fspath`` string.
* Mappings become plain ``dict`` objects with string keys; distinct keys that
  stringify alike are kept apart with ``#duplicate-N`` suffixes rather than
  collapsed.
* Sets become lists in a deterministic order; other iterables become lists.
  A one-shot iterator is consumed once and its items are reused if the same
  iterator appears again within the same payload. A one-shot iterator, or an
  iterable without a length, longer than ``_MAX_LAZY_ITERABLE_ITEMS`` becomes a
  fixed marker string instead of being read without bound; sized containers
  are written in full.
* Reference cycles and anything else become a ``repr`` marker string.
* A container nested deeper than ``_MAX_JSON_NESTING_DEPTH`` becomes a fixed
  marker string instead of being descended.

Normalizing a non-plain object may call its own ``items``/``__iter__``/
``__repr__`` methods and will consume one-shot iterators; apart from the
nesting and lazy-iterable bounds the helpers impose no size bound. This module
is serialization only: it is **not** a secret redactor, and the audit
redaction/export boundary remains a separate contract.

``_payload_as_plain_dict``, ``_payload_has_non_plain_json_shapes``,
``_has_non_finite_float`` and ``_mapping_wrapper_exposes_non_plain_json_shape``
classify payloads against that same contract; the vault uses them to decide
when an in-memory mapping wrapper diverges from its canonical on-disk form. Only the standard library is imported here, so a store
can depend on it without depending on another store.
"""

from __future__ import annotations

from collections import OrderedDict, UserString
from collections.abc import Iterable as AbstractIterable
from collections.abc import Iterator
from collections.abc import Mapping as AbstractMapping
from collections.abc import Set as AbstractSet
from collections.abc import Sized
from contextlib import contextmanager
import itertools
import json
import math
import os
from typing import TYPE_CHECKING

# Bound on the per-call cache of one-shot iterator snapshots kept while one
# payload is normalized.
_ONE_SHOT_SNAPSHOT_CACHE_LIMIT = 1024


def _as_plain_str(value: str) -> str:
    """Return *value* as an exact ``str``, copying a ``str`` subclass.

    ``"".join([value])`` always builds a new plain ``str`` from the text, so
    a subclass's overridden methods (``strip``, ``__eq__``, ``__hash__``) can
    no longer influence the checks or the stored value that follow.
    """

    return "".join([value])


def _is_one_shot_iterator(raw_values: object) -> bool:
    """Return ``True`` when *raw_values* is a one-shot iterator."""

    if not hasattr(raw_values, "__next__"):
        return False
    try:
        return iter(raw_values) is raw_values
    except TypeError:
        return False


def _safe_repr(value: object) -> str:
    """Return ``repr(value)`` without letting a bad ``__repr__`` break recovery."""

    try:
        rendered = repr(value)
    except Exception:
        return f"<{type(value).__name__}>"
    return rendered if isinstance(rendered, str) else f"<{type(value).__name__}>"


def _safe_json_key(value: object) -> str:
    """Return a stable string key for JSON object snapshots."""

    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else _safe_repr(value)
    return _safe_repr(value)


def _safe_json_mapping_key(value: object, seen_keys: dict[str, int], used_keys: set[str]) -> str:
    """Return a JSON key without collapsing distinct malformed payload keys."""

    key = _safe_json_key(value)
    duplicate_count = seen_keys.get(key, 0)
    seen_keys[key] = duplicate_count + 1
    safe_key = key if duplicate_count == 0 else f"{key}#duplicate-{duplicate_count + 1}"
    while safe_key in used_keys:
        duplicate_count += 1
        safe_key = f"{key}#duplicate-{duplicate_count + 1}"
    used_keys.add(safe_key)
    return safe_key


# Containers nested deeper than this are not descended. ``json.loads`` returns
# lists thousands of levels deep, while these helpers, and the pure-Python
# encoder that ``json.dumps(indent=...)`` uses, spend one or two interpreter
# frames per level against the recursion limit.
_MAX_JSON_NESTING_DEPTH = 200


def _nesting_limit_marker(value: object) -> str:
    return f"<{type(value).__name__} nested deeper than {_MAX_JSON_NESTING_DEPTH} levels>"


def _int_exceeds_decimal_limit(value: int) -> bool:
    """Return ``True`` when the JSON encoder cannot write *value* in decimal.

    Beyond ``sys.get_int_max_str_digits()`` decimal conversion raises
    ``ValueError``; hexadecimal conversion has no such limit.
    """

    try:
        int.__repr__(value)
    except ValueError:
        return True
    return False


# A one-shot iterator, or an iterable without a length, is read at most this
# many items deep; a longer one is treated as malformed instead of being read
# without bound.
_MAX_LAZY_ITERABLE_ITEMS = 100_000


def _bounded_lazy_items(values: AbstractIterable[object]) -> list[object] | None:
    """Return the items of *values*, or ``None`` when it yields too many."""

    items = list(itertools.islice(values, _MAX_LAZY_ITERABLE_ITEMS + 1))
    return None if len(items) > _MAX_LAZY_ITERABLE_ITEMS else items


def _lazy_iterable_limit_marker(value: object) -> str:
    return f"<{type(value).__name__} longer than {_MAX_LAZY_ITERABLE_ITEMS} items>"


@contextmanager
def _visiting(seen: set[int], value: object) -> Iterator[bool]:
    """Mark *value* as on the current descent path for the ``with`` block.

    Yields ``False``, and marks nothing, when *value* is already on the path (a
    reference cycle); otherwise yields ``True`` and unmarks *value* on exit.
    """

    value_id = id(value)
    if value_id in seen:
        yield False
        return
    seen.add(value_id)
    try:
        yield True
    finally:
        seen.discard(value_id)


if TYPE_CHECKING:
    _OneShotSnapshots = OrderedDict[int, tuple[object, list[object] | None]]

_NOT_A_SCALAR = object()


def _safe_json_value(
    value: object,
    _seen: set[int] | None = None,
    _one_shot_snapshots: _OneShotSnapshots | None = None,
    _depth: int = 0,
) -> object:
    """Return a JSON-serializable snapshot of *value*.

    Corrupt-artifact writers should never drop an artifact just because the
    malformed payload contains a value that the standard JSON encoder cannot
    handle. Preserve the shape as much as possible: mappings become ``dict``s
    with string keys, sets (sorted) and other iterables become lists, byte
    buffers become ``{"type": ..., "hex": ...}``, and ``os.PathLike`` values
    become their path string. Containers nested deeper than
    ``_MAX_JSON_NESTING_DEPTH`` and lazy iterables longer than
    ``_MAX_LAZY_ITERABLE_ITEMS`` become fixed marker strings, and an ``int``
    too long for decimal conversion becomes ``{"type": ..., "hex": ...}``.

    Anything else -- a non-finite float, an unsupported object, a reference
    cycle, or a container whose iteration raises -- falls back to
    ``repr(value)``. That text is not guaranteed stable: for an object without
    its own ``__repr__`` it includes a memory address.
    """

    scalar = _safe_json_scalar(value)
    if scalar is not _NOT_A_SCALAR:
        return scalar
    if not isinstance(value, (AbstractIterable, AbstractMapping)):
        return _safe_repr(value)
    if _depth >= _MAX_JSON_NESTING_DEPTH:
        return _nesting_limit_marker(value)
    if _seen is None:
        _seen = set()
    if _one_shot_snapshots is None:
        _one_shot_snapshots = OrderedDict()
    if isinstance(value, AbstractMapping):
        return _safe_json_mapping(value, _seen, _one_shot_snapshots, _depth)
    if isinstance(value, AbstractSet):
        return _safe_json_set(value, _seen, _one_shot_snapshots, _depth)
    return _safe_json_iterable(value, _seen, _one_shot_snapshots, _depth)


def _safe_json_scalar(value: object) -> object:
    """Return the JSON form of a scalar *value*, or ``_NOT_A_SCALAR``."""

    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, UserString):
        return str(value)
    if isinstance(value, int):
        if _int_exceeds_decimal_limit(value):
            return {"type": type(value).__name__, "hex": format(value, "x")}
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _safe_repr(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            raw_bytes = bytes(value)
        except Exception:
            return _safe_repr(value)
        return {"type": type(value).__name__, "hex": raw_bytes.hex()}
    if isinstance(value, os.PathLike):
        try:
            path = os.fspath(value)
        except Exception:
            return _safe_repr(value)
        return path if isinstance(path, str) else _safe_repr(path)
    return _NOT_A_SCALAR


def _safe_json_mapping(
    value: AbstractMapping[object, object],
    seen: set[int],
    one_shot_snapshots: _OneShotSnapshots,
    depth: int,
) -> object:
    with _visiting(seen, value) as entered:
        if not entered:
            return _safe_repr(value)
        try:
            items = value.items() if isinstance(value, dict) else dict(value).items()
            safe_mapping: dict[object, object] = {}
            seen_keys: dict[str, int] = {}
            used_keys: set[str] = set()
            for key, item in items:
                safe_key = _safe_json_mapping_key(key, seen_keys, used_keys)
                safe_mapping[safe_key] = _safe_json_value(item, seen, one_shot_snapshots, depth + 1)
            return safe_mapping
        except Exception:
            return _safe_repr(value)


def _sorted_set_items(value: AbstractSet[object]) -> list[object] | None:
    """Return the items of *value* in a deterministic order, or ``None``."""

    def sort_key(item: object) -> tuple[str, str]:
        return (type(item).__name__, _safe_repr(item))

    try:
        return sorted(value, key=sort_key)
    except Exception:
        try:
            items = list(value)
            items.sort(key=sort_key)
            return items
        except Exception:
            return None


def _safe_json_set(
    value: AbstractSet[object],
    seen: set[int],
    one_shot_snapshots: _OneShotSnapshots,
    depth: int,
) -> object:
    with _visiting(seen, value) as entered:
        if not entered:
            return _safe_repr(value)
        ordered_values = _sorted_set_items(value)
        if ordered_values is None:
            return _safe_repr(value)
        return [_safe_json_value(item, seen, one_shot_snapshots, depth + 1) for item in ordered_values]


def _one_shot_items(value: object, one_shot_snapshots: _OneShotSnapshots) -> list[object] | None:
    """Read a one-shot iterator once per call, reusing the read if it reappears."""

    value_id = id(value)
    cached_entry = one_shot_snapshots.get(value_id)
    if cached_entry is not None and cached_entry[0] is value:
        one_shot_snapshots.move_to_end(value_id)
        return cached_entry[1]
    items = _bounded_lazy_items(value)  # type: ignore[arg-type]
    one_shot_snapshots[value_id] = (value, items)
    one_shot_snapshots.move_to_end(value_id)
    if len(one_shot_snapshots) > _ONE_SHOT_SNAPSHOT_CACHE_LIMIT:
        one_shot_snapshots.popitem(last=False)
    return items


def _safe_json_iterable(
    value: AbstractIterable[object],
    seen: set[int],
    one_shot_snapshots: _OneShotSnapshots,
    depth: int,
) -> object:
    with _visiting(seen, value) as entered:
        if not entered:
            return _safe_repr(value)
        try:
            if _is_one_shot_iterator(value):
                items = _one_shot_items(value, one_shot_snapshots)
            elif isinstance(value, Sized):
                items = list(value)
            else:
                items = _bounded_lazy_items(value)
            if items is None:
                return _lazy_iterable_limit_marker(value)
            return [_safe_json_value(item, seen, one_shot_snapshots, depth + 1) for item in items]
        except Exception:
            return _safe_repr(value)


def _canonical_json_dumps(payload: object) -> str:
    """Serialize state through the recovery-safe JSON normalizer."""

    return json.dumps(_safe_json_value(payload), allow_nan=False, indent=2, sort_keys=True) + "\n"


def _has_non_finite_float(value: object, _seen: set[int] | None = None, _depth: int = 0) -> bool:
    """Detect non-finite floats, one-shot iterators and excessive nesting.

    ``True`` means *value* contains a non-finite float (in a value or a
    mapping key), contains a one-shot iterator (reported without reading it, so
    the probe never drains it; an empty generator also gives ``True``), or nests
    containers deeper than ``_MAX_JSON_NESTING_DEPTH``. A container whose
    iteration raises is reported as ``False`` for that container, and a
    reference cycle is not followed.

    Integers return ``False`` here, including those too large for decimal
    conversion that :func:`_safe_json_value` would encode as hexadecimal.
    """

    if isinstance(value, float):
        return not math.isfinite(value)
    if value is None or isinstance(value, (str, bool, int, bytes, bytearray, memoryview)):
        return False
    if not isinstance(value, (AbstractIterable, AbstractMapping)):
        return False
    if _depth >= _MAX_JSON_NESTING_DEPTH:
        # Too deep to inspect: report it unsafe so callers sanitize it.
        return True
    if _seen is None:
        _seen = set()
    with _visiting(_seen, value) as entered:
        if not entered:
            return False
        if not isinstance(value, AbstractMapping) and _is_one_shot_iterator(value):
            return True
        try:
            if isinstance(value, AbstractMapping):
                items = value.items() if isinstance(value, dict) else dict(value).items()
                return any(
                    _has_non_finite_float(key, _seen, _depth + 1) or _has_non_finite_float(item, _seen, _depth + 1)
                    for key, item in items
                )
            return any(_has_non_finite_float(item, _seen, _depth + 1) for item in value)
        except Exception:
            return False


def _payload_has_non_plain_json_shapes(value: object, _seen: set[int] | None = None, _depth: int = 0) -> bool:
    """Return ``True`` when *value* still contains non-plain JSON container shapes.

    The vault (``storage/vault.py``) uses this classification to decide whether
    an in-memory payload still differs from the canonical JSON form that
    :func:`_safe_json_value` writes, and so needs recovery-marker reconciliation.

    Recursion into containers is guarded by ``_seen`` (mirroring
    :func:`_has_non_finite_float`) so a self-referential dict/list in malformed
    in-memory state is classified safely instead of raising ``RecursionError``.
    A plain container nested deeper than ``_MAX_JSON_NESTING_DEPTH`` is flagged
    without being descended, because :func:`_safe_json_value` writes it as a
    marker string.
    """

    if isinstance(value, float):
        # A ``float`` subclass round-trips through canonical JSON as a plain
        # ``float``, leaving the in-memory wrapper divergent from disk; flag it
        # alongside the non-finite floats that JSON cannot represent at all.
        if type(value) is not float:
            return True
        return not math.isfinite(value)
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (str, int)):
        # ``str``/``int`` subclasses (e.g. an ``IntEnum``) serialize as their
        # plain base type, so a wrapper retaining the subclass diverges from
        # disk -- the same divergence tuples and container subclasses trigger.
        # A plain ``int`` too long for decimal output is written as a hex
        # object by ``_safe_json_value``, so it diverges from disk as well.
        if type(value) is int:
            return _int_exceeds_decimal_limit(value)
        return type(value) is not str
    if type(value) is dict or type(value) is list:
        if _depth >= _MAX_JSON_NESTING_DEPTH:
            return True
        if _seen is None:
            _seen = set()
        with _visiting(_seen, value) as entered:
            if not entered:
                # A self-referential container is itself a plain ``dict``/``list``;
                # the cycle adds no new non-plain shape, so stop the descent here.
                return False
            if type(value) is dict:
                return any(
                    # A ``str`` subclass key serializes as its plain ``str`` base, so
                    # a wrapper retaining the subclass key diverges from disk -- flag
                    # it the same way ``str`` subclass *values* are flagged above.
                    type(key) is not str or _payload_has_non_plain_json_shapes(item, _seen, _depth + 1)
                    for key, item in value.items()
                )
            return any(_payload_has_non_plain_json_shapes(item, _seen, _depth + 1) for item in value)
    # Anything reaching here is neither a JSON-plain scalar (``None``/``bool``/
    # plain ``str``/plain ``int``/finite plain ``float``) nor a plain ``dict``/
    # ``list``. ``_safe_json_value`` normalizes every such object before it hits
    # disk, so the in-memory wrapper diverges from the canonical JSON form:
    # - a ``dict``/``list`` subclass is written as its plain base type;
    # - a tuple is never a plain ``json.loads`` result and is written as a list;
    # - an ``os.PathLike`` (e.g. a ``pathlib.Path``) is written as its
    #   ``os.fspath`` string (``str``/``bytes`` are not ``os.PathLike``, so the
    #   scalar branches above still win);
    # - other mappings become plain ``dict``s, sets/iterables become ``list``s,
    #   and any other opaque object (e.g. ``complex``, ``datetime``, a custom
    #   instance) is stringified via ``_safe_repr``.
    # Returning ``True`` closes the gap where opaque non-iterable objects were
    # previously treated as plain and skipped recovery-marker reconciliation.
    return True


def _payload_as_plain_dict(payload: object) -> dict[str, object] | None:
    """Return *payload* as a plain ``dict`` when it is mapping-like.

    The vault (``storage/vault.py``) is its only consumer, for its
    snapshot-vs-canonical comparisons during recovery. A genuine
    ``dict`` is returned by identity so callers can detect "already plain" via
    ``is``; any other mapping is materialized into a plain ``dict`` (returning
    ``None`` if that conversion raises), and non-mappings yield ``None``.
    """

    if type(payload) is dict:
        return payload
    if isinstance(payload, AbstractMapping):
        try:
            return dict(payload)
        except Exception:
            return None
    return None


def _mapping_wrapper_exposes_non_plain_json_shape(original_payload: AbstractMapping[object, object]) -> bool:
    """Return ``True`` when a live mapping wrapper exposes a non-plain JSON shape.

    The vault's ``_sync_vault_payload_mapping_wrapper`` uses this guard to decide
    whether a wrapper whose plain-dict snapshot already equals the canonical
    payload may still skip reconciliation. It iterates *original_payload*
    directly -- the live wrapper view rather than a materialized snapshot -- so a
    wrapper hiding a non-plain shape behind a divergent ``__iter__``/``values``
    view is normalized, not skipped. The two clauses mirror the dict branch of
    :func:`_payload_has_non_plain_json_shapes` (non-``str`` keys serialize as
    their plain ``str`` base; values are classified recursively), so the guard
    cannot drift from that classifier.

    Exceptions raised while iterating the wrapper are intentionally left to
    propagate: every caller evaluates this inside a ``try``/``except`` that falls
    through to an authoritative ``clear()``/``update()`` sync, so a wrapper that
    cannot be iterated is reconciled rather than silently preserved.
    """

    return any(type(key) is not str for key in original_payload) or any(
        _payload_has_non_plain_json_shapes(item)
        for item in original_payload.values()
    )


as_plain_str = _as_plain_str
bounded_lazy_items = _bounded_lazy_items
is_one_shot_iterator = _is_one_shot_iterator
safe_repr = _safe_repr
safe_json_value = _safe_json_value
