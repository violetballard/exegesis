"""Classify provider and SDK failures into fixed, secret-free user copy."""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from exegesis_textual.services.credentials import CredentialStoreError
from exegesis_textual.services.model_run_observer import ModelContextPolicyError
from exegesis_textual.services.model_settings import (
    LOCAL_OPENAI_PROVIDER,
    MISTRAL_PROVIDER,
    is_loopback_endpoint,
    normalize_local_openai_base_url,
    provider_label,
)


CONTEXT_LIMIT_ERROR = "context_limit"


def format_provider_error(
    exc: Exception, *, provider: str = MISTRAL_PROVIDER, for_connection: bool = False, local_endpoint: str = "",
) -> str:
    return describe_provider_error(exc, provider=provider, for_connection=for_connection, local_endpoint=local_endpoint)[0]


def provider_error_kind(exc: Exception, *, provider: str = MISTRAL_PROVIDER) -> str:
    """Return CONTEXT_LIMIT_ERROR for a chat failure that exceeded the context window, else ""."""
    return describe_provider_error(exc, provider=provider)[1]


def describe_provider_error(
    exc: Exception, *, provider: str = MISTRAL_PROVIDER, for_connection: bool = False, local_endpoint: str = "",
) -> tuple[str, str]:
    """Return the fixed user copy for a failure and its structured kind.

    Both come from the same branch, so the Notebook can offer compaction for a
    context-window failure without searching the copy for phrases.
    ``local_endpoint`` is the configured local server URL; a chat request to a
    loopback server that cannot be connected to names its host and port.
    """
    from exegesis_textual.actions.providers import InvalidToolArguments
    from exegesis_textual.workflow.provider_streams import INCOMPLETE_RESPONSE_MESSAGE, ProviderReplyError
    if isinstance(exc, ModelContextPolicyError):
        return str(exc), ""
    if isinstance(exc, (ProviderReplyError, InvalidToolArguments)):
        if for_connection:
            return "The provider did not complete the connection test. Try again.", ""
        return str(exc), ""
    label = provider_label(provider)
    if provider == LOCAL_OPENAI_PROVIDER and not for_connection:
        unreachable = local_server_unreachable_message(exc, local_endpoint)
        if unreachable:
            return unreachable, ""
    raw = str(exc)
    lowered = raw.casefold()
    if any(code in lowered for code in ("insufficient_quota", "billing_hard_limit", "credit balance", "billing_not_active")):
        if for_connection:
            return "The provider account is out of credits or has reached its billing limit. Check the account balance.", ""
        return f"{label} billing or credit quota is exhausted. Check the provider account balance. Compaction will not resolve this account limit.", ""
    if is_rate_limit_error(raw):
        retry_after = retry_after_text(raw)
        retry_line = f"\n\nTry again {retry_after}." if retry_after else "\n\nTry again after the provider rate-limit window resets."
        if for_connection:
            return f"The provider rate limit was reached.{retry_line}\n\nYour API key may still be valid.", ""
        return (
            f"{label} rate limit reached."
            f"{retry_line}\n\n"
            "This request was not completed. Check the provider's rate/quota allowance or wait before trying again."
        ), ""
    if any(code in lowered for code in ("context_length_exceeded", "context length", "context window", "prompt is too long", "input token count exceeds")):
        if for_connection:
            return "The connection test exceeded the context window. Check the selected model and context settings, then try again.", ""
        return (f"{label} context window exceeded.\n\n"
                "Reduce document or basket input, or compact the conversation. Compaction cannot shrink attached documents. "
                "For a local server, also check that its configured context matches Model Settings."), CONTEXT_LIMIT_ERROR
    if provider == LOCAL_OPENAI_PROVIDER and "reasoning_effort" in lowered:
        return "The local server rejected reasoning effort. Clear Local reasoning level in Model Settings and retry.", ""
    if provider == LOCAL_OPENAI_PROVIDER and any(value in lowered for value in ("tool_choice", "tool_calls", "tools")):
        if for_connection:
            return "The local server rejected the connection test settings. Check the server configuration and try again.", ""
        return "The local server rejected tool calling. Choose an OpenAI-compatible server/model with tool support for notebook actions.", ""
    if isinstance(exc, CredentialStoreError):
        return "Secure credential storage is unavailable or locked. Open Model Settings after unlocking your keychain.", ""
    if is_auth_error(raw):
        if for_connection:
            return "The provider rejected this API key.\n\nPaste a valid API key and run Test connection again.", ""
        return (
            f"{label} rejected this API key.\n\n"
            "Open Model Settings, paste a current API key, save it, then run Test connection again."
        ), ""
    if for_connection and is_configuration_error(raw):
        return (
            "The provider rejected the selected model or request settings.\n\n"
            "Choose another model or context/reasoning option in Model Settings, then run Test connection again."
        ), ""
    if for_connection:
        return "The connection test failed. Check the network and your connection settings, then try again.", ""
    return INCOMPLETE_RESPONSE_MESSAGE, ""


def local_server_unreachable_message(exc: Exception, endpoint_url: str) -> str:
    """The copy for a loopback server that could not be connected to, or "".

    Only the host and port of a loopback endpoint are named; the path, any
    other part of the URL and the exception text never reach the copy.
    """
    if not _connection_failed(exc) or not is_loopback_endpoint(endpoint_url):
        return ""
    parsed = urlparse(normalize_local_openai_base_url(endpoint_url))
    host = parsed.hostname
    try:
        port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    except ValueError:
        return ""
    if not host or port is None:
        return ""
    address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return (
        f"Exegesis could not connect to the local model server at {address}. No request was sent.\n\n"
        "Start the server, or check the local endpoint in Model Settings, then try again."
    )


# The provider SDKs connect through httpx or its httpx2 fork (and their httpcore
# transports); each names the failure to open a connection ConnectError.
_CONNECT_ERROR_MODULES = frozenset({"httpx", "httpx2", "httpcore", "httpcore2"})


def _connection_failed(exc: BaseException) -> bool:
    """Whether the failure, or an exception it was raised from, is a refused or failed connect.

    A timeout is not a connect failure here, and neither is a server that
    accepted the connection and then failed.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError) or any(
            cls.__name__ == "ConnectError" and cls.__module__.split(".")[0] in _CONNECT_ERROR_MODULES
            for cls in type(current).__mro__
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def is_rate_limit_error(raw: str) -> bool:
    lowered = raw.casefold()
    return "429" in lowered or "rate limit" in lowered or "rate_limit" in lowered


def is_auth_error(raw: str) -> bool:
    lowered = raw.casefold()
    return any(
        marker in lowered
        for marker in ("401", "unauthorized", "invalid api key", "invalid_api_key", "api_key_invalid")
    )


def is_configuration_error(raw: str) -> bool:
    lowered = raw.casefold()
    return (
        "400" in lowered
        or "404" in lowered
        or "invalid_request" in lowered
        or "not_found" in lowered
        or "model_not_found" in lowered
        or ("model" in lowered and ("invalid" in lowered or "not found" in lowered or "does not exist" in lowered))
    )


def retry_after_text(raw: str) -> str:
    json_match = re.search(r"(\{.*\})", raw, flags=re.DOTALL)
    if json_match:
        try:
            payload = json.loads(json_match.group(1))
        except json.JSONDecodeError:
            payload = {}
        retry_after = payload.get("retry_after") or payload.get("retryAfter")
        if retry_after is not None:
            try:
                seconds = int(float(retry_after))
            except (TypeError, ValueError):
                seconds = 0
            if seconds > 0:
                if seconds >= 60:
                    minutes = max(1, round(seconds / 60))
                    return f"in about {minutes} minute{'s' if minutes != 1 else ''}"
                return f"in about {seconds} second{'s' if seconds != 1 else ''}"
    retry_match = re.search(r"retry[_ -]?after[\"':= ]+([0-9]+)", raw, flags=re.IGNORECASE)
    if retry_match:
        seconds = int(retry_match.group(1))
        if seconds >= 60:
            minutes = max(1, round(seconds / 60))
            return f"in about {minutes} minute{'s' if minutes != 1 else ''}"
        return f"in about {seconds} second{'s' if seconds != 1 else ''}"
    return ""
