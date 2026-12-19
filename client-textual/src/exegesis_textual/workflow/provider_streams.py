"""Current SDK streaming contracts and opaque, provider-owned assistant replay."""
from __future__ import annotations

import inspect
import json
from copy import deepcopy
from dataclasses import replace

from exegesis_textual.actions.providers import (
    InvalidToolArguments, claude_tools_from_specs, google_tools_from_specs,
    mistral_tools_from_specs, parse_tool_arguments, tool_call_request_from_mistral,
    tool_call_request_from_claude, tool_call_request_from_google, tool_call_request_from_openai,
)

OUTPUT_LIMIT = 16_384
TEST_OUTPUT_LIMIT = 2_048
INCOMPLETE_RESPONSE_MESSAGE = "The response did not finish. Please try again."
MULTIPLE_ACTIONS_MESSAGE = "The provider requested multiple actions. No action ran; ask for one action at a time."
LOCAL_MULTIPLE_ACTIONS_MESSAGE = "The local model requested multiple actions. Ask for one action at a time."
LOCAL_LENGTH_MESSAGE = (
    "The local model reached its generation limit before finishing. "
    "Shorten the request or check the server's context and output settings."
)


class ProviderReplyError(RuntimeError):
    pass


def replay(settings, native, text="", *, model=None, response_id=None):
    return {"role": "assistant", "content": text, "model": model or "unknown", "id": response_id,
            "_exegesis_provider": settings.provider, "_exegesis_model": settings.model,
            "_exegesis_native": deepcopy(native)}


def reported_stream_identity(chunks):
    """Return the model and response id only when every chunk that reports one agrees."""
    def unique(key):
        values = {chunk[key].strip() for chunk in chunks if isinstance(chunk, dict)
                  and isinstance(chunk.get(key), str) and chunk[key].strip()}
        return next(iter(values)) if len(values) == 1 else None
    return unique("model"), unique("id")


def local_stream_replay(settings, chunks, text):
    """Normalize reported identity, retaining every original streaming chunk."""
    model, response_id = reported_stream_identity(chunks)
    return replay(settings, chunks, text, model=model, response_id=response_id)


class _IndexedToolCallAssembler:
    """Join OpenAI-compatible tool-call deltas that arrive in fragments keyed by index."""

    def __init__(self, backend):
        self._backend = backend
        self.entries = {}

    def add(self, delta):
        for position, fragment in enumerate(self._backend._raw_tool_calls(delta)):
            raw = self._backend._dump_provider_model(fragment)
            if not isinstance(raw, dict):
                continue
            index = raw.get("index")
            entry = self.entries.setdefault(position if index is None else index,
                                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            entry["id"] = raw.get("id") or entry["id"]
            function = raw.get("function") or {}
            name = function.get("name")
            # Some providers repeat the complete name on every fragment.
            if name and str(name) != entry["function"]["name"]:
                entry["function"]["name"] += str(name)
            arguments = function.get("arguments")
            if arguments is not None:
                entry["function"]["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments)

    def requests(self, convert):
        """Validate every assembled call; any unreadable call refuses the whole reply."""
        calls = []
        for raw in self.entries.values():
            parse_tool_arguments(raw["function"]["arguments"])
            call = convert(raw)
            if call is None:
                raise InvalidToolArguments()
            calls.append(call)
        return calls


def native_content(message, provider):
    if isinstance(message, dict) and message.get("_exegesis_provider") == provider:
        return message.get("_exegesis_native")
    return None


def bind_replay(call, saved):
    return replace(call, raw_provider_content={"call": call.raw_provider_content, "_exegesis_replay": saved, "_exegesis_tool_name": call.tool_name})


async def close_sdk(client, *, google=False):
    target = getattr(client, "aio", None) if google else client
    close = getattr(target, "aclose" if google else "close", None)
    if callable(close):
        result = close()
        if inspect.isawaitable(result):
            await result


def claude_kwargs(backend, settings, system, messages, tools, limit):
    kwargs = {"model": settings.model, "system": system, "messages": backend._claude_messages(messages),
              "max_tokens": limit, "output_config": {"effort": settings.reasoning_effort},
              "thinking": {"type": "adaptive", "display": "summarized",
                           "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
              "extra_headers": {"anthropic-beta": "thinking-binding-controls-2026-08-01"}}
    if tools:
        kwargs.update(tools=claude_tools_from_specs(tools), tool_choice={"type": "auto", "disable_parallel_tool_use": True})
    return kwargs


def google_config(settings, system, tools, limit):
    config = {"system_instruction": system, "max_output_tokens": limit,
              "automatic_function_calling": {"disable": True},
              "thinking_config": {"include_thoughts": True}}
    if settings.reasoning_effort == "xhigh":
        # GenerateContent accepts XHIGH, but the pinned SDK predates its enum.
        config["http_options"] = {"extra_body": {"generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}}}}
    else:
        config["thinking_config"]["thinking_level"] = settings.reasoning_effort
    if tools:
        config["tools"] = google_tools_from_specs(tools)
    return config


def openai_kwargs(backend, settings, system, messages, tools, limit):
    kwargs = {"model": settings.model, "instructions": system, "input": backend._openai_responses_input(messages),
              "max_output_tokens": limit, "reasoning": {"effort": settings.reasoning_effort, "summary": "auto"},
              "store": False, "include": ["reasoning.encrypted_content"]}
    if tools:
        kwargs.update(tools=backend._openai_responses_tools(tools), tool_choice="auto", parallel_tool_calls=False)
    return kwargs


def terminal_events(settings, native, text, calls, *, model=None, response_id=None,
                    multiple_actions_message=MULTIPLE_ACTIONS_MESSAGE):
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    saved = replay(settings, native, text, model=model, response_id=response_id)
    if len(calls) > 1:
        raise ProviderReplyError(multiple_actions_message)
    if calls:
        yield ChatEvent(kind="tool_call", tool_call=bind_replay(calls[0], saved), replay_content=saved)
    else:
        yield ChatEvent(kind="assistant_done", replay_content=saved)


async def stream_claude(backend, *, chat_slug, settings, api_key, system_prompt, messages, tools, max_tokens=OUTPUT_LIMIT):
    from anthropic import AsyncAnthropic
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    kwargs = provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens)
    client = AsyncAnthropic(api_key=api_key, base_url="https://api.anthropic.com", max_retries=0, timeout=180)
    blocks, arguments, text, calls = {}, {}, [], []
    completed = False
    model = response_id = None
    try:
        async with client.messages.stream(**kwargs) as stream:
            backend._streams[chat_slug] = stream
            async for event in stream:
                data = backend._dump_provider_model(event)
                kind = data.get("type")
                index = data.get("index", 0)
                if kind == "message_start":
                    model, response_id = data.get("message", {}).get("model"), data.get("message", {}).get("id")
                elif kind == "content_block_start":
                    blocks[index] = deepcopy(data["content_block"])
                elif kind == "content_block_delta":
                    delta = data.get("delta", {})
                    block = blocks.setdefault(index, {})
                    if delta.get("type") == "text_delta":
                        value = delta.get("text", "")
                        block["text"] = block.get("text", "") + value
                        text.append(value)
                        yield ChatEvent(kind="assistant_delta", text=value)
                    elif delta.get("type") == "thinking_delta":
                        value = delta.get("thinking", "")
                        block["thinking"] = block.get("thinking", "") + value
                        yield ChatEvent(kind="reasoning_delta", text=value)
                    elif delta.get("type") == "signature_delta":
                        block["signature"] = block.get("signature", "") + delta.get("signature", "")
                    elif delta.get("type") == "input_json_delta":
                        arguments[index] = arguments.get(index, "") + delta.get("partial_json", "")
                elif kind == "message_delta" and data.get("delta", {}).get("stop_reason") in {"max_tokens", "refusal"}:
                    raise ProviderReplyError("Claude did not complete this response. It reached an output limit or declined the request.")
                elif kind == "message_stop":
                    completed = True
                elif kind == "error":
                    raise ProviderReplyError(INCOMPLETE_RESPONSE_MESSAGE)
        if not completed:
            raise ProviderReplyError(INCOMPLETE_RESPONSE_MESSAGE)
        for index, block in sorted(blocks.items()):
            if index in arguments:
                block["input"] = parse_tool_arguments(arguments[index])
            call = tool_call_request_from_claude(block)
            if call:
                calls.append(call)
            elif isinstance(block, dict) and block.get("type") == "tool_use":
                raise InvalidToolArguments()
        for event in terminal_events(settings, {"content": list(blocks.values())}, "".join(text), calls, model=model, response_id=response_id):
            yield event
    finally:
        backend._streams.pop(chat_slug, None)
        await close_sdk(client)


async def stream_google(backend, *, chat_slug, settings, api_key, system_prompt, messages, tools, max_tokens=OUTPUT_LIMIT):
    from google import genai
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    kwargs = provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens)
    client = genai.Client(api_key=api_key, vertexai=False,
        http_options={"base_url": "https://generativelanguage.googleapis.com", "api_version": "v1beta"})
    parts, text, calls = [], [], []
    completed = False
    model = response_id = None
    try:
        stream = client.aio.models.generate_content_stream(**kwargs)
        if inspect.isawaitable(stream):
            stream = await stream
        backend._streams[chat_slug] = stream
        async for chunk in stream:
            data = backend._dump_provider_model(chunk)
            model = data.get("model_version") or data.get("modelVersion") or model
            response_id = data.get("response_id") or response_id
            candidate = (data.get("candidates") or [{}])[0]
            reason = str(candidate.get("finish_reason") or candidate.get("finishReason") or "")
            if reason and reason not in {"STOP", "FinishReason.STOP"}:
                raise ProviderReplyError("Gemini did not complete this response. Check the output budget or rephrase the request.")
            completed = completed or reason in {"STOP", "FinishReason.STOP"}
            for part in candidate.get("content", {}).get("parts", []):
                parts.append(deepcopy(part))
                call = tool_call_request_from_google(part)
                if call:
                    calls.append(call)
                elif isinstance(part, dict) and ("functionCall" in part or "function_call" in part):
                    raise InvalidToolArguments()
                elif part.get("text"):
                    value = part["text"]
                    if not part.get("thought"):
                        text.append(value)
                    yield ChatEvent(kind="reasoning_delta" if part.get("thought") else "assistant_delta", text=value)
        if not completed:
            raise ProviderReplyError(INCOMPLETE_RESPONSE_MESSAGE)
        for event in terminal_events(settings, {"parts": parts}, "".join(text), calls, model=model, response_id=response_id):
            yield event
    finally:
        backend._streams.pop(chat_slug, None)
        await close_sdk(client, google=True)


async def stream_openai(backend, *, chat_slug, settings, api_key, system_prompt, messages, tools, max_tokens=OUTPUT_LIMIT):
    from openai import AsyncOpenAI
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    kwargs = provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens)
    client = AsyncOpenAI(api_key=api_key, base_url="https://api.openai.com/v1", max_retries=0, timeout=180)
    items, text = [], []
    final = {}
    try:
        stream = await client.responses.create(**kwargs, stream=True)
        backend._streams[chat_slug] = stream
        async for event in stream:
            data = backend._dump_provider_model(event)
            kind = data.get("type", "")
            if kind == "response.output_text.delta":
                text.append(data.get("delta", ""))
                yield ChatEvent(kind="assistant_delta", text=data.get("delta", ""))
            elif "reasoning" in kind and kind.endswith(".delta"):
                yield ChatEvent(kind="reasoning_delta", text=data.get("delta", ""))
            elif kind == "response.output_item.done":
                items.append(data["item"])
            elif kind == "response.completed":
                final = data.get("response", {})
            elif kind in {"response.incomplete", "response.failed", "error"}:
                raise ProviderReplyError("OpenAI did not complete this response. Check the output budget or retry the request.")
        if not final:
            raise ProviderReplyError(INCOMPLETE_RESPONSE_MESSAGE)
        output = final.get("output") or items
        calls = []
        for item in output:
            call = tool_call_request_from_openai(item)
            if call is not None:
                calls.append(call)
            elif isinstance(item, dict) and item.get("type") in {"function_call", "function"}:
                raise InvalidToolArguments()
        for event in terminal_events(settings, {"output": output}, "".join(text), calls, model=final.get("model"), response_id=final.get("id")):
            yield event
    finally:
        backend._streams.pop(chat_slug, None)
        await close_sdk(client)


def mistral_messages(backend, messages):
    result = []
    for message in messages:
        native = native_content(message, "mistral")
        if native is not None:
            result.append({"role": "assistant", **native})
        else:
            result.append({key: value for key, value in message.items()
                           if key in {"role", "content", "tool_calls", "tool_call_id", "name"}})
    return result


def provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens):
    if settings.provider == "local_openai":
        return backend._local_openai_chat_kwargs(
            settings, messages, tools, max_tokens=max_tokens, stream=True, system_prompt=system_prompt
        )
    if settings.provider != "mistral":
        system, conversation = backend._provider_system_and_messages(system_prompt, messages)
        if settings.provider == "claude":
            return claude_kwargs(backend, settings, system, conversation, tools, max_tokens)
        if settings.provider == "openai":
            return openai_kwargs(backend, settings, system, conversation, tools, max_tokens)
        if settings.provider == "google":
            return {"model": settings.model, "contents": backend._google_contents(conversation),
                    "config": google_config(settings, system, tools, max_tokens)}
        raise ValueError("Unsupported model provider")
    kwargs = {"model": settings.model, "messages": mistral_messages(backend, messages),
              "max_tokens": max_tokens, "reasoning_effort": settings.provider_payload_reasoning_effort(),
              "tool_choice": "auto" if tools else "none"}
    clean_system = system_prompt.strip()
    first_content = (
        str(kwargs["messages"][0].get("content") or "").strip()
        if kwargs["messages"] and kwargs["messages"][0].get("role") == "system"
        else ""
    )
    if clean_system and first_content != clean_system:
        kwargs["messages"].insert(0, {"role": "system", "content": system_prompt})
    if tools:
        kwargs.update(tools=mistral_tools_from_specs(tools), parallel_tool_calls=False)
    return kwargs


async def stream_mistral(backend, *, chat_slug, settings, api_key, system_prompt, messages, tools, max_tokens=OUTPUT_LIMIT):
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    client = backend._get_client(api_key)
    kwargs = provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens)
    parts, text, assembled = [], [], _IndexedToolCallAssembler(backend)
    completed = False
    model = response_id = None
    try:
        stream = await client.chat.stream_async(**kwargs)
        backend._streams[chat_slug] = stream
        async with stream:
            async for event in stream:
                data = getattr(event, "data", None)
                model = getattr(data, "model", None) or model
                response_id = getattr(data, "id", None) or response_id
                for choice in getattr(data, "choices", ()) or ():
                    delta = getattr(choice, "delta", None)
                    parsed = backend._parse_content(getattr(delta, "content", None))
                    raw_content = getattr(delta, "content", None)
                    raw_parts = [{"type": "text", "text": raw_content}] if isinstance(raw_content, str) else [backend._dump_provider_model(part) for part in (raw_content or [])]
                    for part in raw_parts:
                        if isinstance(part, dict) and part.get("type") == "thinking" and parts and parts[-1].get("type") == "thinking":
                            parts[-1].setdefault("thinking", []).extend(part.get("thinking") or [])
                            if part.get("signature"):
                                parts[-1]["signature"] = parts[-1].get("signature", "") + part["signature"]
                            if "closed" in part:
                                parts[-1]["closed"] = part["closed"]
                        elif isinstance(part, dict):
                            parts.append(deepcopy(part))
                    if parsed.reasoning:
                        yield ChatEvent(kind="reasoning_delta", text=parsed.reasoning)
                    if parsed.text:
                        text.append(parsed.text)
                        yield ChatEvent(kind="assistant_delta", text=parsed.text)
                    assembled.add(delta)
                    if getattr(choice, "finish_reason", None) == "length":
                        raise ProviderReplyError("Mistral reached the per-response output limit. Reduce reasoning or split the request.")
                    completed = completed or bool(getattr(choice, "finish_reason", None))
        if not completed:
            raise ProviderReplyError(INCOMPLETE_RESPONSE_MESSAGE)
        native = {"content": parts}
        if assembled.entries:
            native["tool_calls"] = list(assembled.entries.values())
        calls = assembled.requests(tool_call_request_from_mistral)
        for event in terminal_events(settings, native, "".join(text), calls, model=model, response_id=response_id):
            yield event
    finally:
        backend._streams.pop(chat_slug, None)


def _local_text_events(pieces, answer, structured_reasoning_seen):
    from exegesis_textual.workflow.mistral_chat import ChatEvent
    for kind, value in pieces:
        # Structured reasoning fields win over tag-parsed reasoning in content.
        if kind == "reasoning" and value and not structured_reasoning_seen:
            yield ChatEvent(kind="reasoning_delta", text=value)
        elif kind == "text" and value:
            answer.append(value)
            yield ChatEvent(kind="assistant_delta", text=value)


async def stream_local_openai(backend, *, chat_slug, settings, api_key, system_prompt, messages, tools, max_tokens=None):
    from exegesis_textual.workflow.local_reasoning import local_openai_http_client
    from exegesis_textual.workflow.mistral_chat import PROVIDER_REPLY_MAX_TOKENS, ChatEvent
    kwargs = provider_request_kwargs(backend, settings, system_prompt, messages, tools, max_tokens or PROVIDER_REPLY_MAX_TOKENS)
    parser_state = {"buffer": "", "in_reasoning": False,
                    "start": settings.reasoning_start_tag or "<think>", "end": settings.reasoning_end_tag or "</think>"}
    chunks, text, assembled = [], [], _IndexedToolCallAssembler(backend)
    structured_reasoning_seen = False
    http_client = local_openai_http_client()
    try:
        client = backend._local_openai_client(settings, api_key, http_client)
        stream = await client.chat.completions.create(**kwargs, extra_headers=backend._local_openai_headers(api_key))
        backend._streams[chat_slug] = stream
        async for chunk in stream:
            chunks.append(backend._dump_provider_model(chunk))
            for choice in getattr(chunk, "choices", None) or []:
                delta = getattr(choice, "delta", None)
                reasoning = backend._local_reasoning_content(delta)
                if reasoning:
                    structured_reasoning_seen = True
                    yield ChatEvent(kind="reasoning_delta", text=reasoning)
                assembled.add(delta)
                content = getattr(delta, "content", "") if delta is not None else ""
                for event in _local_text_events(backend._consume_local_reasoning_delta(str(content or ""), parser_state),
                                                text, structured_reasoning_seen):
                    yield event
                if getattr(choice, "finish_reason", None) == "length":
                    raise ProviderReplyError(LOCAL_LENGTH_MESSAGE)
        for event in _local_text_events(backend._flush_local_reasoning(parser_state), text, structured_reasoning_seen):
            yield event
        model, response_id = reported_stream_identity(chunks)
        calls = assembled.requests(tool_call_request_from_openai)
        for event in terminal_events(settings, chunks, "".join(text), calls, model=model, response_id=response_id,
                                     multiple_actions_message=LOCAL_MULTIPLE_ACTIONS_MESSAGE):
            yield event
    finally:
        backend._streams.pop(chat_slug, None)
        await http_client.aclose()
