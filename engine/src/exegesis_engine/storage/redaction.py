from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

from exegesis_engine.audit.secret_shapes import AWS_KEY_RE as _AWS_KEY_RE, SUPPORT_SECRET_VALUE_RE as _SECRET_VALUE_RE

__all__ = [
    "DIAGNOSTIC_PATH_ENV_OVERRIDE_KEYS",
    "DIAGNOSTIC_PATH_ENV_VARS",
    "DIAGNOSTIC_REDACTED",
    "contains_local_path",
    "contains_sensitive_diagnostic_value",
    "is_sensitive_diagnostic_key",
    "looks_like_endpoint",
    "looks_like_local_path",
    "redact_diagnostic_environment",
    "redact_named_fields",
    "redact_support_bundle_data",
    "redact_support_bundle_export",
    "sanitize_diagnostics",
]

_SUPPORT_REDACTED = "[REDACTED]"
_SENSITIVE_SUPPORT_KEYS = {
    "access_token",
    "annotation",
    "api_key",
    "api_token",
    "auth",
    "authorization",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "basket_content",
    "basket_text",
    "body",
    "bearer",
    "cert",
    "certificate",
    "chat",
    "client_id",
    "client_secret",
    "completion",
    "connection_string",
    "content",
    "conversation",
    "cookie",
    "credential",
    "credentials",
    "database_key",
    "database_uri",
    "database_url",
    "db_uri",
    "db_url",
    "dek",
    "derived_key",
    "document_content",
    "document_body",
    "document_text",
    "email",
    "encryption_key",
    "excerpt",
    "item_label",
    "label",
    "manual_basket_snapshot_v1",
    "jwt",
    "kek",
    "key",
    "local_path",
    "matched_terms",
    "message",
    "messages",
    "master_key",
    "note",
    "notes",
    "pass",
    "passphrase",
    "password",
    "passwd",
    "path",
    "private_key",
    "original_source",
    "original_text",
    "project_key",
    "prompt",
    "provider",
    "prk",
    "pwd",
    "query_text",
    "raw_text",
    "raw_prompt",
    "raw_payload",
    "recovery_code",
    "recovery_key",
    "recovery_phrase",
    "recovery_secret",
    "recovery_token",
    "request",
    "response",
    "raw_source",
    "root_key",
    "salt",
    "secret",
    "secret_key",
    "selected_text",
    "session_id",
    "session_token",
    "signature",
    "snippet",
    "source_reference",
    "source_text",
    "source_body",
    "source_label",
    "source_title",
    "source_path",
    "system_prompt",
    "title_hint",
    "token",
    "transcript",
    "transcript_text",
    "username",
    "kubeconfig",
    "sslca",
    "serviceaccount",
}
_PROVIDER_PAYLOAD_KEYS = {"choices", "messages", "model", "provider", "usage", "candidates"}
_RELATIVE_PATH_RE = re.compile(r"(?:^|[\w.-]/)[\w .@+-]+/[\w .@+-]+")
_WINDOWS_RELATIVE_PATH_RE = re.compile(r"(?:^|[\w.-]\\)[\w .@+-]+\\[\w .@+-]+")
_WINDOWS_UNC_PATH_RE = re.compile(r"(?<!\\)\\\\[^\\\r\n]+\\[^\\\r\n]+(?:\\[^\\\r\n]+)*")
_ABSOLUTE_PATH_RE = re.compile(r"(?:^|\s)(?:/|~[/\\])[\w .@+/\-]+")
_WINDOWS_PATH_RE = re.compile(r"(?:^|\s)[A-Za-z]:\\[\w .@+\\-]+")
_FILE_URI_RE = re.compile(r"\bfile:(?://)?\S+", re.IGNORECASE)
# Legacy document IDs may be root filenames rather than opaque identifiers.
_RESEARCH_FILENAME_RE = re.compile(
    r"\.(?:md|markdown|txt|pdf|docx?|rtf|csv|tsv|xlsx?|odt|ods|wav|mp3|mp4|mov|m4a)(?:$|[^a-z0-9_])",
    re.IGNORECASE,
)
_ENV_PATH_RE = re.compile(
    r"(?:\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)|%[A-Za-z_][A-Za-z0-9_]*%)[/\\]"
)
# A mapping key that is nothing but an identifier: a field's name, not a path,
# an address, a sentence or anything else that carries text of its own.
_PLAIN_FIELD_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def redact_support_bundle_data(data: Any, _visited: set[int] | None = None) -> Any:
    """Recursively redact content, secrets, prompts, provider JSON, and local paths."""
    if _visited is None:
        _visited = set()
    # Binary values are opaque at this boundary.  Converting them with ``str``
    # would embed their raw payload (for example, ``b'research notes'``) in a
    # diagnostic bundle, even when the caller used an otherwise harmless key.
    if isinstance(data, (bytes, bytearray, memoryview)):
        return _SUPPORT_REDACTED
    if id(data) in _visited:
        return _SUPPORT_REDACTED
    # A mapping subclass can override ``keys()`` or ``items()``.  Support
    # bundles must not execute those methods at this trust boundary, where an
    # exception or custom iteration could leak payload content.  Exact dicts
    # are the only mapping values with the ordinary built-in behavior we rely
    # on; every subclass is opaque.
    if isinstance(data, dict) and type(data) is not dict:
        return _SUPPORT_REDACTED
    if type(data) is dict:
        # Only exact strings are safe to normalize.  A ``str`` subclass can
        # override ``lower()`` and must remain an opaque, content-free key.
        data_keys = {key.lower() for key in data.keys() if type(key) is str}
        if len(_PROVIDER_PAYLOAD_KEYS.intersection(data_keys)) >= 2:
            return _SUPPORT_REDACTED
        _visited.add(id(data))
        redacted = {}
        try:
            for key_index, (k, v) in enumerate(data.items()):
                # Preserve only *exact* JSON scalar built-ins.  Scalar
                # subclasses may override ``__str__``/``__repr__`` and expose
                # content or raise while the bundle is being generated.
                # Opaque keys receive a deterministic, content-free label.
                safe_key: Any = (
                    k
                    if k is None or type(k) in (str, int, float, bool)
                    else f"opaque_field_{key_index}"
                )
                if type(k) is str and _is_sensitive_support_string(
                    k, field_name=_PLAIN_FIELD_NAME_RE.fullmatch(k) is not None
                ):
                    # Mapping keys are serialized too. Withhold an untrusted
                    # field's value along with its sensitive name.
                    safe_key = f"opaque_field_{key_index}"
                    while safe_key in data_keys or safe_key in redacted:
                        safe_key += "_"
                    redacted[safe_key] = _SUPPORT_REDACTED
                    continue
                # Only strings can be sensitive field names; do not stringify
                # numeric keys (or a scalar subclass) merely to inspect them.
                k_str = k if type(k) is str else ""
                k_lower = k_str.lower()
                k_norm = k_lower.replace("_", "").replace("-", "")
                # An unqualified text field can carry the same source content as
                # document_text. Match it exactly so context counters survive.
                # Any other field named as a text (proposed_text, preview_text,
                # selected_text) carries content too, whatever it is a text of.
                if (
                    k_norm == "text"
                    or k_lower.endswith(("_text", "-text"))
                    or (k_str.endswith("Text") and len(k_str) > 4)
                    or any(word in k_lower for word in _SENSITIVE_SUPPORT_KEYS)
                    or any(word in k_norm for word in _SENSITIVE_SUPPORT_KEYS)
                ):
                    redacted[safe_key] = _SUPPORT_REDACTED
                elif type(k) not in (str, int, float, bool) and k is not None:
                    # An opaque key means neither the field name nor its value
                    # can be classified safely.  Preserve only the stable
                    # placeholder key and fail closed on its associated value.
                    redacted[safe_key] = _SUPPORT_REDACTED
                else:
                    redacted[safe_key] = redact_support_bundle_data(v, _visited)
            return redacted
        finally:
            _visited.remove(id(data))
    # Container subclasses can override ``__iter__``.  Treat them as opaque so
    # support-bundle redaction never invokes application-defined iteration.
    elif type(data) is list:
        _visited.add(id(data))
        try:
            return [redact_support_bundle_data(item, _visited) for item in data]
        finally:
            _visited.remove(id(data))
    # A string subclass can override ``lower()`` just like a dict key can.
    # Treat it as opaque rather than invoking application-defined behavior at
    # the support-bundle boundary.
    elif type(data) is str:
        if _is_sensitive_support_string(data):
            return _SUPPORT_REDACTED
        return data
    elif type(data) is tuple:
        _visited.add(id(data))
        try:
            return tuple(redact_support_bundle_data(item, _visited) for item in data)
        finally:
            _visited.remove(id(data))
    elif type(data) in (set, frozenset):
        _visited.add(id(data))
        try:
            return [redact_support_bundle_data(item, _visited) for item in data]
        finally:
            _visited.remove(id(data))
    # Support bundles are a trust boundary, not a best-effort serializer.  An
    # arbitrary object's ``__str__`` commonly includes raw request bodies,
    # source text, or a local path; none of those values can be proved safe
    # from here.  Keep scalar diagnostic values, but redact opaque objects
    # instead of turning them into potentially sensitive strings.
    if data is None or type(data) in (bool, int, float):
        return data
    return _SUPPORT_REDACTED


def _is_sensitive_support_string(value: str, *, field_name: bool = False) -> bool:
    """Whether a string must be withheld from a support bundle.

    ``field_name`` is for a mapping key that is a plain identifier. Such a key
    names what its value holds, and the two words below only say that it holds
    credentials: its value is withheld by the field-name rule and its name
    stays readable, like ``password`` or ``api_key``. Every other test still
    applies to it, so a token or a key file's name used as a key is withheld.
    """
    val_lower = value.lower()
    return (
        "://" in value
        or "-----begin" in val_lower
        or ".env" in val_lower
        or "id_rsa" in val_lower
        or "id_dsa" in val_lower
        or "id_ecdsa" in val_lower
        or "id_ed25519" in val_lower
        or "ssh-rsa" in val_lower
        or "ssh-ed25519" in val_lower
        or "ssh-dss" in val_lower
        or "ecdsa-sha2-" in val_lower
        or "ssh-xmss" in val_lower
        or "authorized_keys" in val_lower
        or "known_hosts" in val_lower
        or (not field_name and "credential" in val_lower)
        or (not field_name and "authentication" in val_lower)
        or ".credentials" in val_lower
        or "credentials.json" in val_lower
        or ".gitconfig" in val_lower
        or ".npmrc" in val_lower
        or ".pypirc" in val_lower
        or ".dockercfg" in val_lower
        or bool(_FILE_URI_RE.search(value))
        or bool(_RESEARCH_FILENAME_RE.search(value))
        or bool(_ENV_PATH_RE.search(value))
        or bool(_ABSOLUTE_PATH_RE.search(value))
        or bool(_WINDOWS_PATH_RE.search(value))
        or bool(_RELATIVE_PATH_RE.search(value))
        or bool(_WINDOWS_RELATIVE_PATH_RE.search(value))
        or bool(_WINDOWS_UNC_PATH_RE.search(value))
        or bool(_SECRET_VALUE_RE.search(value))
        or bool(_AWS_KEY_RE.search(value))
    )


# Digests and exact counts of a text let whoever holds a support bundle confirm a
# short text offline by hashing guesses: a search query, a selected passage, a
# replacement, feedback, a decision's reason, a document's full text.  Inside the
# encrypted project store they stay as recorded, because provenance checks need
# them; at the export boundary they are withheld.
_EXPORT_DIGEST_SUFFIXES = ("_sha256", "_sha_256", "_hash", "_fingerprint", "_digest")
_EXPORT_DIGEST_NAMES = {"sha256", "hash", "fingerprint", "digest", "value_fingerprint"}
_EXPORT_COUNT_SUFFIXES = ("_char_count", "_word_count", "_line_count")
_EXPORT_COUNT_NAMES = {"char_count", "word_count", "line_count"}


def _is_export_digest_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    return (
        lowered in _EXPORT_DIGEST_NAMES
        or lowered in _EXPORT_COUNT_NAMES
        or lowered.endswith(_EXPORT_DIGEST_SUFFIXES)
        or lowered.endswith(_EXPORT_COUNT_SUFFIXES)
    )


# Identity fields name who or what an event is about.  A caller can put a
# free-form label there (a participant's name as an actor, a document's label
# as its id) and the audit sanitizer keeps such a value when it passes its
# syntax checks.  Inside the encrypted store that is kept for correlation; at
# the export boundary only an opaque identifier or a structural word survives.
_EXPORT_IDENTITY_KEYS = {
    "actor", "actor_id", "actor_label", "principal", "decision_maker", "created_by", "author",
    "user", "user_id", "source_run_id", "run_id", "producing_run_id", "model_run_id", "model_id",
    "model_name", "document_id", "doc_id", "target_id", "target_document_id", "source_document_id",
    "artifact_id", "item_id", "version_id", "basket_item_id", "excerpt_id",
}
_EXPORT_STRUCTURAL_WORDS = {
    "user", "human", "model", "system", "assistant", "tool", "agent", "cli", "engine", "unknown",
    "none", "user_ui", "model_tool", "notebook", "app_action", "button", "palette", "shortcut",
    "autosave", "client", "operator",
}
_EXPORT_OPAQUE_ID_RE = re.compile(
    r"(?:"
    r"[0-9a-f]{16,64}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[a-z][a-z0-9_]{0,40}[-_:](?:fingerprint[-_])?[0-9a-f]{12,64}"
    r"|[a-z][a-z0-9_]{0,40}[-_]fp[-_][0-9a-f]{12,64}"
    # Generated structured ids such as retrieval:fts:fts_<hex>.
    r"|[a-z][a-z0-9_]{0,40}(?::[a-z][a-z0-9_]{0,40}){0,3}:(?:[a-z]{1,12}_)?[0-9a-f]{12,64}"
    r")",
    re.IGNORECASE,
)


def _is_export_safe_identity(value: str) -> bool:
    return value.lower() in _EXPORT_STRUCTURAL_WORDS or bool(_EXPORT_OPAQUE_ID_RE.fullmatch(value))


def _strip_export_digests(data: Any) -> Any:
    if type(data) is dict:
        if "value_fingerprint" in data:
            # A fingerprint envelope stands for a content value; the digest is
            # the only thing in it, so the whole envelope is withheld.
            return _SUPPORT_REDACTED
        stripped: dict[Any, Any] = {}
        for key, value in data.items():
            if type(key) is str and _is_export_digest_key(key):
                stripped[key] = _SUPPORT_REDACTED
            elif (
                type(key) is str
                and key.lower() in _EXPORT_IDENTITY_KEYS
                and type(value) is str
                and not _is_export_safe_identity(value)
            ):
                stripped[key] = _SUPPORT_REDACTED
            else:
                stripped[key] = _strip_export_digests(value)
        return stripped
    if type(data) is list:
        return [_strip_export_digests(item) for item in data]
    if type(data) is tuple:
        return tuple(_strip_export_digests(item) for item in data)
    return data


def redact_support_bundle_export(data: Any) -> Any:
    """Redact a value for a support bundle or diagnostic export.

    Applies :func:`redact_support_bundle_data` and then withholds digests and
    exact counts of texts, and identity fields whose value is not an opaque
    identifier or a structural word, which are safe only inside the encrypted
    store.
    """
    return _strip_export_digests(redact_support_bundle_data(data))


def redact_local_support_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Project a collected project bundle for the local, shareable JSON file."""
    exported: dict[str, Any] = redact_support_bundle_data(bundle)
    for source in exported["sources"]:
        if source["source_kind"] == "indexing_queue":
            _withhold_queue_export_identities(source["redacted_data"])
    return exported


def _withhold_queue_export_identities(data: Any) -> None:
    # Both values can be supplied by queue clients. A canonical queue job ID
    # can also be derived from the document's original label, so its opaque
    # spelling is insufficient evidence that it is safe to share.
    if type(data) is dict:
        for key, value in data.items():
            if key in {"job_id", "source_id"}:
                data[key] = _SUPPORT_REDACTED
            else:
                _withhold_queue_export_identities(value)
    elif type(data) is list:
        for item in data:
            _withhold_queue_export_identities(item)


# ---------------------------------------------------------------------------
# Diagnostic redaction
#
# Command diagnostics (the support-bundle diagnostics JSON and the provenance
# command output) are redacted here, through one set of detectors.  Each
# caller passes the replacement sentinel its output contract uses.

DIAGNOSTIC_REDACTED = "<redacted>"

# Environment variables whose value is a local filesystem path.
DIAGNOSTIC_PATH_ENV_VARS: frozenset[str] = frozenset(
    {
        "EXEGESIS_A2UI_CANDIDATE_DB",
        "EXEGESIS_APP_SUPPORT_DIR",
        "EXEGESIS_NOMIC_Q8_GGUF",
        "SQLITE_LEMBED_PATH",
        "SQLITE_VEC_PATH",
    }
)

# Diagnostic keys that echo one of those path environment variables.
DIAGNOSTIC_PATH_ENV_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "env_override",
        "app_support_dir_env_override",
        "embedding_model_env_override",
        "sqlite_lembed_env_override",
        "sqlite_vec_env_override",
    }
)

# Substrings of an environment variable name that mark its value as secret.
_SENSITIVE_ENV_NAME_PARTS: tuple[str, ...] = (
    "key", "secret", "token", "password", "auth", "credential", "private",
    "cookie", "jwt", "session", "cert", "pass", "api", "pwd", "salt",
    "signature", "passphrase", "dsn", "connection", "database_url", "db_url",
    "cipher", "crypt", "pgpass", "sshkey", "ssh_key", "ssh", "gpg", "license",
    "seed", "keyring", "passcode", "mfa", "totp", "vault", "bearer",
)

_DIAGNOSTIC_ENDPOINT_URI_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:https?|ssh|postgres(?:ql)?|mysql|redis(?:s)?|mongodb(?:\+srv)?|wss?|amqps?|ftps?|sftp|s3|gs|socks5h?)://",
    re.IGNORECASE,
)


def looks_like_local_path(value: object) -> bool:
    """Return whether a diagnostic string is itself a local filesystem reference."""
    if not isinstance(value, str) or not value:
        return False
    normalized_value = value.casefold()
    return (
        value.startswith(("/", "~", "./", "../"))
        or "\\" in value
        # URI schemes are case-insensitive; do not allow an upper-case file
        # scheme to bypass diagnostic redaction.
        or normalized_value.startswith("file:")
        or bool(re.match(r"^[A-Za-z]:(?:[\\/]|[^\s])", value))
    )


def contains_local_path(value: object) -> bool:
    """Return whether a diagnostic string embeds a local filesystem reference."""
    if not isinstance(value, str) or not value:
        return False
    return bool(
        re.search(r"(?:^|[\s(\[\"'=])((?:~|\.{1,2}|/)[^\s,;\])}\"']+)", value)
        or re.search(
            r"[A-Za-z]:(?=[^\s,;\])}\"']*[\\/])[^\s,;\])}\"']+",
            value,
        )
        or "\\" in value
        # A file URI can be embedded in an error message. Match its scheme at
        # a token boundary, case-insensitively, without treating prose such as
        # "profile: unavailable" as a filesystem reference.
        or bool(re.search(r"(?:^|[^A-Za-z0-9_])file:", value, flags=re.IGNORECASE))
    )


def is_sensitive_diagnostic_key(key: str) -> bool:
    """Return whether a diagnostic key names an endpoint or connection."""
    normalized = key.lower()
    return any(
        token in normalized
        for token in ("endpoint", "url", "uri", "host", "dsn", "connection_string")
    )


def looks_like_endpoint(value: object) -> bool:
    """Return whether a diagnostic string carries a network endpoint URI."""
    if not isinstance(value, str) or not value:
        return False
    return bool(_DIAGNOSTIC_ENDPOINT_URI_RE.search(value))


def contains_sensitive_diagnostic_value(value: object) -> bool:
    """Return whether a diagnostic string carries a key, secret or env path."""
    if not isinstance(value, str) or not value:
        return False
    val_lower = value.lower()
    return (
        "-----begin" in val_lower
        or bool(_ENV_PATH_RE.search(value))
        or bool(_SECRET_VALUE_RE.search(value))
        or bool(_AWS_KEY_RE.search(value))
    )


def _is_redactable_diagnostic_text(value: object) -> bool:
    return (
        contains_local_path(value)
        or looks_like_endpoint(value)
        or contains_sensitive_diagnostic_value(value)
    )


def redact_diagnostic_environment(
    environ: Mapping[str, str],
    *,
    replacement: str = DIAGNOSTIC_REDACTED,
) -> dict[str, str]:
    """Copy an environment, replacing secret, path and endpoint values."""
    redacted: dict[str, str] = {}
    for name, value in environ.items():
        name_lower = name.lower()
        if any(part in name_lower for part in _SENSITIVE_ENV_NAME_PARTS):
            redacted[name] = replacement
        elif name.upper() in DIAGNOSTIC_PATH_ENV_VARS and value:
            redacted[name] = replacement
        elif looks_like_local_path(value) or _is_redactable_diagnostic_text(value):
            redacted[name] = replacement
        else:
            redacted[name] = value
    return redacted


def sanitize_diagnostics(
    value: object,
    *,
    excluded_keys: Iterable[str] = (),
    replacement: str = DIAGNOSTIC_REDACTED,
) -> object:
    """Redact local paths, endpoints, secrets and named content from diagnostics.

    ``excluded_keys`` names fields whose non-empty values are always withheld.
    A mapping key that is itself sensitive is replaced, together with its
    value, by ``replacement``.
    """
    return _sanitize_diagnostics(value, frozenset(excluded_keys), replacement)


def _withhold(value: object, replacement: str) -> object:
    """Replace a present value; keep ``None`` and ``""`` so absence stays visible."""
    return replacement if value not in (None, "") else value


def _sanitize_diagnostics(value: object, excluded_keys: frozenset[str], replacement: str) -> object:
    # Diagnostic collectors occasionally return Path objects rather than strings.
    # Treat them as local paths before recursing so they cannot reach the JSON
    # support artifact through an otherwise unrecognized value type.
    if isinstance(value, os.PathLike):
        return replacement
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for key, child in value.items():
            key_text = str(key)
            if (
                isinstance(key, os.PathLike)
                or looks_like_local_path(key_text)
                or _is_redactable_diagnostic_text(key_text)
            ):
                sanitized[replacement] = replacement
            elif key_text in excluded_keys:
                sanitized[key_text] = _withhold(child, replacement)
            elif contains_local_path(child):
                sanitized[key_text] = replacement
            elif key_text == "path" or key_text.endswith("_path"):
                sanitized[key_text] = _withhold(child, replacement)
            elif is_sensitive_diagnostic_key(key_text):
                sanitized[key_text] = _withhold(child, replacement)
            elif key_text in DIAGNOSTIC_PATH_ENV_OVERRIDE_KEYS or (
                key_text.upper() in DIAGNOSTIC_PATH_ENV_VARS
            ):
                sanitized[key_text] = _withhold(child, replacement)
            elif (key_text == "env_override" or key_text.endswith("_env_override")) and looks_like_local_path(child):
                sanitized[key_text] = replacement
            elif looks_like_endpoint(child) or contains_sensitive_diagnostic_value(child):
                sanitized[key_text] = replacement
            elif any(s in key_text.lower() for s in ("api_key", "apikey", "access_token", "password", "secret")):
                sanitized[key_text] = _withhold(child, replacement)
            else:
                sanitized[key_text] = _sanitize_diagnostics(child, excluded_keys, replacement)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_diagnostics(child, excluded_keys, replacement) for child in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_diagnostics(child, excluded_keys, replacement) for child in value)
    if _is_redactable_diagnostic_text(value):
        return replacement
    return value


def redact_named_fields(
    payload: object,
    field_names: Iterable[str],
    *,
    replacement: str,
    in_place: bool = False,
) -> object:
    """Replace the value of every field whose name (casefolded) is listed.

    By default, copy mappings and lists. Use in-place redaction only when the
    caller owns the full payload tree.
    """
    names = frozenset(field_names)

    def _redact(node: object) -> object:
        if isinstance(node, dict):
            result = node if in_place else {}
            for key, child in node.items():
                result[key] = (
                    replacement
                    if isinstance(key, str) and key.casefold() in names
                    else _redact(child)
                )
            return result
        if isinstance(node, list):
            if not in_place:
                return [_redact(child) for child in node]
            for index, child in enumerate(node):
                node[index] = _redact(child)
        return node

    return _redact(payload)
