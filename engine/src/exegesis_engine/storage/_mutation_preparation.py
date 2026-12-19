"""Typed preparation of canonical document mutations, ahead of SQL application.

``TrustStoreDB`` has three canonical document writers.  Each builds a signed
or MAC-authenticated causal envelope on the caller's connection, inside the
caller's transaction, and only then applies SQL:

* the lifecycle writer (``_prepare_document_lifecycle_mutation``: trash,
  restore, trash recovery, logical and permanent delete),
* the content writer (``write_document_with_identity``), and
* the rename writer (``rename_document``).

This module holds the connection-free parts of that preparation and the
typed records that separate it from SQL application.  The stages that need
the connection or key material (canonical-origin derivation, model-link
reconciliation, causal enrichment, device authorization and the system MAC)
stay in the store.  Nothing here reads the database, signs, hashes or
publishes a receipt.

Stages, in the order every writer runs them
-------------------------------------------

=====  ===================  ===============================================
stage  name                 what it decides
=====  ===================  ===============================================
1      caller metadata      the writer's own copy of the caller dict, with
                            ``event_id`` validated and handed back and the
                            private keys removed
                            (``_prepare_fresh_mutation_metadata`` plus
                            :attr:`DocumentMutationWriter.extra_private_keys`).
2      replay               a supplied operation id that names a verified
                            prior event returns that event unchanged
                            (:class:`ReplayedDocumentMutation`).  The content
                            and rename writers decide replay before stage 1.
3      verified origin      :func:`verify_caller_content_origin` checks a
                            caller's origin request against the origin the
                            store derived from verified causal evidence; new
                            content takes the caller's declared origin
                            instead (:func:`verify_caller_declared_origin`).
                            The intent (:class:`DocumentMutationIntent`) is
                            fixed once origin and document state are.  Content
                            origin and committer stay separate: the origin
                            may be ``model`` while ``actor_kind`` names who
                            committed.
4      model link           the producing run/proposal is reconciled into
                            the payload and its attribution adopted onto the
                            version metadata (each writer keeps its own
                            trigger).
5      causal envelope      causal enrichment, then
                            :attr:`DocumentMutationWriter.causal_metadata_fields`
                            adopted onto the version metadata.
6      authentication       device authorization and signature for a human
                            actor (this consumes the per-device sequence
                            number), the project-secret MAC otherwise
                            (:class:`AuthenticatedMutationEnvelope`), then the
                            shared envelope finalizer.  Every writer runs this
                            stage through one store routine that takes the
                            intent and returns the
                            :class:`PreparedDocumentMutation`.
7      SQL application      reads only the :class:`PreparedDocumentMutation`
                            and the writer's own SQL inputs.  Some checks run
                            here, after stage 6 (the rename destination
                            check, for one), so their refusal comes after the
                            authorization work; the enclosing transaction
                            owns the rollback.
=====  ===================  ===============================================

Lifecycle and content-write failures keep separate exception paths; nothing
here merges them.

The records are transaction-scoped: their dicts are the same objects the
writer goes on to persist, they are valid only inside the transaction that
prepared them, and nothing caches or publishes them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from exegesis_engine.storage._store_vocabulary import coerce_str

# Content origins a caller may name, in the order the refusal message lists.
CONTENT_ORIGIN_ACTORS: tuple[str, ...] = ("human", "model", "system", "import")

# Rules a :class:`ContentOriginVerdict` can name.
ORIGIN_CANONICAL = "canonical"
ORIGIN_VERIFIED_MODEL_OVERRIDE = "verified_model_override"
ORIGIN_MODEL_OVERRIDE_NOT_ADOPTED = "verified_model_override_not_adopted"
ORIGIN_CALLER_DECLARED = "caller_declared"

# How a prepared envelope is authenticated.
AUTH_DEVICE_SIGNATURE = "device_signature"
AUTH_SYSTEM_MAC = "system_mac"

# Failed-model outcomes after which a human content write's version metadata
# names the run's initiator as its author (the signed envelope keeps the
# authorized principal).
MANUAL_FALLBACK_MODEL_OUTCOMES: frozenset[str] = frozenset(
    {"error", "empty", "empty_response", "malformed", "malformed_response"}
)

# Fields causal enrichment fills into the payload that every writer then
# adopts onto its version metadata when the metadata does not name them.
CAUSAL_ENVELOPE_METADATA_FIELDS: tuple[str, ...] = (
    "event_id",
    "causal_parent_event_ids",
    "causal_schema_version",
    "event_hash",
)


@dataclass(frozen=True)
class DocumentMutationWriter:
    """The differences between the writers, named once.

    Every field records a difference the writers had before they shared
    this boundary; none is a new policy.
    """

    name: str
    # Keys this writer removes from its metadata copy beyond the shared
    # private keys (the content writer drops its version-forcing flag).
    extra_private_keys: tuple[str, ...]
    # Fields adopted from the enriched payload onto the version metadata
    # (the content writer also adopts the normalized ``source_path``).
    causal_metadata_fields: tuple[str, ...]
    # Fields a validated human authorization copies onto the version
    # metadata, in persisted order.  The lifecycle writer persists no
    # version metadata and copies none.
    human_authorization_metadata_keys: tuple[str, ...]
    # Whether a verified model override replaces the canonical origin.  The
    # deduplicated content write validates the request with the same rules
    # but keeps the existing version's origin.
    adopts_verified_model_override: bool
    # Whether the non-human event id prefers the enriched payload's id over
    # the metadata's (lifecycle) or reads only the metadata (write, rename).
    system_event_id_prefers_payload: bool
    # Whether the non-human envelope places ``system_auth_schema`` before
    # ``event_type``/``timestamp`` (lifecycle).  The stored key order follows.
    system_schema_before_event_type: bool
    # Whether new content declaring a ``model`` origin, from a non-model
    # actor, must name a model run or proposal (rename).  The content writer
    # leaves that claim to its model-link reconciliation.
    declared_model_origin_requires_provenance: bool
    # Whether a human mutation's version metadata takes the run initiator as
    # its author after a failed model run (content writer; see
    # :func:`manual_fallback_author`).
    adopts_manual_fallback_author: bool


@dataclass(frozen=True)
class ContentOriginVerdict:
    """Stage 3: the content origin a fresh mutation records, and why."""

    content_origin_actor: str | None
    canonical_content_origin: str | None
    requested_origin: str | None
    rule: str


@dataclass(frozen=True)
class DocumentMutationIntent:
    """What a writer asks stage 6 to authenticate, fixed before it starts.

    The writer, the event, the document state it binds (``version_id`` is
    ``None`` for a lifecycle event on a document without a version; device
    authorization then binds an empty version id), the committing actor and
    the stage-3 origin verdict.  Stage 6 reads these fields and nothing else
    about the request; the payload and version metadata it seals are the
    writer's own dicts.
    """

    writer: DocumentMutationWriter
    event_type: str
    document_id: str
    version_id: str | None
    content_hash: str
    actor: str
    timestamp: str
    origin: ContentOriginVerdict


@dataclass(frozen=True)
class AuthenticatedMutationEnvelope:
    """Stage 6 before finalization: the envelope to finalize and its event id."""

    payload: dict[str, Any]
    event_id: str
    authentication: str


@dataclass(frozen=True)
class ReplayedDocumentMutation:
    """Stage 2: a verified prior event the request replays, returned unchanged."""

    event_id: str
    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class PreparedDocumentMutation:
    """Stages 1-6 done: everything SQL application reads from preparation.

    ``payload`` is the finalized envelope, ``version_metadata`` the writer's
    prepared metadata copy (persisted as JSON by the content and rename
    writers, in its insertion order).
    """

    writer: str
    event_type: str
    event_id: str
    timestamp: str
    payload: dict[str, Any]
    version_metadata: dict[str, Any]
    origin: ContentOriginVerdict
    authentication: str


def requested_content_origin(metadata: object, *, actor: str) -> Any:
    """Return the caller's raw origin request, or ``None`` when it makes none.

    ``content_origin_actor`` wins; otherwise an ``origin_actor_kind`` that
    differs from the committing actor counts as a request.
    """
    if metadata and isinstance(metadata, dict):
        if "content_origin_actor" in metadata:
            return metadata["content_origin_actor"]
        if "origin_actor_kind" in metadata and metadata["origin_actor_kind"] != actor:
            return metadata["origin_actor_kind"]
    return None


def verify_caller_content_origin(
    metadata: object,
    *,
    actor: str,
    canonical_content_origin: str | None,
    operation_label: str,
    adopt_model_override: bool,
) -> ContentOriginVerdict:
    """Check a caller's origin request against the verified canonical origin.

    A request must be a string naming one of :data:`CONTENT_ORIGIN_ACTORS`
    (after strip/lower).  A request equal to the canonical origin is
    accepted.  A ``model`` request is a verified override only when the
    caller metadata names a ``model_run_id`` or ``proposal_id`` (the store
    reconciles that reference against the stored run at stage 4); any other
    differing request is refused.  ``operation_label`` names the operation
    in the refusal message.
    """
    raw = requested_content_origin(metadata, actor=actor)
    if raw is None:
        return ContentOriginVerdict(
            canonical_content_origin, canonical_content_origin, None, ORIGIN_CANONICAL
        )
    if not isinstance(raw, str) or isinstance(raw, bool):
        raise TypeError(
            f"content_origin_actor must be a string, got {type(raw).__name__}"
        )
    requested = coerce_str(raw).strip().lower()
    if requested not in CONTENT_ORIGIN_ACTORS:
        raise ValueError(
            f"content_origin_actor must be one of 'human', 'model', 'system', 'import', got {requested!r}"
        )
    if requested == canonical_content_origin:
        return ContentOriginVerdict(
            canonical_content_origin, canonical_content_origin, requested, ORIGIN_CANONICAL
        )
    if requested != "model":
        raise ValueError(
            f"cannot override content origin from '{canonical_content_origin}' to '{requested}' "
            f"during {operation_label}; caller metadata conflicts with canonical origin"
        )
    req_run_id = metadata.get("model_run_id") if isinstance(metadata, dict) else None
    req_prop_id = metadata.get("proposal_id") if isinstance(metadata, dict) else None
    if not req_run_id and not req_prop_id:
        raise ValueError(
            f"cannot override content origin from '{canonical_content_origin}' to '{requested}' "
            f"during {operation_label}; caller metadata conflicts with canonical origin and lacks verified model provenance"
        )
    if adopt_model_override:
        return ContentOriginVerdict(
            requested, canonical_content_origin, requested, ORIGIN_VERIFIED_MODEL_OVERRIDE
        )
    return ContentOriginVerdict(
        canonical_content_origin,
        canonical_content_origin,
        requested,
        ORIGIN_MODEL_OVERRIDE_NOT_ADOPTED,
    )


def caller_declared_origin(content_origin_actor: str) -> ContentOriginVerdict:
    """Stage 3 for new content: the caller's validated declared origin."""
    return ContentOriginVerdict(
        content_origin_actor, None, content_origin_actor, ORIGIN_CALLER_DECLARED
    )


def verify_caller_declared_origin(
    metadata: object,
    *,
    actor: str,
    declared_origin: str,
    operation_label: str,
    require_model_provenance: bool,
) -> ContentOriginVerdict:
    """Stage 3 for new content, with the writer's model-claim rule.

    ``declared_origin`` is the caller's already validated origin.  When the
    writer requires it, a ``model`` claim by a non-model actor must name a
    ``model_run_id`` or ``proposal_id`` in the caller metadata (the store
    reconciles that reference at stage 4).  ``operation_label`` names the
    operation in the refusal message.
    """
    if require_model_provenance and declared_origin == "model" and actor != "model":
        req_run_id = metadata.get("model_run_id") if isinstance(metadata, dict) else None
        req_prop_id = metadata.get("proposal_id") if isinstance(metadata, dict) else None
        if not req_run_id and not req_prop_id:
            raise ValueError(
                f"cannot claim model content origin during {operation_label} without verified model provenance"
            )
    return caller_declared_origin(declared_origin)


def manual_fallback_author(metadata: Mapping[str, Any]) -> str | None:
    """Return the version author a manual fallback records, or ``None``.

    Applies when the metadata says the write is a manual fallback after one
    of :data:`MANUAL_FALLBACK_MODEL_OUTCOMES` and names a truthy
    ``initiated_by``; the author is that value, stripped.
    """
    if (
        metadata.get("generation_mode") == "manual_fallback"
        and metadata.get("model_outcome") in MANUAL_FALLBACK_MODEL_OUTCOMES
        and metadata.get("initiated_by")
    ):
        return coerce_str(metadata["initiated_by"]).strip()
    return None


def adopt_absent_fields(
    source: Mapping[str, Any],
    target: dict[str, Any],
    fields: Iterable[str],
) -> None:
    """Copy each named field present in ``source`` that ``target`` lacks.

    Fields are visited in the given order, so the target's insertion order,
    and with it the persisted JSON, is the same as the loops this replaced.
    """
    for key in fields:
        if key in source and key not in target:
            target[key] = source[key]


def inherit_attribution_into_metadata(
    verified_metadata: Mapping[str, Any],
    target: dict[str, Any],
    keys: Iterable[str],
) -> None:
    """Fill each truthy verified attribution value the metadata leaves falsy."""
    for key in keys:
        if verified_metadata.get(key) and not target.get(key):
            target[key] = verified_metadata[key]


def inherit_attribution_into_payload(
    verified_metadata: Mapping[str, Any],
    target: dict[str, Any],
    keys: Iterable[str],
) -> None:
    """Add each truthy verified attribution value the payload does not name."""
    for key in keys:
        if verified_metadata.get(key) and key not in target:
            target[key] = verified_metadata[key]
