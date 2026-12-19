"""Confirmation channel names shared by action execution and signed audit writes."""

_KNOWN_MODEL_OR_PROVIDER_KEYWORDS = frozenset({
    "model",
    "provider",
    "llm",
    "assistant",
    "agent",
    "bot",
    "copilot",
    "openai",
    "claude",
    "mistral",
    "anthropic",
    "llama",
    "gemini",
    "deepseek",
})

_TRUSTED_CONFIRMATION_SOURCES = frozenset({
    "user",
    "user_ui",
    "cli",
    "system",
    "palette",
    "shortcut",
    "button",
    "manual",
    "local",
    "runtime",
})


def is_trusted_confirmation_source(source: str | None) -> bool:
    """Fail-closed trust check for action confirmation channels.

    Only explicitly allowlisted system and interactive user sources may
    authorize protected mutations via request payload or metadata. Provider-
    originated sources, assistants, agents, and arbitrary unknown sources are
    untrusted and must use a separately trusted confirmation channel
    (such as AppActionRequest.confirmed).
    """
    if not isinstance(source, str):
        return False
    clean = source.strip().lower()
    if not clean:
        return False
    for kw in _KNOWN_MODEL_OR_PROVIDER_KEYWORDS:
        if kw in clean:
            return False
    return clean in _TRUSTED_CONFIRMATION_SOURCES
