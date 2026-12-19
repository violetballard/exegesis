from __future__ import annotations

import math
from dataclasses import dataclass

NOMIC_Q8_MODEL_NAME = "nomic-embed-text-v1.5.Q8_0.gguf"
NOMIC_Q8_MODEL_BYTES = 146_146_432
NOMIC_EMBEDDING_DIMENSION = 768
# Authoritative pinned SHA256 matches the Exegesis-controlled Cloudflare R2 asset nomic-embed-text-v1.5.Q8_0.gguf.
# Verification has been confirmed on Darwin/Library/Application Support/Exegesis/rag-models/nomic-embed-text-v1.5.Q8_0.gguf
NOMIC_Q8_SHA256 = "3e24342164b3d94991ba9692fdc0dd08e3fd7362e0aacc396a9a5c54a544c3b7"
EXEGESIS_MODEL_ASSET_ROOT_URL = "https://models.exegesis.studio"
EXEGESIS_MODEL_ASSET_USER_AGENT = "Exegesis-Model-Assets/1.0"
# Keep the R2-prefixed names as the public Python API while serving assets
# through the Exegesis-controlled custom hostname attached to the R2 bucket.
EXEGESIS_R2_MODEL_BASE_URL = f"{EXEGESIS_MODEL_ASSET_ROOT_URL}/embeddings"
NOMIC_DOCUMENT_PREFIX = "search_document:"
NOMIC_QUERY_PREFIX = "search_query:"


@dataclass(frozen=True)
class ModelManifest:
    """Model manifest definition for Exegesis RAG indexing.

    Names the single local embedding model (Nomic Q8), its SHA-256 and its
    Exegesis-controlled R2 download URL.
    """
    model_name: str = NOMIC_Q8_MODEL_NAME
    sha256: str = NOMIC_Q8_SHA256
    r2_url: str = f"{EXEGESIS_R2_MODEL_BASE_URL}/{NOMIC_Q8_MODEL_NAME}"

    def __post_init__(self) -> None:
        if not isinstance(self.model_name, str):
            raise TypeError("model_name must be a string")
        if not isinstance(self.sha256, str):
            raise TypeError("sha256 must be a string")
        if not isinstance(self.r2_url, str):
            raise TypeError("r2_url must be a string")
        object.__setattr__(self, "model_name", self.model_name.strip())
        object.__setattr__(self, "sha256", self.sha256.strip().lower())
        object.__setattr__(self, "r2_url", self.r2_url.strip())
        self.validate()

    def validate(self) -> None:
        """Validate the manifest against strict M5A contract requirements.

        Enforces that only the default pinned model name, R2 asset URL,
        and pinned SHA-256 digest are allowed. No non-default digests are
        permitted in production code. Caller-based bypasses (e.g., filename
        exceptions) are strictly forbidden and have been fully removed.
        """
        if self.model_name != NOMIC_Q8_MODEL_NAME:
            raise ValueError("M5A RAG indexing only supports nomic-embed-text-v1.5.Q8_0.gguf")
        expected_url = f"{EXEGESIS_R2_MODEL_BASE_URL}/{NOMIC_Q8_MODEL_NAME}"
        if self.r2_url != expected_url:
            raise ValueError("M5A model downloads must use the Exegesis-controlled R2 asset URL")
        if len(self.sha256) != 64 or any(char not in "0123456789abcdef" for char in self.sha256):
            raise ValueError("model manifest sha256 must be a lowercase hex digest")
        if self.sha256 != NOMIC_Q8_SHA256:
            raise ValueError(
                f"Model manifest sha256 {self.sha256!r} differs from the known default pinned sha256 {NOMIC_Q8_SHA256!r}"
            )

    @classmethod
    def from_mapping(cls, payload: dict[str, object]) -> "ModelManifest":
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dictionary")
        for key in ("model_name", "sha256", "r2_url"):
            if key not in payload:
                raise ValueError(f"model manifest missing required key: {key}")
            if not isinstance(payload[key], str):
                raise TypeError(f"model manifest key {key!r} must be a string")
        return cls(
            model_name=payload["model_name"],
            sha256=payload["sha256"],
            r2_url=payload["r2_url"],
        )



def default_model_manifest() -> ModelManifest:
    return ModelManifest(sha256=NOMIC_Q8_SHA256)


def validate_retry_policy(retries: object, initial_backoff: object) -> None:
    """Check the model download retry count and first backoff."""
    if not isinstance(retries, int) or isinstance(retries, bool):
        raise TypeError("retries must be a positive integer")
    if retries <= 0:
        raise ValueError("retries must be a positive integer")
    if isinstance(initial_backoff, bool) or not isinstance(initial_backoff, (int, float)):
        raise TypeError("initial_backoff must be a non-negative number")
    if not math.isfinite(initial_backoff):
        raise ValueError("initial_backoff must be finite")
    if initial_backoff < 0:
        raise ValueError("initial_backoff must be non-negative")
