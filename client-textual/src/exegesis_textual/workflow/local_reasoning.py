"""Loopback OpenAI-compatible client setup and local reasoning-tag parsing."""
from __future__ import annotations

from exegesis_engine.services.policy_gate import LOOPBACK_IP_ADDRESSES, is_loopback_http_url
from exegesis_textual.services.model_run_observer import ModelContextPolicyError
from exegesis_textual.services.model_settings import ModelSettings, normalize_local_openai_base_url


_LOOPBACK_TRANSPORT_REFUSAL = "Could not verify a loopback model connection. No request was sent."


def local_openai_http_client():
    from openai import DefaultAsyncHttpxClient

    # This client serves one completion, including any SDK retry using its pool.
    verified = False

    async def verify_peer(event, details):
        nonlocal verified
        if event == "connection.connect_tcp.started":
            verified = False
        if event in ("http11.send_request_headers.started", "http2.send_request_headers.started") and not verified:
            raise ModelContextPolicyError(_LOOPBACK_TRANSPORT_REFUSAL)
        if event != "connection.connect_tcp.complete":
            return
        # HTTPCore awaits this trace on the connected stream before TLS or HTTP writes.
        stream = details["return_value"]
        verified = False
        try:
            peer = stream.get_extra_info("server_addr")
            verified = isinstance(peer, tuple) and bool(peer) and peer[0] in LOOPBACK_IP_ADDRESSES
        finally:
            if not verified:
                await stream.aclose()
        if not verified:
            raise ModelContextPolicyError(_LOOPBACK_TRANSPORT_REFUSAL)

    async def verify_request(request):
        if not is_loopback_http_url(str(request.url)):
            raise ModelContextPolicyError(_LOOPBACK_TRANSPORT_REFUSAL)
        request.extensions["trace"] = verify_peer

    return DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False, event_hooks={"request": [verify_request]})


def local_openai_client(settings: ModelSettings, api_key: str, http_client):
    from openai import AsyncOpenAI

    # Loopback servers may be unauthenticated; never inherit cloud credentials.
    return AsyncOpenAI(
        api_key=api_key.strip(), admin_api_key="", organization="", project="",
        _enforce_credentials=False,
        base_url=normalize_local_openai_base_url(settings.endpoint_url), http_client=http_client,
    )


def local_openai_headers(api_key: str):
    from openai import Omit

    key = api_key.strip()
    return {
        "Authorization": f"Bearer {key}" if key else Omit(),
        "OpenAI-Organization": Omit(), "OpenAI-Project": Omit(),
    }


def local_reasoning_content(value: object) -> str:
    for name in ("reasoning", "reasoning_content"):
        text = value.get(name) if isinstance(value, dict) else getattr(value, name, None)
        if isinstance(text, str) and text:
            return text
    return ""


def parse_local_reasoning_text(text: str, settings: ModelSettings) -> tuple[str, str]:
    state = {
        "buffer": "",
        "in_reasoning": False,
        "start": settings.reasoning_start_tag or "<think>",
        "end": settings.reasoning_end_tag or "</think>",
    }
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    for kind, value in consume_local_reasoning_delta(text, state):
        if kind == "reasoning":
            reasoning_parts.append(value)
        else:
            text_parts.append(value)
    for kind, value in flush_local_reasoning(state):
        if kind == "reasoning":
            reasoning_parts.append(value)
        else:
            text_parts.append(value)
    return "".join(text_parts), "".join(reasoning_parts)


def safe_reasoning_holdback(buffer: str, marker: str) -> int:
    max_len = min(len(buffer), max(0, len(marker) - 1))
    for size in range(max_len, 0, -1):
        if marker.startswith(buffer[-size:]):
            return size
    return 0


def consume_local_reasoning_delta(text: str, state: dict[str, object]) -> list[tuple[str, str]]:
    state["buffer"] = str(state.get("buffer") or "") + text
    start = str(state.get("start") or "<think>")
    end = str(state.get("end") or "</think>")
    output: list[tuple[str, str]] = []
    while True:
        buffer = str(state.get("buffer") or "")
        if not buffer:
            break
        if bool(state.get("in_reasoning")):
            index = buffer.find(end)
            if index >= 0:
                output.append(("reasoning", buffer[:index]))
                state["buffer"] = buffer[index + len(end) :]
                state["in_reasoning"] = False
                continue
            holdback = safe_reasoning_holdback(buffer, end)
            flush = buffer[:-holdback] if holdback else buffer
            state["buffer"] = buffer[-holdback:] if holdback else ""
            if flush:
                output.append(("reasoning", flush))
            break
        index = buffer.find(start)
        if index >= 0:
            output.append(("text", buffer[:index]))
            state["buffer"] = buffer[index + len(start) :]
            state["in_reasoning"] = True
            continue
        holdback = safe_reasoning_holdback(buffer, start)
        flush = buffer[:-holdback] if holdback else buffer
        state["buffer"] = buffer[-holdback:] if holdback else ""
        if flush:
            output.append(("text", flush))
        break
    return output


def flush_local_reasoning(state: dict[str, object]) -> list[tuple[str, str]]:
    buffer = str(state.get("buffer") or "")
    state["buffer"] = ""
    if not buffer:
        return []
    return [("reasoning" if bool(state.get("in_reasoning")) else "text", buffer)]
