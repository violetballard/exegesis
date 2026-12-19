from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from typing import NamedTuple
from urllib.parse import urlparse, urlunparse

from exegesis_engine.services.policy_gate import is_loopback_http_url
from exegesis_textual.services.projects import _SETTINGS_LOCK, load_textual_settings, save_textual_settings

MISTRAL_PROVIDER = "mistral"
CLAUDE_PROVIDER = "claude"
GOOGLE_PROVIDER = "google"
OPENAI_PROVIDER = "openai"
LOCAL_OPENAI_PROVIDER = "local_openai"
PROVIDER_OPTIONS = (LOCAL_OPENAI_PROVIDER, MISTRAL_PROVIDER, CLAUDE_PROVIDER, GOOGLE_PROVIDER, OPENAI_PROVIDER)
PROVIDER_LABELS = {
    MISTRAL_PROVIDER: "Mistral",
    CLAUDE_PROVIDER: "Claude",
    GOOGLE_PROVIDER: "Google",
    OPENAI_PROVIDER: "OpenAI",
    LOCAL_OPENAI_PROVIDER: "Local OpenAI Compatible Endpoint [Confidential]",
}

DEFAULT_CONTEXT_WINDOW_TOKENS = 256_000
UNKNOWN_CONTEXT_WINDOW_TOKENS = 0
CONTEXT_200K_TOKENS = 200_000
CONTEXT_256K_TOKENS = 256_000
CONTEXT_270K_TOKENS = 270_000
CONTEXT_272K_TOKENS = 272_000
CONTEXT_1M_TOKENS = 1_000_000
LOCAL_CONTEXT_SNAPS = (0, 2_048, 4_096, 8_192, 16_384, 32_768, 65_536, 128_000, 256_000, 512_000, 1_000_000)

DEFAULT_MISTRAL_MODEL = "mistral-small-latest"
MISTRAL_SMALL_MODEL = "mistral-small-latest"
MISTRAL_MEDIUM_MODEL = "mistral-medium-3-5"
MISTRAL_LARGE_MODEL = "mistral-large-latest"
MISTRAL_LARGE_4_MODEL = "mistral-large-4-0"
MISTRAL_MODEL_OPTIONS = (MISTRAL_SMALL_MODEL, MISTRAL_MEDIUM_MODEL, MISTRAL_LARGE_4_MODEL)
MISTRAL_REASONING_MODELS = frozenset(MISTRAL_MODEL_OPTIONS)
MISTRAL_REASONING_EFFORTS = ("high", "none")

CLAUDE_FABLE_MODEL = "claude-fable-5-2"
CLAUDE_OPUS_MODEL = "claude-opus-5-5"
CLAUDE_SONNET_MODEL = "claude-sonnet-5-5"
CLAUDE_HAIKU_MODEL = "claude-haiku-4-5"
CLAUDE_MODEL_OPTIONS = (CLAUDE_OPUS_MODEL, CLAUDE_FABLE_MODEL, CLAUDE_SONNET_MODEL)
CLAUDE_DEEP_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_SONNET_REASONING_EFFORTS = CLAUDE_DEEP_REASONING_EFFORTS

GOOGLE_GEMINI_HYDROGEN_MODEL = "gemini-4-hydrogen"
GOOGLE_GEMINI_ARGON_MODEL = "gemini-4-argon"
GOOGLE_GEMINI_CARBON_MODEL = "gemini-4-carbon"
GOOGLE_MODEL_OPTIONS = (GOOGLE_GEMINI_HYDROGEN_MODEL, GOOGLE_GEMINI_ARGON_MODEL, GOOGLE_GEMINI_CARBON_MODEL)
GOOGLE_REASONING_EFFORTS = ("low", "medium", "high")

OPENAI_GPT_55_MODEL = "gpt-5.5"
OPENAI_ASTRA_MODEL = "gpt-6-astra"
OPENAI_SOL_MODEL = "gpt-6.1-sol"
OPENAI_TERRA_MODEL = "gpt-6.1-terra"
OPENAI_MODEL_OPTIONS = (OPENAI_SOL_MODEL, OPENAI_ASTRA_MODEL, OPENAI_TERRA_MODEL)
OPENAI_REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")

DEFAULT_LOCAL_OPENAI_ENDPOINT = "http://127.0.0.1:1234"
DEFAULT_LOCAL_OPENAI_MODEL = ""
DEFAULT_LOCAL_OPENAI_API_KEY = ""
DEFAULT_REASONING_START_TAG = "<think>"
DEFAULT_REASONING_END_TAG = "</think>"

DEFAULT_REASONING_EFFORT = "high"
MODEL_SETTINGS_KEY = "model"
_MODEL_SETTINGS_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class ModelOption:
    provider: str
    model: str
    label: str
    reasoning_efforts: tuple[str, ...] = ()
    default_reasoning_effort: str = "none"
    context_windows: tuple[int, ...] = (DEFAULT_CONTEXT_WINDOW_TOKENS,)
    default_context_window: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_context_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_output_tokens: int = 32_768
    pricing_url: str = "https://docs.mistral.ai/inference/pricing"
    pricing_note: str = "Reference pricing varies by model and usage; see provider pricing."
    verified_at: str = "2026-09-29"

    def supports_reasoning(self) -> bool:
        return bool(self.reasoning_efforts) and self.reasoning_efforts != ("none",)

    def supports_context_selector(self) -> bool:
        return len(self.context_windows) > 1

    def input_limit(self, selected_budget: int, output_allowance: int = 4096) -> int:
        return max(0, min(selected_budget, self.max_context_tokens) - min(output_allowance, self.max_output_tokens))


# Retired model constants above are import compatibility only, never selectable.
_CLAUDE_PRICING = "https://platform.claude.com/docs/en/about-claude/pricing"
_OPENAI_PRICING = "https://developers.openai.com/api/docs/pricing"
_GOOGLE_PRICING = "https://ai.google.dev/gemini-api/docs/pricing"
_CLOUD_BUDGETS = (CONTEXT_1M_TOKENS,)
_REMOTE_MODEL_VERIFIED_AT = "2026-11-13"
_FLAT_CONTEXT_PRICING = "No long-context surcharge. Thinking tokens are billed even when hidden."
MODEL_CATALOG = {
    model: ModelOption(MISTRAL_PROVIDER, model, label, MISTRAL_REASONING_EFFORTS, "high")
    for model, label in ((MISTRAL_SMALL_MODEL, "Mistral Small Latest"), (MISTRAL_MEDIUM_MODEL, "Mistral Medium 3.5"))
}
MODEL_CATALOG[MISTRAL_LARGE_4_MODEL] = ModelOption(
    provider=MISTRAL_PROVIDER,
    model=MISTRAL_LARGE_4_MODEL,
    label="Mistral Large 4",
    reasoning_efforts=("low", "medium", "high"),
    default_reasoning_effort="medium",
    context_windows=_CLOUD_BUDGETS,
    default_context_window=CONTEXT_1M_TOKENS,
    max_context_tokens=CONTEXT_1M_TOKENS,
    pricing_url="https://docs.mistral.ai/models/mistral-large-4-0",
    verified_at="2026-11-14",
)
for _model, _label, _effort in (
    (CLAUDE_OPUS_MODEL, "Claude Opus 5.5", "medium"),
    (CLAUDE_SONNET_MODEL, "Claude Sonnet 5.5", "high"),
    (CLAUDE_FABLE_MODEL, "Claude Fable 5.2", "medium"),
):
    MODEL_CATALOG[_model] = ModelOption(CLAUDE_PROVIDER, _model, _label, CLAUDE_DEEP_REASONING_EFFORTS,
        _effort, _CLOUD_BUDGETS, CONTEXT_1M_TOKENS, 1_000_000, 128_000, _CLAUDE_PRICING,
        _FLAT_CONTEXT_PRICING, verified_at=_REMOTE_MODEL_VERIFIED_AT)
for _model, _label, _efforts, _effort in (
    (GOOGLE_GEMINI_HYDROGEN_MODEL, "Gemini 4 Hydrogen", (*GOOGLE_REASONING_EFFORTS, "xhigh"), "high"),
    (GOOGLE_GEMINI_ARGON_MODEL, "Gemini 4 Argon", GOOGLE_REASONING_EFFORTS, "medium"),
    (GOOGLE_GEMINI_CARBON_MODEL, "Gemini 4 Carbon", GOOGLE_REASONING_EFFORTS, "medium"),
):
    MODEL_CATALOG[_model] = ModelOption(GOOGLE_PROVIDER, _model, _label, _efforts, _effort,
        _CLOUD_BUDGETS, CONTEXT_1M_TOKENS, 1_048_576, 65_536, _GOOGLE_PRICING,
        _FLAT_CONTEXT_PRICING, verified_at=_REMOTE_MODEL_VERIFIED_AT)
for _model, _label, _effort in (
    (OPENAI_SOL_MODEL, "GPT-6.1 Sol", "medium"),
    (OPENAI_ASTRA_MODEL, "GPT-6 Astra", "medium"),
    (OPENAI_TERRA_MODEL, "GPT-6.1 Terra", "high"),
):
    MODEL_CATALOG[_model] = ModelOption(OPENAI_PROVIDER, _model, _label,
        OPENAI_REASONING_EFFORTS if _model == OPENAI_TERRA_MODEL else OPENAI_REASONING_EFFORTS[1:],
        _effort, (CONTEXT_272K_TOKENS, CONTEXT_1M_TOKENS), CONTEXT_272K_TOKENS, 1_050_000, 128_000,
        _OPENAI_PRICING, "Above 272K input tokens, higher rates apply to the full request.",
        verified_at=_REMOTE_MODEL_VERIFIED_AT)
DEFAULT_MODEL_BY_PROVIDER = {
    MISTRAL_PROVIDER: MISTRAL_SMALL_MODEL, CLAUDE_PROVIDER: CLAUDE_OPUS_MODEL,
    GOOGLE_PROVIDER: GOOGLE_GEMINI_HYDROGEN_MODEL, OPENAI_PROVIDER: OPENAI_SOL_MODEL,
    LOCAL_OPENAI_PROVIDER: DEFAULT_LOCAL_OPENAI_MODEL,
}
MODEL_OPTIONS_BY_PROVIDER = {
    MISTRAL_PROVIDER: MISTRAL_MODEL_OPTIONS, CLAUDE_PROVIDER: CLAUDE_MODEL_OPTIONS,
    GOOGLE_PROVIDER: GOOGLE_MODEL_OPTIONS, OPENAI_PROVIDER: OPENAI_MODEL_OPTIONS, LOCAL_OPENAI_PROVIDER: (),
}
_MODEL_REPLACEMENTS = {
    (CLAUDE_PROVIDER, "claude-fable-5-1"): CLAUDE_FABLE_MODEL,
    (GOOGLE_PROVIDER, "gemini-3.8-flash"): GOOGLE_GEMINI_HYDROGEN_MODEL,
    (OPENAI_PROVIDER, "gpt-6-sol"): OPENAI_SOL_MODEL,
    (OPENAI_PROVIDER, "gpt-6-luna"): OPENAI_TERRA_MODEL,
}

REASONING_LABELS = {
    "none": "None",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "extra": "Extra",
    "max": "Max",
    "ultracode": "Ultracode",
    "xhigh": "Extra High",
}
CONTEXT_LABELS = {
    UNKNOWN_CONTEXT_WINDOW_TOKENS: "Unknown",
    CONTEXT_200K_TOKENS: "200k",
    CONTEXT_256K_TOKENS: "256K",
    CONTEXT_270K_TOKENS: "270k",
    CONTEXT_272K_TOKENS: "272K",
    CONTEXT_1M_TOKENS: "1M",
}


@dataclass(frozen=True)
class ProviderModelProfile:
    provider: str
    model: str
    reasoning_effort: str = "none"
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    endpoint_url: str = ""
    reasoning_start_tag: str = DEFAULT_REASONING_START_TAG
    reasoning_end_tag: str = DEFAULT_REASONING_END_TAG

    def payload_reasoning_effort(self) -> str | None:
        if self.provider == LOCAL_OPENAI_PROVIDER:
            return self.reasoning_effort.strip() or None
        option = model_option(self.model)
        if not option.supports_reasoning():
            return None
        if self.reasoning_effort == "none":
            return "none" if self.provider in {MISTRAL_PROVIDER, OPENAI_PROVIDER} and "none" in option.reasoning_efforts else None
        if self.reasoning_effort not in option.reasoning_efforts:
            return option.default_reasoning_effort
        return self.reasoning_effort


@dataclass(frozen=True)
class ModelSettings:
    provider: str = MISTRAL_PROVIDER
    model: str = DEFAULT_MISTRAL_MODEL
    reasoning_effort: str = ""
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    settings_prompt_dismissed: bool = False
    endpoint_url: str = ""
    reasoning_start_tag: str = DEFAULT_REASONING_START_TAG
    reasoning_end_tag: str = DEFAULT_REASONING_END_TAG
    profiles: dict[str, ProviderModelProfile] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if self.provider != LOCAL_OPENAI_PROVIDER:
            if not self.reasoning_effort:
                object.__setattr__(self, "reasoning_effort", self.model_option().default_reasoning_effort)
            return
        if self.model == DEFAULT_MISTRAL_MODEL:
            object.__setattr__(self, "model", DEFAULT_LOCAL_OPENAI_MODEL)
        if not self.endpoint_url:
            object.__setattr__(self, "endpoint_url", DEFAULT_LOCAL_OPENAI_ENDPOINT)

    def model_option(self) -> ModelOption:
        return model_option(self.model)

    def active_profile(self) -> ProviderModelProfile:
        return provider_profile_from_settings(self, self.provider)

    def profile_for_provider(self, provider: str) -> ProviderModelProfile:
        return provider_profile_from_settings(self, provider)

    def provider_label(self) -> str:
        return PROVIDER_LABELS.get(self.provider, self.provider.title())

    def model_label(self) -> str:
        if self.provider == LOCAL_OPENAI_PROVIDER:
            return self.model or "Local model"
        return self.model_option().label

    def context_window_label(self) -> str:
        return context_window_label(self.context_window_tokens)

    def provider_payload_reasoning_effort(self) -> str | None:
        return self.active_profile().payload_reasoning_effort()

    def local_endpoint_configured(self) -> bool:
        profile = self.profile_for_provider(LOCAL_OPENAI_PROVIDER)
        return bool(profile.model.strip()) and is_loopback_endpoint(profile.endpoint_url)


def provider_label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider.title())


def model_option(model: str) -> ModelOption:
    return MODEL_CATALOG.get(model) or MODEL_CATALOG[DEFAULT_MISTRAL_MODEL]


def model_options_for_provider(provider: str) -> tuple[ModelOption, ...]:
    model_ids = MODEL_OPTIONS_BY_PROVIDER.get(provider, MISTRAL_MODEL_OPTIONS)
    return tuple(MODEL_CATALOG[model_id] for model_id in model_ids)


def default_profile_for_provider(provider: str) -> ProviderModelProfile:
    clean_provider = provider if provider in PROVIDER_OPTIONS else MISTRAL_PROVIDER
    if clean_provider == LOCAL_OPENAI_PROVIDER:
        return ProviderModelProfile(
            provider=LOCAL_OPENAI_PROVIDER,
            model=DEFAULT_LOCAL_OPENAI_MODEL,
            reasoning_effort="",
            context_window_tokens=CONTEXT_256K_TOKENS,
            endpoint_url=DEFAULT_LOCAL_OPENAI_ENDPOINT,
            reasoning_start_tag=DEFAULT_REASONING_START_TAG,
            reasoning_end_tag=DEFAULT_REASONING_END_TAG,
        )
    option = MODEL_CATALOG[DEFAULT_MODEL_BY_PROVIDER[clean_provider]]
    return ProviderModelProfile(
        provider=clean_provider,
        model=option.model,
        reasoning_effort=option.default_reasoning_effort if option.supports_reasoning() else "none",
        context_window_tokens=option.default_context_window,
    )


def default_model_settings_for_provider(provider: str, *, dismissed: bool = False) -> ModelSettings:
    profile = default_profile_for_provider(provider)
    return _settings_from_profile(profile, dismissed=dismissed, profiles=_default_profiles())


def _default_profiles() -> dict[str, ProviderModelProfile]:
    return {provider: default_profile_for_provider(provider) for provider in PROVIDER_OPTIONS}


def provider_profile_from_settings(settings: ModelSettings, provider: str) -> ProviderModelProfile:
    clean_provider = provider if provider in PROVIDER_OPTIONS else MISTRAL_PROVIDER
    if clean_provider == settings.provider:
        return ProviderModelProfile(
            provider=settings.provider,
            model=settings.model,
            reasoning_effort=settings.reasoning_effort,
            context_window_tokens=settings.context_window_tokens,
            endpoint_url=settings.endpoint_url,
            reasoning_start_tag=settings.reasoning_start_tag,
            reasoning_end_tag=settings.reasoning_end_tag,
        )
    profile = settings.profiles.get(clean_provider)
    if profile is not None:
        return profile
    return default_profile_for_provider(clean_provider)


def _settings_from_profile(
    profile: ProviderModelProfile,
    *,
    dismissed: bool,
    profiles: dict[str, ProviderModelProfile] | None = None,
) -> ModelSettings:
    clean_profiles = dict(profiles or _default_profiles())
    clean_profiles[profile.provider] = profile
    return ModelSettings(
        provider=profile.provider,
        model=profile.model,
        reasoning_effort=profile.reasoning_effort,
        context_window_tokens=profile.context_window_tokens,
        settings_prompt_dismissed=dismissed,
        endpoint_url=profile.endpoint_url,
        reasoning_start_tag=profile.reasoning_start_tag,
        reasoning_end_tag=profile.reasoning_end_tag,
        profiles=clean_profiles,
    )


def model_supports_reasoning(model: str) -> bool:
    return model_option(model).supports_reasoning()


def reasoning_options_for_model(model: str) -> tuple[str, ...]:
    option = model_option(model)
    return option.reasoning_efforts or ("none",)


def context_options_for_model(model: str) -> tuple[int, ...]:
    return model_option(model).context_windows


def context_window_label(tokens: int) -> str:
    return CONTEXT_LABELS.get(tokens, f"{tokens:,}")


def normalize_local_context_window(raw: object) -> int:
    if isinstance(raw, bool):
        return CONTEXT_256K_TOKENS
    try:
        tokens = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return CONTEXT_256K_TOKENS
    return max(0, min(CONTEXT_1M_TOKENS, tokens))


def _is_space_or_control(ch: str) -> bool:
    return ord(ch) <= 32 or ord(ch) == 127


def _parse_http_endpoint(raw: str):
    """Parse an endpoint, reading a bare ``host[:port]/path`` as an http URL."""
    return urlparse(raw if "://" in raw else f"http://{raw}")


def normalize_local_openai_base_url(endpoint_url: str) -> str:
    cleaned = "".join(ch for ch in (endpoint_url or DEFAULT_LOCAL_OPENAI_ENDPOINT) if not _is_space_or_control(ch))
    parsed = _parse_http_endpoint(cleaned or DEFAULT_LOCAL_OPENAI_ENDPOINT)
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    return urlunparse((parsed.scheme, netloc, path, "", "", ""))


def is_loopback_endpoint(endpoint_url: str) -> bool:
    if not isinstance(endpoint_url, str):
        return False
    raw = endpoint_url.strip()
    return is_loopback_http_url(raw if "://" in raw else f"http://{raw}")


class LocalSetupProblem(NamedTuple):
    """Why a saved local model profile is not used, what to change in Model Settings, and its short label."""

    reason: str
    action: str
    label: str


# A host named in user copy: a DNS name, an IPv4 address or an IPv6 address, nothing else.
_DISPLAYABLE_HOST = re.compile(r"[a-z0-9.-]{1,253}|[0-9a-f:.]{2,45}")


def local_endpoint_problem(settings: ModelSettings) -> LocalSetupProblem | None:
    """Explain why the saved local endpoint is not used, or return None.

    Exegesis sends local model requests only to a loopback endpoint (localhost,
    127.0.0.1 or [::1]); this describes that rule and changes nothing about it.
    It is None for another provider and for a loopback endpoint. At most the
    endpoint's host and port are named, never the rest of the URL.
    """
    if settings.provider != LOCAL_OPENAI_PROVIDER:
        return None
    endpoint = settings.profile_for_provider(LOCAL_OPENAI_PROVIDER).endpoint_url
    if is_loopback_endpoint(endpoint):
        return None
    address = _other_host_endpoint_address(endpoint)
    if address:
        return LocalSetupProblem(
            f"The local endpoint {address} is not a supported local endpoint. "
            "Exegesis sends local model requests only to localhost, 127.0.0.1 or [::1].",
            "Change the local endpoint address in Model Settings to one of these.",
            "Local endpoint not supported",
        )
    return LocalSetupProblem(
        "The local endpoint address is not one Exegesis can use. It must be a plain http or https address on "
        "localhost, 127.0.0.1 or [::1] with a valid port, such as http://127.0.0.1:8080/v1, and no user name, "
        "query or fragment.",
        "Correct the local endpoint address in Model Settings.",
        "Local endpoint not supported",
    )


def local_model_id_problem(settings: ModelSettings) -> LocalSetupProblem | None:
    """Explain a local profile with a loopback endpoint but no model ID, or return None.

    A fresh install starts this way. The local provider needs no API key, so the
    copy asks for the model ID instead.
    """
    if settings.provider != LOCAL_OPENAI_PROVIDER:
        return None
    profile = settings.profile_for_provider(LOCAL_OPENAI_PROVIDER)
    if not is_loopback_endpoint(profile.endpoint_url) or profile.model.strip():
        return None
    return LocalSetupProblem(
        "No local model ID is saved.", "Enter the local model ID in Model Settings.", "Enter a local model ID",
    )


def backend_local_setup_problem(backend: object) -> LocalSetupProblem | None:
    """Why a chat backend's saved local profile is not used (a refused endpoint first, then a missing model ID), or None."""
    settings_reader = getattr(backend, "model_settings", None)
    if not callable(settings_reader):
        return None
    try:
        settings = settings_reader()
    except Exception:
        return None
    if not isinstance(settings, ModelSettings):
        return None
    return local_endpoint_problem(settings) or local_model_id_problem(settings)


def _other_host_endpoint_address(endpoint_url: str) -> str:
    """``host:port`` of a well-formed http(s) endpoint whose host is not a loopback host, or ""."""
    raw = endpoint_url.strip() if isinstance(endpoint_url, str) else ""
    if not raw or "\\" in raw or any(_is_space_or_control(ch) for ch in raw):
        return ""
    try:
        parsed = _parse_http_endpoint(raw)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or host in {"localhost", "127.0.0.1", "::1"}:
        return ""
    if not _DISPLAYABLE_HOST.fullmatch(host):
        return ""
    port = port if port is not None else (443 if parsed.scheme == "https" else 80)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _normalize_local_openai_profile(payload: dict) -> ProviderModelProfile:
    endpoint = payload.get("endpoint_url")
    model = payload.get("model")
    reasoning = payload.get("reasoning_effort")
    start_tag = payload.get("reasoning_start_tag")
    end_tag = payload.get("reasoning_end_tag")
    return ProviderModelProfile(
        provider=LOCAL_OPENAI_PROVIDER,
        model=model.strip() if isinstance(model, str) else DEFAULT_LOCAL_OPENAI_MODEL,
        reasoning_effort=reasoning.strip() if isinstance(reasoning, str) else "",
        context_window_tokens=normalize_local_context_window(payload.get("context_window_tokens")),
        endpoint_url=endpoint.strip() if isinstance(endpoint, str) and endpoint.strip() else DEFAULT_LOCAL_OPENAI_ENDPOINT,
        reasoning_start_tag=start_tag if isinstance(start_tag, str) and start_tag else DEFAULT_REASONING_START_TAG,
        reasoning_end_tag=end_tag if isinstance(end_tag, str) and end_tag else DEFAULT_REASONING_END_TAG,
    )


def _normalize_cloud_context_window(clean_provider: str, option: ModelOption, raw_context: object) -> int:
    if isinstance(raw_context, bool):
        context_window = option.default_context_window
    else:
        try:
            context_window = int(raw_context)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            context_window = option.default_context_window
    if context_window in option.context_windows:
        return context_window
    # Preserve the pricing band when an old OpenAI budget is retired.
    if clean_provider == OPENAI_PROVIDER and CONTEXT_272K_TOKENS < context_window <= option.max_context_tokens:
        return CONTEXT_1M_TOKENS
    return option.default_context_window


def _normalize_cloud_provider_profile(clean_provider: str, payload: dict) -> ProviderModelProfile:
    raw_model = payload.get("model")
    if isinstance(raw_model, str):
        raw_model = _MODEL_REPLACEMENTS.get((clean_provider, raw_model), raw_model)
    model = raw_model if isinstance(raw_model, str) and raw_model in MODEL_CATALOG and MODEL_CATALOG[raw_model].provider == clean_provider else ""
    if not model:
        model = DEFAULT_MODEL_BY_PROVIDER[clean_provider]
    option = MODEL_CATALOG[model]

    raw_reasoning = payload.get("reasoning_effort") if raw_model == model else None
    reasoning_effort = raw_reasoning if isinstance(raw_reasoning, str) and raw_reasoning in reasoning_options_for_model(model) else ""
    if not reasoning_effort:
        reasoning_effort = option.default_reasoning_effort
    if not option.supports_reasoning():
        reasoning_effort = "none"

    context_window = _normalize_cloud_context_window(clean_provider, option, payload.get("context_window_tokens"))
    return ProviderModelProfile(clean_provider, model, reasoning_effort, context_window)


def normalize_provider_profile(provider: str, raw: object) -> ProviderModelProfile:
    payload = raw if isinstance(raw, dict) else {}
    clean_provider = provider if provider in PROVIDER_OPTIONS else MISTRAL_PROVIDER
    if clean_provider == LOCAL_OPENAI_PROVIDER:
        return _normalize_local_openai_profile(payload)
    return _normalize_cloud_provider_profile(clean_provider, payload)


def _profile_payload(profile: ProviderModelProfile) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": profile.model,
        "reasoning_effort": profile.reasoning_effort,
        "context_window_tokens": profile.context_window_tokens,
    }
    if profile.provider == LOCAL_OPENAI_PROVIDER:
        payload.update(
            {
                "endpoint_url": profile.endpoint_url,
                "reasoning_start_tag": profile.reasoning_start_tag,
                "reasoning_end_tag": profile.reasoning_end_tag,
            }
        )
    return payload


def normalize_model_settings(raw: object) -> ModelSettings:
    payload = raw if isinstance(raw, dict) else {}
    schema_version = payload.get("schema_version")
    if schema_version == _MODEL_SETTINGS_SCHEMA_VERSION and isinstance(payload.get("profiles"), dict):
        raw_provider = payload.get("active_provider")
        provider = raw_provider if isinstance(raw_provider, str) and raw_provider in PROVIDER_OPTIONS else MISTRAL_PROVIDER
        raw_profiles = payload.get("profiles") if isinstance(payload.get("profiles"), dict) else {}
        profiles = {
            profile_provider: normalize_provider_profile(profile_provider, raw_profiles.get(profile_provider))
            for profile_provider in PROVIDER_OPTIONS
        }
        dismissed = bool(payload.get("settings_prompt_dismissed"))
        return _settings_from_profile(profiles[provider], dismissed=dismissed, profiles=profiles)

    raw_provider = payload.get("provider")
    raw_model = payload.get("model")
    provider = raw_provider if isinstance(raw_provider, str) and raw_provider in PROVIDER_OPTIONS else ""
    if not provider and isinstance(raw_model, str) and raw_model in MODEL_CATALOG:
        provider = MODEL_CATALOG[raw_model].provider
    if not provider:
        provider = MISTRAL_PROVIDER
    profile = normalize_provider_profile(provider, payload)
    profiles = _default_profiles()
    profiles[provider] = profile
    dismissed = bool(payload.get("settings_prompt_dismissed"))
    return _settings_from_profile(profile, dismissed=dismissed, profiles=profiles)


def load_model_settings(repo_root: Path | None = None) -> ModelSettings:
    settings = load_textual_settings(repo_root)
    if MODEL_SETTINGS_KEY not in settings:
        return default_model_settings_for_provider(LOCAL_OPENAI_PROVIDER)
    return normalize_model_settings(settings.get(MODEL_SETTINGS_KEY))


def save_model_settings(model_settings: ModelSettings, repo_root: Path | None = None) -> None:
    with _SETTINGS_LOCK:
        settings = load_textual_settings(repo_root)
        current = normalize_model_settings(settings.get(MODEL_SETTINGS_KEY))
        profiles = dict(current.profiles or _default_profiles())
        active_profile = ProviderModelProfile(
            provider=model_settings.provider if model_settings.provider in PROVIDER_OPTIONS else MISTRAL_PROVIDER,
            model=model_settings.model,
            reasoning_effort=model_settings.reasoning_effort,
            context_window_tokens=model_settings.context_window_tokens,
            endpoint_url=model_settings.endpoint_url,
            reasoning_start_tag=model_settings.reasoning_start_tag,
            reasoning_end_tag=model_settings.reasoning_end_tag,
        )
        normalized_profile = normalize_provider_profile(active_profile.provider, _profile_payload(active_profile))
        profiles[normalized_profile.provider] = normalized_profile
        settings[MODEL_SETTINGS_KEY] = {
            "schema_version": _MODEL_SETTINGS_SCHEMA_VERSION,
            "active_provider": normalized_profile.provider,
            "settings_prompt_dismissed": bool(model_settings.settings_prompt_dismissed),
            # Keep legacy flat fields during the schema transition so existing tests,
            # diagnostics, and older dev settings readers keep seeing the active profile.
            "provider": normalized_profile.provider,
            "model": normalized_profile.model,
            "reasoning_effort": normalized_profile.reasoning_effort,
            "context_window_tokens": normalized_profile.context_window_tokens,
            "profiles": {provider: _profile_payload(profiles[provider]) for provider in PROVIDER_OPTIONS},
        }
        save_textual_settings(settings, repo_root)


def mark_model_settings_prompt_dismissed(repo_root: Path | None = None) -> ModelSettings:
    current = load_model_settings(repo_root)
    updated = ModelSettings(
        provider=current.provider,
        model=current.model,
        reasoning_effort=current.reasoning_effort,
        context_window_tokens=current.context_window_tokens,
        settings_prompt_dismissed=True,
        endpoint_url=current.endpoint_url,
        reasoning_start_tag=current.reasoning_start_tag,
        reasoning_end_tag=current.reasoning_end_tag,
        profiles=current.profiles,
    )
    save_model_settings(updated, repo_root)
    return updated


__all__ = [
    "CLAUDE_FABLE_MODEL",
    "CLAUDE_HAIKU_MODEL",
    "CLAUDE_MODEL_OPTIONS",
    "CLAUDE_OPUS_MODEL",
    "CLAUDE_PROVIDER",
    "CLAUDE_SONNET_MODEL",
    "CONTEXT_1M_TOKENS",
    "CONTEXT_200K_TOKENS",
    "CONTEXT_256K_TOKENS",
    "CONTEXT_270K_TOKENS",
    "CONTEXT_272K_TOKENS",
    "DEFAULT_CONTEXT_WINDOW_TOKENS",
    "DEFAULT_LOCAL_OPENAI_API_KEY",
    "DEFAULT_LOCAL_OPENAI_ENDPOINT",
    "DEFAULT_LOCAL_OPENAI_MODEL",
    "DEFAULT_MISTRAL_MODEL",
    "DEFAULT_MODEL_BY_PROVIDER",
    "DEFAULT_REASONING_EFFORT",
    "DEFAULT_REASONING_END_TAG",
    "DEFAULT_REASONING_START_TAG",
    "GOOGLE_GEMINI_ARGON_MODEL",
    "GOOGLE_GEMINI_CARBON_MODEL",
    "GOOGLE_GEMINI_HYDROGEN_MODEL",
    "GOOGLE_MODEL_OPTIONS",
    "GOOGLE_PROVIDER",
    "LOCAL_CONTEXT_SNAPS",
    "LOCAL_OPENAI_PROVIDER",
    "MISTRAL_LARGE_4_MODEL",
    "MISTRAL_LARGE_MODEL",
    "MISTRAL_MEDIUM_MODEL",
    "MISTRAL_MODEL_OPTIONS",
    "MISTRAL_PROVIDER",
    "MISTRAL_REASONING_EFFORTS",
    "MISTRAL_SMALL_MODEL",
    "MODEL_CATALOG",
    "MODEL_OPTIONS_BY_PROVIDER",
    "OPENAI_GPT_55_MODEL",
    "OPENAI_MODEL_OPTIONS",
    "OPENAI_PROVIDER",
    "PROVIDER_LABELS",
    "PROVIDER_OPTIONS",
    "ProviderModelProfile",
    "ModelOption",
    "ModelSettings",
    "context_options_for_model",
    "context_window_label",
    "default_model_settings_for_provider",
    "is_loopback_endpoint",
    "load_model_settings",
    "mark_model_settings_prompt_dismissed",
    "model_option",
    "model_options_for_provider",
    "model_supports_reasoning",
    "normalize_local_openai_base_url",
    "normalize_model_settings",
    "normalize_local_context_window",
    "provider_label",
    "provider_profile_from_settings",
    "reasoning_options_for_model",
    "save_model_settings",
]
