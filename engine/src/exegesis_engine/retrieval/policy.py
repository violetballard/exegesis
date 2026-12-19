from __future__ import annotations

from dataclasses import dataclass

from exegesis_engine.retrieval.constants import (
    FTS_FIRST_RETRIEVAL_MODE,
    FTS_RETRIEVAL_BACKEND,
    HYBRID_RETRIEVAL_MODE,
)


@dataclass(frozen=True)
class RetrievalPolicy:
    retrieval_backend: str
    retrieval_mode: str
    active_strategy_ids: tuple[str, ...]
    deferred_strategy_ids: tuple[str, ...]

    def as_snapshot(self) -> dict[str, object]:
        return {
            "retrieval_backend": self.retrieval_backend,
            "retrieval_mode": self.retrieval_mode,
            "active_strategy_ids": list(self.active_strategy_ids),
            "deferred_strategy_ids": list(self.deferred_strategy_ids),
        }


def active_strategy_ids() -> tuple[str, ...]:
    return FTS_FIRST_POLICY.active_strategy_ids


def deferred_strategy_ids() -> tuple[str, ...]:
    return FTS_FIRST_POLICY.deferred_strategy_ids


def primary_strategy_id() -> str:
    """Return the first active strategy of the FTS-first policy (``"fts"``)."""

    return FTS_FIRST_POLICY.active_strategy_ids[0]


def fts_first_policy_snapshot() -> dict[str, object]:
    """Return a fresh FTS-first policy snapshot for downstream handoff payloads."""

    return FTS_FIRST_POLICY.as_snapshot()


def completed_strategy_ids(active_strategy_ids: list[str], summary: object) -> list[str]:
    """Preserve policy order while reporting strategies that finished the search."""
    runs = summary.get("strategies") if isinstance(summary, dict) else None
    if not isinstance(runs, list):
        return list(active_strategy_ids)
    completed = {
        run["strategy_id"]
        for run in runs
        if isinstance(run, dict) and isinstance(run.get("strategy_id"), str)
        and run.get("status") in ("completed", "completed_empty")
    }
    return [strategy_id for strategy_id in active_strategy_ids if strategy_id in completed]


FTS_FIRST_POLICY = RetrievalPolicy(
    retrieval_backend=FTS_RETRIEVAL_BACKEND,
    retrieval_mode=FTS_FIRST_RETRIEVAL_MODE,
    active_strategy_ids=("fts",),
    # PageIndex and embeddings are recorded as deferred: neither runs on this
    # path.  Vector retrieval runs only under HYBRID_POLICY below.
    deferred_strategy_ids=("pageindex", "embeddings"),
)

# The policy a retrieval run records when the vector index is current and the
# auto path merges FTS and vector results; FTS_FIRST_POLICY is the fallback.
HYBRID_POLICY = RetrievalPolicy(
    retrieval_backend=FTS_RETRIEVAL_BACKEND,
    retrieval_mode=HYBRID_RETRIEVAL_MODE,
    active_strategy_ids=("fts", "vector"),
    deferred_strategy_ids=("pageindex",),
)
