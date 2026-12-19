from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_settings import (
    MODEL_CATALOG, MODEL_OPTIONS_BY_PROVIDER, default_model_settings_for_provider, normalize_model_settings,
    ModelSettings, REASONING_LABELS,
)
from exegesis_textual.actions.registry import AppActionResult, ProviderToolSpec, provider_tool_specs
from exegesis_textual.workflow.mistral_chat import ChatMessage, MistralChatBackend, ShellChatContext
from exegesis_textual.workflow.provider_streams import (
    stream_claude, stream_google, stream_mistral, stream_openai, OUTPUT_LIMIT, ProviderReplyError,
)

STREAMS = {"claude": stream_claude, "google": stream_google, "openai": stream_openai, "mistral": stream_mistral}
TOOL = ProviderToolSpec("show_context_status", "Read synthetic context status", {"type": "object", "properties": {}, "additionalProperties": False}, "read_only_auto", "show_context_status")


def sdk_events(provider, model, tool=False):
    if provider == "claude":
        block = {"type": "tool_use", "id": "toolu_test", "name": TOOL.name, "input": {}} if tool else {"type": "text", "text": ""}
        return [
            {"type": "message_start", "message": {"id": "msg_test", "type": "message", "role": "assistant", "model": model, "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "synthetic thought"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "opaque-signature"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": block},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": ""} if tool else {"type": "text_delta", "text": "OK"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn"}, "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
    if provider == "google":
        part = {"functionCall": {"id": "g1", "name": TOOL.name, "args": {}}, "thoughtSignature": "YQ=="} if tool else {"text": "OK"}
        return [{"modelVersion": model, "candidates": [{"content": {"role": "model", "parts": [{"thought": True, "text": "synthetic thought"}, part]}, "finishReason": "STOP"}]}]
    if provider == "openai":
        thought = {"id": "rs1", "type": "reasoning", "summary": [{"type": "summary_text", "text": "synthetic thought"}], "encrypted_content": "opaque-reasoning"}
        item = {"id": "fc1", "type": "function_call", "call_id": "call1", "name": TOOL.name, "arguments": "{}", "status": "completed"} if tool else {"id": "msg1", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "OK", "annotations": []}]}
        delta = {"type": "response.function_call_arguments.delta", "delta": "{}", "item_id": "fc1"} if tool else {"type": "response.output_text.delta", "delta": "OK", "item_id": "msg1", "content_index": 0}
        return [
            {"type": "response.reasoning_summary_text.delta", "delta": "synthetic thought", "item_id": "rs1", "summary_index": 0},
            {"type": "response.output_item.done", "item": thought, "output_index": 0},
            delta, {"type": "response.output_item.done", "item": item, "output_index": 1},
            {"type": "response.completed", "response": {"id": "resp1", "object": "response", "created_at": 1, "model": model, "status": "completed", "output": [thought, item]}},
        ]
    deltas = [({"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "synthetic thought"}], "closed": False}]}, None),
              ({"content": [{"type": "thinking", "thinking": [], "closed": True, "signature": "opaque-signature"}]}, None)]
    if tool:
        deltas += [({"tool_calls": [{"index": 0, "id": "abc123xyz", "type": "function", "function": {"name": TOOL.name, "arguments": "{"}}]}, None),
                   ({"tool_calls": [{"index": 0, "function": {"name": "", "arguments": "}"}}]}, "tool_calls")]
    else:
        deltas += [({"content": "OK"}, "stop")]
    return [{"id": "cmpl-test", "object": "chat.completion.chunk", "created": 1, "model": model,
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]} for delta, finish in deltas]


async def sdk_case(provider, *, model=None, effort=None, tool=False, http_status=200, truncate=False, connection=False,
                   api_key="synthetic-key", budget=None, chat_messages=None, wire=None, tool_spec=TOOL, run_request=None):
    import openai, anthropic
    from google import genai
    from mistralai.client import Mistral
    settings = default_model_settings_for_provider(provider)
    if model:
        option = MODEL_CATALOG[model]
        settings = replace(settings, model=model, reasoning_effort=option.default_reasoning_effort,
                           context_window_tokens=option.default_context_window)
    if effort is not None:
        settings = replace(settings, reasoning_effort=effort)
    if budget is not None:
        settings = replace(settings, context_window_tokens=budget)
    captured, clients = [], []

    def respond(request):
        assert request.url.host == {"mistral": "api.mistral.ai", "claude": "api.anthropic.com", "google": "generativelanguage.googleapis.com", "openai": "api.openai.com"}[provider]
        captured.append(json.loads(request.content))
        if wire is not None:
            wire.append({"host": request.url.host, "path": request.url.path, "bytes": len(request.content)})
        if http_status != 200:
            return httpx.Response(http_status, json={"error": {"type": "rate_limit_error", "message": "synthetic rate limit exceeded"}})
        events = sdk_events(provider, settings.model, tool)
        if truncate:
            events = events[:-1]
        body = "".join((f"event: {event['type']}\n" if provider == "claude" else "") + "data: " + json.dumps(event) + "\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    def http(claude=False):
        import httpx2
        module = httpx2 if claude else httpx
        def handler(request):
            response = respond(request)
            return module.Response(response.status_code, headers=dict(response.headers), content=response.content)
        client = module.AsyncClient(transport=module.MockTransport(handler))
        clients.append(client)
        return client

    old_openai, old_claude, old_google = openai.AsyncOpenAI, anthropic.AsyncAnthropic, genai.Client
    backend = MistralChatBackend(InMemoryCredentialStore({MistralChatBackend._credential_account(provider): api_key}))
    with ExitStack() as stack:
        stack.enter_context(patch.object(openai, "AsyncOpenAI", lambda **kwargs: old_openai(**kwargs, http_client=http())))
        stack.enter_context(patch.object(anthropic, "AsyncAnthropic", lambda **kwargs: old_claude(**kwargs, http_client=http(claude=True))))
        def google_client(**kwargs):
            options = kwargs.pop("http_options", {})
            return old_google(**kwargs, http_options={**options, "httpx_async_client": http()})
        stack.enter_context(patch.object(genai, "Client", google_client))
        stack.enter_context(patch.object(backend, "_get_client", return_value=Mistral(api_key=api_key, async_client=http(), retry_config=None)))
        try:
            if connection:
                result = await backend.test_connection(settings, api_key)
                return result, captured
            if run_request is not None:
                with (
                    patch.object(backend, "model_settings", return_value=settings),
                    patch.object(backend, "_load_system_prompt", return_value="Synthetic wire instructions."),
                ):
                    return await run_request(backend), captured
            if budget is not None:
                with patch.object(backend, "_load_system_prompt", return_value="Synthetic matrix instructions."):
                    events = [event async for event in backend._stream_reply_with_settings(
                        "fixture", chat_messages or [ChatMessage("user", "Synthetic matrix prompt.")],
                        ShellChatContext("Synthetic", "Memo", "memo", "Synthetic memo.", "non-confidential", ""),
                        "chat", (tool_spec,) if tool else None, settings,
                    )]
                return events, captured
            events = [event async for event in STREAMS[provider](backend, chat_slug="fixture", settings=settings, api_key=api_key,
                system_prompt="Synthetic", messages=[{"role": "user", "content": "Synthetic"}], tools=(tool_spec,) if tool else None)]
            return events, captured
        finally:
            for client in clients:
                await client.aclose()


class BYOKSDKContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_memo_tool_withholds_confirmation_only_duplicate_handling(self):
        memo = next(spec for spec in provider_tool_specs() if spec.name == "create_memo")
        _, captured = await sdk_case("openai", tool=True, tool_spec=memo)
        submitted, = captured[0]["tools"]
        self.assertEqual(submitted["name"], memo.name)
        self.assertIs(submitted["strict"], False)
        parameters = submitted["parameters"]
        self.assertIn("title", parameters["properties"])
        for key in ("duplicate_action", "duplicate_title"):
            self.assertNotIn(key, parameters["properties"])
            self.assertNotIn(key, parameters.get("required", []))

    async def test_manifest_request_matrix_uses_pinned_sdk_shapes_and_replay(self):
        from exegesis_textual.services.model_pricing import PRICES
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        from scripts import ui_test_manifest as manifest

        data = manifest.load()
        manifest.validate(data)
        variants = manifest.model_variants(data, "schema", "release-candidate")
        paths = {"openai": "/v1/responses", "claude": "/v1/messages", "mistral": "/v1/chat/completions"}
        native_marker = {"openai": "opaque-reasoning", "claude": "opaque-signature",
                         "google": "YQ==", "mistral": "opaque-signature"}
        evidence = []
        with patch.object(socket.socket, "connect", side_effect=AssertionError("Matrix forbids network connections")) as connect, \
             patch.object(socket.socket, "connect_ex", side_effect=AssertionError("Matrix forbids network connections")) as connect_ex:
            for variant in variants:
                provider, model, effort, budget = (variant[key] for key in ("provider", "id", "effort", "budget"))
                with self.subTest(model=model, effort=effort, budget=budget):
                    wire = []
                    chat = SimpleNamespace(messages=[ChatMessage("user", "Synthetic matrix prompt.")])
                    params = dict(model=model, effort=effort, budget=budget, wire=wire, chat_messages=chat.messages)
                    events, initial = await sdk_case(provider, tool=True, **params)
                    self.assertEqual([event.kind for event in events][-1:], ["tool_call"], [event.error for event in events if event.error])
                    call = events[-1].tool_call
                    self.assertTrue(call.raw_call_id)
                    result_text = "Synthetic matrix tool result."
                    local_title = "MatrixPrivateToolTitle.md"
                    result = AppActionResult("completed", local_title, remote_provider_context=result_text)
                    WorkflowPane._append_tool_result_messages(None, chat, call, result)
                    self.assertIn(local_title, chat.messages[-1].content)
                    events, followup = await sdk_case(provider, **params)
                    self.assertEqual(events[-1].kind, "assistant_done")
                    self.assertEqual(events[-1].replay_content["_exegesis_model"], model)
                    self.assertEqual((len(initial), len(followup), len(wire)), (1, 1, 2))
                    expected_path = f"/models/{model}:streamGenerateContent" if provider == "google" else paths[provider]
                    self.assertTrue(all(item["path"].endswith(expected_path) and item["bytes"] < 8192 for item in wire))
                    replay_body = json.dumps(followup[0])
                    for value in (result_text, native_marker[provider], call.raw_call_id):
                        self.assertIn(value, replay_body)
                    self.assertNotIn(local_title, replay_body)
                    self.assertNotIn("_exegesis_native", replay_body)
                    for payload in (initial[0], followup[0]):
                        config = payload.get("generationConfig", payload)
                        for fields in (payload, config):
                            self.assertTrue({"context_window", "context_window_tokens", "max_context_tokens", "num_ctx",
                                             "temperature", "top_p", "topP"}.isdisjoint(fields))
                        if provider == "google":
                            thinking = config["thinkingConfig"]
                            self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), effort.upper())
                            self.assertNotIn("effort", thinking)
                            output = config["maxOutputTokens"]
                        else:
                            self.assertEqual(payload["model"], model)
                            if provider == "openai":
                                self.assertEqual(payload["reasoning"]["effort"], effort)
                                self.assertIs(payload["store"], False)
                            elif provider == "claude":
                                self.assertEqual(payload["output_config"]["effort"], effort)
                                self.assertEqual(payload["thinking"]["type"], "adaptive")
                            else:
                                self.assertEqual(payload["reasoning_effort"], effort)
                            output = config["max_output_tokens" if provider == "openai" else "max_tokens"]
                        if provider != "mistral":
                            self.assertNotIn("reasoning_effort", payload)
                        self.assertEqual(output, OUTPUT_LIMIT)
                    option = MODEL_CATALOG[model]
                    input_limit = option.input_limit(budget, OUTPUT_LIMIT)
                    self.assertEqual(input_limit + OUTPUT_LIMIT, min(budget, option.max_context_tokens))
                    reference = PRICES[model]
                    if provider == "openai":
                        self.assertEqual(reference.threshold, 272_000)
                        self.assertEqual(reference.rates(271_999), reference.rates(272_000))
                        self.assertNotEqual(reference.rates(272_000), reference.rates(272_001))
                        self.assertEqual(input_limit > reference.threshold, budget == 1_000_000)
                    else:
                        self.assertIsNone(reference.threshold)
                    evidence.append({"model": model, "provider": provider, "effort": effort, "context_tokens": budget,
                                     "input_limit_tokens": input_limit, "output_reserve_tokens": OUTPUT_LIMIT,
                                     "sdk_requests": wire, "replay": "PASS", "pricing_threshold_tokens": reference.threshold})
        connect.assert_not_called()
        connect_ex.assert_not_called()
        self.assertEqual(len(evidence), len(variants))
        if destination := os.environ.get("EXEGESIS_UI_MODEL_MATRIX_EVIDENCE"):
            from importlib.metadata import version

            with Path(destination).open("x", encoding="utf-8") as stream:
                json.dump({"case_id": "MODEL-SCHEMA-MATRIX", "method": "adapter", "status": "PASS",
                           "manifest_sha256": manifest.digest(data), "external_requests": 0,
                           "sdk_versions": {name: version(name) for name in ("openai", "anthropic", "google-genai", "mistralai")},
                           "units": evidence}, stream, indent=2)
                stream.write("\n")

    def test_supported_reasoning_values_and_display_names_match_verified_provider_contracts(self):
        five_levels = ("low", "medium", "high", "xhigh", "max")
        three_levels = ("low", "medium", "high")
        for model, option in MODEL_CATALOG.items():
            expected = {
                "mistral": three_levels if model == "mistral-large-4-0" else ("high", "none"),
                "google": (*three_levels, "xhigh") if model == "gemini-4-hydrogen" else three_levels,
                "claude": five_levels,
                "openai": ("none", *five_levels) if model == "gpt-6.1-terra" else five_levels,
            }[option.provider]
            with self.subTest(model=model):
                self.assertEqual(option.reasoning_efforts, expected)
                self.assertEqual([REASONING_LABELS[effort] for effort in expected],
                                 ["None" if effort == "none" else "Extra High" if effort == "xhigh" else effort.title() for effort in expected])

    async def test_every_effort_serializes_correctly_for_connections_and_tool_streams(self):
        for model, option in MODEL_CATALOG.items():
            for effort in option.reasoning_efforts:
                for connection in (True, False):
                    with self.subTest(model=model, effort=effort, connection=connection):
                        result, calls = await sdk_case(option.provider, model=model, effort=effort,
                                                       connection=connection, tool=not connection)
                        self.assertTrue(result.ok if connection else result[-1].kind == "tool_call")
                        self.assertEqual(len(calls), 1)
                        payload = calls[0]
                        if option.provider == "openai":
                            self.assertEqual(payload["reasoning"]["effort"], effort)
                            self.assertNotIn("reasoning_effort", payload)
                        elif option.provider == "claude":
                            self.assertEqual(payload["output_config"]["effort"], effort)
                            self.assertEqual(payload["thinking"]["type"], "adaptive")
                            self.assertNotIn("reasoning_effort", payload)
                        elif option.provider == "google":
                            config = payload["generationConfig"]["thinkingConfig"]
                            self.assertEqual(config.get("thinkingLevel", config.get("thinking_level")), effort.upper())
                            self.assertNotIn("effort", config)
                            self.assertNotIn("reasoning_effort", payload)
                        else:
                            self.assertEqual(payload["reasoning_effort"], effort)

    def test_local_reasoning_is_omitted_only_when_blank_and_preserves_explicit_high(self):
        backend = MistralChatBackend(InMemoryCredentialStore())
        self.assertEqual(ModelSettings(provider="local_openai", model="synthetic").reasoning_effort, "")
        self.assertEqual(ModelSettings().reasoning_effort, "high")
        for effort in ("", "high", "xhigh", "none", "HIGH", "backend-custom"):
            for stream in (True, False):
                with self.subTest(effort=effort, stream=stream):
                    settings = ModelSettings(provider="local_openai", model="synthetic", reasoning_effort=effort)
                    request = backend._local_openai_chat_kwargs(settings, [], None, max_tokens=2048, stream=stream)
                    self.assertEqual(settings.reasoning_effort, effort)
                    self.assertEqual(request.get("extra_body", {}).get("reasoning_effort"), effort or None)

    def test_active_fields_override_stale_profile_cache_without_changing_inactive_profiles(self):
        from exegesis_textual.services.model_settings import default_profile_for_provider
        settings = default_model_settings_for_provider("mistral")
        edited = replace(settings, reasoning_effort="none")
        self.assertEqual(edited.provider_payload_reasoning_effort(), "none")
        self.assertEqual(edited.profile_for_provider("claude"), default_profile_for_provider("claude"))
        local = default_model_settings_for_provider("local_openai")
        edited_local = replace(local, model="synthetic-local", reasoning_effort="high")
        self.assertTrue(edited_local.local_endpoint_configured())
        self.assertEqual(edited_local.provider_payload_reasoning_effort(), "high")

    async def test_local_sdk_serializes_freeform_effort_and_omits_blank_in_both_paths(self):
        captured = []
        def respond(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            payload = json.loads(request.content)
            captured.append(payload)
            message = {"role": "assistant", "content": "OK"}
            if payload["stream"]:
                data = {"id": "local-test", "object": "chat.completion.chunk", "created": 1, "model": "synthetic-local",
                        "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=("data: " + json.dumps(data) + "\n\n").encode())
            return httpx.Response(200, json={"id": "local-test", "object": "chat.completion", "created": 1, "model": "synthetic-local",
                                           "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})
        backend = MistralChatBackend(InMemoryCredentialStore())
        factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)
        with patch("openai.DefaultAsyncHttpxClient", factory):
            for effort in ("", "high", "xhigh", "none", "HIGH", "backend-custom"):
                settings = ModelSettings(provider="local_openai", model="synthetic-local", reasoning_effort=effort)
                for stream in (False, True):
                    with self.subTest(effort=effort, stream=stream):
                        kwargs = dict(settings=settings, api_key="local", system_prompt="Synthetic", messages=[], tools=None)
                        if stream:
                            events = [event async for event in backend._stream_local_openai(chat_slug="fixture", **kwargs)]
                            self.assertEqual(events[-1].kind, "assistant_done")
                        else:
                            self.assertEqual((await backend._complete_local_openai_once(max_tokens=2048, **kwargs)).text, "OK")
                        self.assertEqual(captured[-1].get("reasoning_effort"), effort or None)
                        self.assertNotIn("extra_body", captured[-1])

    async def test_local_blank_key_omits_auth_and_cloud_credentials_in_both_paths(self):
        from exegesis_textual.workflow.mistral_chat import ChatMessage, ShellChatContext

        captured, bodies = [], []
        def respond(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertNotIn("openai-organization", request.headers)
            self.assertNotIn("openai-project", request.headers)
            payload = json.loads(request.content)
            bodies.append(payload)
            captured.append(request.headers.get("authorization"))
            message = {"role": "assistant", "content": "OK"}
            if payload["stream"]:
                data = {"id": "local-test", "object": "chat.completion.chunk", "created": 1, "model": "synthetic-local",
                        "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=("data: " + json.dumps(data) + "\n\n").encode())
            return httpx.Response(200, json={"id": "local-test", "object": "chat.completion", "created": 1, "model": "synthetic-local",
                                           "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})

        backend = MistralChatBackend(InMemoryCredentialStore())
        settings = ModelSettings(provider="local_openai", model="synthetic-local", context_window_tokens=0)
        factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)
        environment = {"OPENAI_API_KEY": "synthetic-cloud-key", "OPENAI_ADMIN_KEY": "synthetic-admin-key",
                       "OPENAI_ORG_ID": "synthetic-org", "OPENAI_PROJECT_ID": "synthetic-project",
                       "OPENAI_BASE_URL": "https://cloud.invalid/v1", "OPENAI_CUSTOM_HEADERS": "authorization: Bearer synthetic-custom"}
        with patch.dict(os.environ, environment), patch("openai.DefaultAsyncHttpxClient", factory):
            for key in ("", "  ", " custom-local-key "):
                for stream in (False, True):
                    with self.subTest(blank=not key.strip(), stream=stream):
                        kwargs = dict(settings=settings, api_key=key, system_prompt="Synthetic", messages=[], tools=None)
                        if stream:
                            events = [event async for event in backend._stream_local_openai(chat_slug="fixture", **kwargs)]
                            self.assertEqual(events[-1].kind, "assistant_done")
                        else:
                            self.assertEqual((await backend._complete_local_openai_once(max_tokens=2048, **kwargs)).text, "OK")
                        self.assertEqual(captured[-1], "Bearer custom-local-key" if key.strip() else None)
            self.assertFalse(backend.has_api_key("local_openai"))
            self.assertTrue((await backend.test_connection(settings)).ok)
            self.assertIsNone(captured[-1])
            context = ShellChatContext(
                "LocalPrivateProject", "LocalPrivateMemo.md", "memo", "LocalPrivateMemoProse",
                "local-confidential", "source_slug=memos/LocalPrivateBasket.md",
            )
            with patch.object(backend, "model_settings", return_value=settings), patch.object(backend, "_load_system_prompt", return_value="Synthetic"):
                events = [event async for event in backend.stream_reply("fixture", [ChatMessage("user", "Hello")], context)]
                self.assertEqual(events[-1].kind, "assistant_done")
                self.assertIsNone(captured[-1])
                wire = json.dumps(bodies[-1])
                for marker in ("LocalPrivateProject", "LocalPrivateMemo.md", "LocalPrivateMemoProse", "memos/LocalPrivateBasket.md"):
                    self.assertIn(marker, wire)
            backend.set_api_key("saved-local-key", "local_openai")
            self.assertTrue((await backend.test_connection(settings)).ok)
            self.assertEqual(captured[-1], "Bearer saved-local-key")

    async def test_local_sdk_verifies_peer_before_sending_request_bytes(self):
        from httpcore2 import AnyIOBackend, AsyncMockStream
        from openai import APIStatusError

        class PeerStream(AsyncMockStream):
            def __init__(self, peer, response):
                super().__init__([response])
                self.peer = peer
                self.writes = []
                self.tls_started = False
                self.closed = False

            def get_extra_info(self, info):
                if info == "server_addr":
                    return self.peer
                return super().get_extra_info(info)

            async def write(self, buffer, timeout=None):
                self.writes.append(bytes(buffer))

            async def start_tls(self, *args, **kwargs):
                self.tls_started = True
                return self

            async def aclose(self):
                self.closed = True
                await super().aclose()

        backend = MistralChatBackend(InMemoryCredentialStore())
        settings = ModelSettings(provider="local_openai", model="synthetic-local", endpoint_url="https://localhost:1234/v1",
                                 context_window_tokens=0)
        marker = "Synthetic confidential payload"
        context = ShellChatContext("Local project", "Private memo", "memo", marker, "local-confidential", "")
        environment = {"HTTP_PROXY": "http://proxy.invalid:8888", "HTTPS_PROXY": "http://proxy.invalid:8888",
                       "ALL_PROXY": "http://proxy.invalid:8888", "NO_PROXY": ""}
        message = {"role": "assistant", "content": "OK"}
        cases = (
            (("127.0.0.1", 1234), True, False),
            (("::1", 1234, 0, 0), True, False),
            (("192.0.2.4", 1234), False, False),
            (("127.0.0.2", 1234), False, False),
            (None, False, False),
            (("127.0.0.1", 1234), True, True),
        )
        for peer, verified, redirect in cases:
            for streaming in (True, False):
                with self.subTest(peer=peer, redirect=redirect, streaming=streaming):
                    choice = {"index": 0, "delta" if streaming else "message": message, "finish_reason": "stop"}
                    data = json.dumps({"id": "local-test", "object": "chat.completion.chunk" if streaming else "chat.completion",
                                       "created": 1, "model": settings.model, "choices": [choice]}).encode()
                    body = b"data: " + data + b"\n\n" if streaming else data
                    content_type = "text/event-stream" if streaming else "application/json"
                    response = f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                    if redirect:
                        response = b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://redirect.invalid/v1\r\nContent-Length: 0\r\n\r\n"
                    stream = PeerStream(peer, response)

                    async def dial(host, port, **kwargs):
                        self.assertEqual((host, port), ("localhost", 1234))
                        return stream

                    with patch.dict(os.environ, environment), patch.object(AnyIOBackend, "connect_tcp", side_effect=dial) as connect, \
                         patch.object(socket.socket, "connect", side_effect=AssertionError("Real sockets are forbidden")), \
                         patch.object(backend, "model_settings", return_value=settings), \
                         patch.object(backend, "_load_system_prompt", return_value="Synthetic"):
                        if streaming:
                            events = [event async for event in backend.stream_reply("fixture", [ChatMessage("user", "Hi")], context)]
                            succeeded = events[-1].kind == "assistant_done"
                        else:
                            kwargs = dict(settings=settings, api_key="synthetic-key", system_prompt="Synthetic", tools=None,
                                          messages=[{"role": "user", "content": marker}], max_tokens=2048)
                            try:
                                result = await backend._complete_local_openai_once(**kwargs)
                            except (APIStatusError, ValueError) as error:
                                self.assertNotIn(marker, str(error))
                                succeeded = False
                            else:
                                succeeded = result.text == "OK"
                    wire = b"".join(stream.writes)
                    if verified:
                        self.assertIn(marker.encode(), wire)
                    else:
                        self.assertEqual(len(wire), 0, "Unverified peer received HTTP request bytes")
                    self.assertEqual(stream.tls_started, verified)
                    self.assertEqual(succeeded, verified and not redirect)
                    self.assertTrue(stream.closed)
                    self.assertEqual(connect.await_count, 1)

    async def test_local_connection_refuses_an_unapproved_authority_before_dialing(self):
        from httpcore2 import AnyIOBackend

        backend = MistralChatBackend(InMemoryCredentialStore())
        settings = ModelSettings(provider="local_openai", model="synthetic-local", endpoint_url="http://127.0.0.2:1234/v1")
        with patch.object(AnyIOBackend, "connect_tcp", side_effect=AssertionError("Unapproved authority reached dial")) as connect:
            result = await backend.test_connection(settings)
            with self.assertRaisesRegex(ValueError, "No request was sent"):
                await backend._complete_local_openai_once(
                    settings=settings, api_key="synthetic-key", system_prompt="Synthetic",
                    messages=[{"role": "user", "content": "Synthetic"}], tools=None, max_tokens=64,
                )
        self.assertFalse(result.ok)
        self.assertIn("loopback", result.message)
        connect.assert_not_awaited()

    async def test_blank_cloud_keys_still_refuse_requests(self):
        from exegesis_textual.workflow.mistral_chat import ChatMessage, ShellChatContext

        backend = MistralChatBackend(InMemoryCredentialStore())
        context = ShellChatContext("Synthetic", "Memo", "memo", "Synthetic", "online-enabled", "")
        for provider in ("openai", "claude", "google", "mistral"):
            with self.subTest(provider=provider):
                settings = default_model_settings_for_provider(provider)
                with patch.object(backend, "model_settings", return_value=settings), patch.object(backend, "_connection_reply", side_effect=AssertionError("Missing cloud key must not send")) as connection:
                    self.assertFalse((await backend.test_connection(settings)).ok)
                    events = [event async for event in backend.stream_reply("fixture", [ChatMessage("user", "Hello")], context)]
                    self.assertEqual([event.kind for event in events], ["error"])
                    self.assertIn("API key", events[0].error)
                    connection.assert_not_called()

    def test_exact_catalog_and_defaults(self):
        self.assertEqual({mid: option.default_reasoning_effort for mid, option in MODEL_CATALOG.items()}, {
            "mistral-small-latest": "high", "mistral-medium-3-5": "high", "mistral-large-4-0": "medium",
            "claude-fable-5-2": "medium", "claude-opus-5-5": "medium", "claude-sonnet-5-5": "high",
            "gemini-4-hydrogen": "high", "gemini-4-argon": "medium", "gemini-4-carbon": "medium",
            "gpt-6-astra": "medium", "gpt-6.1-sol": "medium", "gpt-6.1-terra": "high",
        })
        for provider, (model, effort, context) in {
            "mistral": ("mistral-small-latest", "high", 256_000),
            "claude": ("claude-opus-5-5", "medium", 1_000_000),
            "google": ("gemini-4-hydrogen", "high", 1_000_000),
            "openai": ("gpt-6.1-sol", "medium", 272_000),
        }.items():
            settings = default_model_settings_for_provider(provider)
            self.assertEqual((settings.model, settings.reasoning_effort, settings.context_window_tokens), (model, effort, context))
        self.assertNotIn("none", MODEL_CATALOG["gpt-6-astra"].reasoning_efforts)
        large = MODEL_CATALOG["mistral-large-4-0"]
        self.assertEqual(large.reasoning_efforts, ("low", "medium", "high"))
        self.assertEqual(large.context_windows, (1_000_000,))
        self.assertEqual(large.max_context_tokens, 1_000_000)
        settings = normalize_model_settings({
            "provider": "mistral", "model": large.model, "reasoning_effort": "none", "context_window_tokens": 256_000,
        })
        self.assertEqual((settings.model, settings.reasoning_effort, settings.context_window_tokens),
                         (large.model, "medium", 1_000_000))

    def test_retired_profiles_migrate_but_history_is_not_modified(self):
        for provider, old in (("claude", "claude-sonnet-4-6"), ("openai", "gpt-5.5"), ("google", "gemini-3.5-flash"), ("mistral", "mistral-large-latest")):
            settings = normalize_model_settings({"provider": provider, "model": old, "reasoning_effort": "medium"})
            self.assertEqual(settings.model, default_model_settings_for_provider(provider).model)
            self.assertEqual(settings.reasoning_effort, default_model_settings_for_provider(provider).reasoning_effort)

    async def test_all_models_use_real_sdk_serialization_for_connections(self):
        for model, option in MODEL_CATALOG.items():
            with self.subTest(model=model):
                result, calls = await sdk_case(option.provider, model=model, connection=True)
                self.assertTrue(result.ok, result.message)
                self.assertEqual(len(calls), 1)
                payload = calls[0]
                self.assertNotIn("temperature", payload)
                self.assertNotIn("top_p", payload)
                if option.provider == "google":
                    config = payload["generationConfig"]["thinkingConfig"]
                    self.assertEqual(str(config.get("thinkingLevel") or config.get("thinking_level")).lower(),
                                     option.default_reasoning_effort)
                    self.assertNotIn("temperature", payload["generationConfig"])
                else:
                    self.assertEqual(payload["model"], model)

    async def test_native_tool_replay_is_complete_and_json_serializable(self):
        from types import SimpleNamespace
        from exegesis_textual.actions.registry import AppActionResult
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        for provider in STREAMS:
            with self.subTest(provider=provider):
                events, _ = await sdk_case(provider, tool=True)
                event = events[-1]
                self.assertEqual(event.kind, "tool_call")
                self.assertEqual(event.tool_call.arguments, {})
                chat = SimpleNamespace(messages=[])
                WorkflowPane._append_tool_result_messages(None, chat, event.tool_call, AppActionResult("completed", "synthetic result"))
                payload = [message.payload_content() for message in chat.messages]
                encoded = json.dumps(payload)
                self.assertNotIn("content_block_delta", encoded)
                self.assertNotIn("response.output_item.done", encoded)
                self.assertIn("opaque" if provider != "google" else "YQ==", encoded)
                backend = MistralChatBackend(InMemoryCredentialStore())
                if provider == "claude":
                    self.assertEqual(backend._claude_messages(payload)[0]["content"][0]["signature"], "opaque-signature")
                if provider == "google":
                    self.assertEqual(backend._google_contents(payload)[1]["parts"][0]["functionResponse"]["id"], "g1")
                if provider == "openai":
                    replayed = backend._openai_responses_input(payload)
                    self.assertEqual(replayed[0]["encrypted_content"], "opaque-reasoning")
                    self.assertEqual(replayed[-1]["call_id"], "call1")

    async def test_interrupted_stream_is_not_a_completed_proposal(self):
        for provider in STREAMS:
            with self.subTest(provider=provider):
                with self.assertRaises(ProviderReplyError) as failure:
                    await sdk_case(provider, truncate=True)
                self.assertEqual(str(failure.exception), "The response did not finish. Please try again.")
