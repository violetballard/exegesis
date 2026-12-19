"""Text limits shared by provider streaming and proposal creation."""

MAX_GENERATED_TEXT_CHARS = 1_000_000
MODEL_REPLY_TOO_LARGE = "model_reply_too_large"
MODEL_REPLY_TOO_LARGE_MESSAGE = f"The model reply exceeds the {MAX_GENERATED_TEXT_CHARS:,}-character limit."


def validate_proposal_text_size(original: str, proposed: str) -> None:
    if any(isinstance(text, str) and len(text) > MAX_GENERATED_TEXT_CHARS for text in (original, proposed)):
        raise ValueError(f"Each proposal diff input must be at most {MAX_GENERATED_TEXT_CHARS:,} characters.")
