"""Cross-provider replay and message conversion, and legacy Mistral chunk normalization."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from exegesis_textual.actions.registry import ProviderToolSpec


@dataclass(frozen=True)
class ParsedContent:
    text: str = ""
    reasoning: str = ""
    replay_parts: tuple[object, ...] = ()


def provider_system_and_messages(
    system_prompt: str,
    messages: list[dict[str, object]],
) -> tuple[str, list[dict[str, object]]]:
    system_parts: list[str] = []
    conversation: list[dict[str, object]] = []
    for message in messages:
        role = str(message.get("role") or "")
        if role == "system":
            text = content_to_text(message.get("content"))
            if text:
                system_parts.append(text)
            continue
        conversation.append(dict(message))
    clean_system = system_prompt.strip()
    if clean_system and (not system_parts or system_parts[0].strip() != clean_system):
        system_parts.insert(0, clean_system)
    return "\n\n".join(system_parts), conversation


def claude_messages(conversation: list[dict[str, object]]) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    for message in conversation:
        role = str(message.get("role") or "user")
        provider_content = message_provider_content(message)
        from exegesis_textual.workflow.provider_streams import native_content
        native = native_content(provider_content, "claude")
        if role == "assistant" and isinstance(native, dict) and isinstance(native.get("content"), list):
            payload.append({"role": "assistant", "content": native["content"]})
            continue
        if role == "tool":
            call_id = provider_content_tool_call_id(provider_content) or "tool_result"
            payload.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": content_to_text(message.get("content")),
                        }
                    ],
                }
            )
            continue
        tool_blocks = claude_tool_use_blocks(provider_content)
        if role == "assistant" and tool_blocks:
            payload.append({"role": "assistant", "content": tool_blocks})
            continue
        content = content_to_text(message.get("content"))
        if not content:
            continue
        payload.append({"role": "assistant" if role == "assistant" else "user", "content": content})
    return payload or [{"role": "user", "content": "Hello."}]


def google_contents(conversation: list[dict[str, object]]) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    for message in conversation:
        role = str(message.get("role") or "user")
        provider_content = message_provider_content(message)
        from exegesis_textual.workflow.provider_streams import native_content
        native = native_content(provider_content, "google")
        if role == "assistant" and isinstance(native, dict) and isinstance(native.get("parts"), list):
            payload.append({"role": "model", "parts": native["parts"]})
            continue
        if role == "tool":
            payload.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "id": provider_content_tool_call_id(provider_content),
                                "name": provider_content_tool_name(provider_content) or "tool_result",
                                "response": {"result": content_to_text(message.get("content"))},
                            }
                        }
                    ],
                }
            )
            continue
        function_parts = google_function_call_parts(provider_content)
        if role == "assistant" and function_parts:
            payload.append({"role": "model", "parts": function_parts})
            continue
        content = content_to_text(message.get("content"))
        if not content:
            continue
        payload.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": content}]})
    return payload or [{"role": "user", "parts": [{"text": "Hello."}]}]


def openai_responses_input(conversation: list[dict[str, object]]) -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    for message in conversation:
        role = str(message.get("role") or "user")
        provider_content = message_provider_content(message)
        from exegesis_textual.workflow.provider_streams import native_content
        native = native_content(provider_content, "openai")
        if role == "assistant" and isinstance(native, dict) and isinstance(native.get("output"), list):
            payload.extend(native["output"])
            continue
        if role == "tool":
            call_id = provider_content_tool_call_id(provider_content) or f"exegesis-tool-{len(payload) + 1}"
            payload.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": content_to_text(message.get("content")),
                }
            )
            continue
        function_calls = openai_function_call_items(provider_content)
        if role == "assistant" and function_calls:
            payload.extend(function_calls)
            continue
        content = content_to_text(message.get("content"))
        if not content:
            continue
        payload.append({"role": "assistant" if role == "assistant" else "user", "content": content})
    return payload or [{"role": "user", "content": "Hello."}]


def openai_responses_tools(specs: tuple[ProviderToolSpec, ...] | list[ProviderToolSpec]) -> list[dict[str, Any]]:
    # Responses otherwise promotes optional arguments to required fields.
    return [
        {
            "type": "function",
            "name": spec.name,
            "description": spec.description,
            "parameters": deepcopy(spec.parameters),
            "strict": False,
        }
        for spec in specs
    ]


def local_openai_messages(messages: list[dict[str, object]], *, system_prompt: str = "") -> list[dict[str, object]]:
    payload: list[dict[str, object]] = []
    clean_system = system_prompt.strip()
    if clean_system:
        first_system = (
            content_to_text(messages[0].get("content")).strip()
            if messages and str(messages[0].get("role") or "") == "system"
            else ""
        )
        if first_system != clean_system:
            payload.append({"role": "system", "content": clean_system})
    for message in messages:
        role = str(message.get("role") or "user")
        provider_content = message_provider_content(message)
        if role == "tool":
            payload.append(
                {
                    "role": "tool",
                    "tool_call_id": provider_content_tool_call_id(provider_content) or "tool_result",
                    "content": content_to_text(message.get("content")),
                }
            )
            continue
        tool_calls = openai_chat_tool_calls(provider_content)
        if role == "assistant" and tool_calls:
            payload.append(
                {
                    "role": "assistant",
                    "content": content_to_text(message.get("content")) or None,
                    "tool_calls": tool_calls,
                }
            )
            continue
        content = content_to_text(message.get("content"))
        if not content:
            continue
        if role == "system" and len(payload) == 1 and payload[0]["role"] == "system":
            payload[0]["content"] = f"{payload[0]['content']}\n\n{content}"
            continue
        payload.append({"role": role, "content": content})
    return payload or [{"role": "user", "content": "Hello."}]


def content_to_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        text = content.get("text") or content.get("content")
        if isinstance(text, str):
            return text
    return str(content)


def message_provider_content(message: dict[str, object]) -> object:
    return message.get("provider_content") if message.get("provider_content") is not None else message


def provider_content_tool_call_id(provider_content: object) -> str | None:
    if not isinstance(provider_content, dict):
        return None
    call_id = provider_content.get("tool_call_id") or provider_content.get("call_id")
    if call_id:
        return str(call_id)
    tool_calls = provider_content.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        first = tool_calls[0]
        if isinstance(first, dict):
            raw_id = first.get("id") or first.get("call_id")
            return str(raw_id) if raw_id else None
    return None


def provider_content_tool_name(provider_content: object) -> str | None:
    if not isinstance(provider_content, dict):
        return None
    name = provider_content.get("name")
    if name:
        return str(name)
    tool_calls = provider_content.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        first = tool_calls[0]
        if isinstance(first, dict):
            function = first.get("function")
            if isinstance(function, dict) and function.get("name"):
                return str(function["name"])
    return None


def openai_chat_tool_calls(provider_content: object) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    for call in provider_content_tool_calls(provider_content):
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str):
            continue
        raw_arguments = function.get("arguments")
        arguments = raw_arguments if isinstance(raw_arguments, str) else json.dumps(json_arguments(raw_arguments))
        calls.append(
            {
                "id": str(call.get("id") or call.get("call_id") or f"call_{len(calls) + 1}"),
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return calls


def claude_tool_use_blocks(provider_content: object) -> list[dict[str, object]]:
    if not isinstance(provider_content, dict):
        return []
    blocks: list[dict[str, object]] = []
    for call in provider_content_tool_calls(provider_content):
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str):
            continue
        blocks.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or call.get("call_id") or f"toolu_{len(blocks) + 1}"),
                "name": name,
                "input": json_arguments(function.get("arguments")),
            }
        )
    return blocks


def google_function_call_parts(provider_content: object) -> list[dict[str, object]]:
    parts: list[dict[str, object]] = []
    for call in provider_content_tool_calls(provider_content):
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str):
            continue
        parts.append({"functionCall": {"name": name, "args": json_arguments(function.get("arguments"))}})
    return parts


def openai_function_call_items(provider_content: object) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for call in provider_content_tool_calls(provider_content):
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str):
            continue
        items.append(
            {
                "type": "function_call",
                "call_id": str(call.get("id") or call.get("call_id") or f"call_{len(items) + 1}"),
                "name": name,
                "arguments": function.get("arguments") if isinstance(function.get("arguments"), str) else json.dumps(json_arguments(function.get("arguments"))),
            }
        )
    return items


def provider_content_tool_calls(provider_content: object) -> list[dict[str, object]]:
    if not isinstance(provider_content, dict):
        return []
    raw_calls = provider_content.get("tool_calls")
    if isinstance(raw_calls, list):
        return [dict(call) for call in raw_calls if isinstance(call, dict)]
    return []


def json_arguments(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw}
        return dict(payload) if isinstance(payload, dict) else {"value": payload}
    return {"value": str(raw)}


def dump_provider_model(value: object) -> object:
    if value is None:
        return None
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json", exclude_none=True, warnings=False)
        except TypeError:
            return model_dump()
    if isinstance(value, (dict, list, str, int, float, bool)):
        return deepcopy(value)
    return str(value)


def raw_tool_calls(container: object) -> list[object]:
    if container is None:
        return []
    if isinstance(container, dict):
        raw_calls = container.get("tool_calls")
    else:
        raw_calls = getattr(container, "tool_calls", None)
    if raw_calls is None:
        return []
    if isinstance(raw_calls, dict):
        return [raw_calls]
    if isinstance(raw_calls, (list, tuple)):
        return list(raw_calls)
    return []


def parse_content(content: object) -> ParsedContent:
    if content is None:
        return ParsedContent()
    if isinstance(content, str):
        replay = ({"type": "text", "text": content},) if content else ()
        return ParsedContent(text=content, replay_parts=replay)
    items = content if isinstance(content, list) else [content]
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    replay_parts: list[object] = []
    for item in items:
        item_text, item_reasoning = extract_chunk_text(item)
        if item_text:
            text_parts.append(item_text)
        if item_reasoning:
            reasoning_parts.append(item_reasoning)
        replay = chunk_replay_payload(item)
        if replay is not None:
            replay_parts.append(replay)
    return ParsedContent(
        text="".join(text_parts),
        reasoning="".join(reasoning_parts),
        replay_parts=tuple(replay_parts),
    )


def extract_chunk_text(chunk: object) -> tuple[str, str]:
    if chunk is None:
        return "", ""
    if isinstance(chunk, str):
        return chunk, ""
    if isinstance(chunk, dict):
        chunk_type = str(chunk.get("type") or chunk.get("kind") or "").casefold()
        if "think" in chunk_type or "reason" in chunk_type:
            return "", extract_reasoning_text(chunk)
        return extract_visible_text(chunk), ""
    chunk_type = chunk.__class__.__name__.casefold()
    if "think" in chunk_type or "reason" in chunk_type:
        return "", extract_reasoning_text(chunk)
    if hasattr(chunk, "thinking"):
        return "", extract_reasoning_text(chunk)
    return extract_visible_text(chunk), ""


def extract_reasoning_text(chunk: object) -> str:
    if isinstance(chunk, dict):
        thinking = chunk.get("thinking") or chunk.get("content") or chunk.get("text") or ""
        return coerce_text(thinking)
    thinking = getattr(chunk, "thinking", None)
    if thinking is None:
        thinking = getattr(chunk, "content", None)
    if thinking is None:
        thinking = getattr(chunk, "text", None)
    return coerce_text(thinking)


def extract_visible_text(chunk: object) -> str:
    if isinstance(chunk, dict):
        text = chunk.get("text")
        if isinstance(text, str):
            return text
        content = chunk.get("content")
        return coerce_text(content)
    text = getattr(chunk, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(chunk, "content", None)
    return coerce_text(content)


def coerce_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(coerce_text(item) for item in content)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
        nested = content.get("content") or content.get("thinking")
        return coerce_text(nested)
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return text
    nested = getattr(content, "content", None)
    if nested is not None:
        return coerce_text(nested)
    return ""


def chunk_replay_payload(chunk: object) -> object | None:
    if chunk is None:
        return None
    if isinstance(chunk, str):
        return {"type": "text", "text": chunk} if chunk else None
    if isinstance(chunk, dict):
        return canonical_replay_chunk(chunk)
    model_dump = getattr(chunk, "model_dump", None)
    if callable(model_dump):
        try:
            payload = model_dump(exclude_none=True, warnings=False)
        except TypeError:
            payload = model_dump()
        return canonical_replay_chunk(payload) if isinstance(payload, dict) else payload
    as_dict = getattr(chunk, "dict", None)
    if callable(as_dict):
        try:
            payload = as_dict(exclude_none=True)
        except TypeError:
            payload = as_dict()
        return canonical_replay_chunk(payload) if isinstance(payload, dict) else payload
    text = getattr(chunk, "text", None)
    if isinstance(text, str):
        return {"type": "text", "text": text}
    thinking = getattr(chunk, "thinking", None)
    if thinking is not None:
        return {"type": "thinking", "thinking": canonical_thinking_chunks(thinking)}
    return None


def canonical_replay_chunk(chunk: dict[str, object]) -> dict[str, object]:
    chunk_type = str(chunk.get("type") or chunk.get("kind") or "").casefold()
    if "think" in chunk_type or "reason" in chunk_type or "thinking" in chunk:
        thinking = chunk.get("thinking") or chunk.get("content") or chunk.get("text") or ""
        return {"type": "thinking", "thinking": canonical_thinking_chunks(thinking)}
    return chunk


def canonical_thinking_chunks(thinking: object) -> list[dict[str, str]]:
    if isinstance(thinking, list):
        chunks = [
            {"type": "text", "text": text}
            for text in (coerce_text(item) for item in thinking)
            if text
        ]
        return chunks
    text = coerce_text(thinking)
    return [{"type": "text", "text": text}] if text else []
