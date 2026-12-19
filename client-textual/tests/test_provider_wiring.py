from __future__ import annotations

from types import SimpleNamespace
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_settings import ModelSettings
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


class ProviderWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_nonstreaming_reasoning_fields_do_not_leak_into_answer(self):
        from openai.types.chat import ChatCompletion
        for field in ("reasoning", "reasoning_content"):
            with self.subTest(field=field):
                response = ChatCompletion.model_validate({"id": "local-response", "model": "served-gemma", "created": 0, "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "<think>Provider reasoning.</think>Visible answer.", field: "Provider reasoning."}}]})
                class Client:
                    def __init__(self, **kwargs):
                        self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=response)))
                backend = MistralChatBackend(InMemoryCredentialStore())
                with patch("openai.AsyncOpenAI", Client):
                    result = await backend._complete_local_openai_once(settings=ModelSettings(provider="local_openai", model="gemma"), api_key="", system_prompt="system", messages=[], tools=None, max_tokens=100)
                self.assertEqual((result.text, result.reasoning), ("Visible answer.", "Provider reasoning."))
                self.assertEqual(result.replay_content[field], "Provider reasoning.")

    def test_local_reasoning_aliases_are_not_joined_and_opaque_metadata_is_not_displayed(self):
        self.assertEqual(MistralChatBackend._local_reasoning_content({"reasoning": "One trace", "reasoning_content": "One trace"}), "One trace")
        self.assertEqual(MistralChatBackend._local_reasoning_content({"reasoning": {"signature": "opaque"}, "reasoning_content": ["opaque"]}), "")

    async def test_local_structured_reasoning_is_separate_from_answer_and_survives_tool_handoff(self):
        from openai.types.chat import ChatCompletionChunk
        for field in ("reasoning", "reasoning_content"):
            for tool in (False, True):
                with self.subTest(field=field, tool=tool):
                    backend = MistralChatBackend(InMemoryCredentialStore())
                    deltas = [{field: "Provider reasoning."}, {"tool_calls": [{"index": 0, "id": "local-call", "type": "function", "function": {"name": "show_context_status", "arguments": "{}"}}]} if tool else {"content": "Visible answer."}]
                    chunks = [ChatCompletionChunk.model_validate({"id": "local-response", "model": "served-gemma", "created": 0, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta}]}) for delta in deltas]

                    async def stream():
                        for chunk in chunks:
                            yield chunk

                    class Client:
                        def __init__(self, **kwargs):
                            self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream())))

                    with patch("openai.AsyncOpenAI", Client):
                        events = [event async for event in backend._stream_local_openai(chat_slug="test", settings=ModelSettings(provider="local_openai", model="configured-gemma"), api_key="", system_prompt="system", messages=[], tools=None)]
                    self.assertEqual("".join(event.text for event in events if event.kind == "reasoning_delta"), "Provider reasoning.")
                    self.assertEqual("".join(event.text for event in events if event.kind == "assistant_delta"), "" if tool else "Visible answer.")
                    saved = events[-1].replay_content
                    self.assertEqual(saved["model"], "served-gemma")
                    self.assertEqual(saved["_exegesis_native"], [chunk.model_dump(mode="json", exclude_none=True, warnings=False) for chunk in chunks])
                    if tool:
                        self.assertEqual(events[-1].tool_call.raw_provider_content["_exegesis_replay"], saved)

    def test_tool_argument_parser_rejects_malformed_and_nonobject_values_safely(self):
        from exegesis_textual.actions.providers import InvalidToolArguments, parse_tool_arguments
        for raw in ('{"_raw":"QA_PRIVATE_ARG"', '[]', '[1]', 'null', 'false', '0', '"QA_PRIVATE_ARG"', [], 0):
            with self.subTest(raw=raw), self.assertRaises(InvalidToolArguments) as caught:
                parse_tool_arguments(raw)
            self.assertEqual(str(caught.exception), "Exegesis could not read the requested action. Please try again.")
            self.assertNotIn("QA_PRIVATE_ARG", str(caught.exception))
        for raw, expected in ((None, {}), ("", {}), ({}, {}), ('{}', {}), ('{"query":"leadership"}', {"query": "leadership"})):
            self.assertEqual(parse_tool_arguments(raw), expected)

    async def test_local_stream_reports_length_limited_reply_as_incomplete(self):
        from openai.types.chat import ChatCompletionChunk

        async def stream():
            for delta, finish_reason in (({"reasoning_content": "Partial reasoning."}, None), ({}, "length")):
                yield ChatCompletionChunk.model_validate({
                    "id": "qa-local-limit",
                    "model": "served-gemma",
                    "created": 0,
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                })

        backend = MistralChatBackend(InMemoryCredentialStore())
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream()))))

        with patch.object(backend, "_local_openai_client", return_value=client):
            events = [event async for event in backend._stream_local_openai(
                chat_slug="test",
                settings=ModelSettings(provider="local_openai", model="configured-gemma"),
                api_key="",
                system_prompt="system",
                messages=[{"role": "user", "content": "Question"}],
                tools=None,
            )]

        self.assertEqual([event.kind for event in events], ["reasoning_delta", "error"])
        self.assertEqual(events[0].text, "Partial reasoning.")
        self.assertIn("reached its generation limit", events[1].error)

    async def test_local_adapter_rejects_malformed_json_for_a_known_no_input_tool(self):
        settings = ModelSettings(provider="local_openai", model="qa-offline-local-model")
        backend, clients = MistralChatBackend(InMemoryCredentialStore()), []
        calls = [{"index": 0, "id": "qa-malformed-call", "type": "function", "function": {"name": "show_context_status", "arguments": '{"QA_PRIVATE_ARG"'}}]
        class Chunk:
            choices = [SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=calls))]
            def model_dump(self, **kwargs):
                return {"choices": [{"delta": {"tool_calls": calls}}]}
        class Stream:
            async def __aiter__(self):
                yield Chunk()
        class Client:
            def __init__(self, **kwargs):
                clients.append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream())))
        with patch.object(__import__("openai"), "AsyncOpenAI", Client):
            events = [event async for event in backend._stream_local_openai(chat_slug="test", settings=settings, api_key="synthetic", system_prompt="system", messages=[{"role": "user", "content": "Help"}], tools=None)]
        self.assertEqual([event.kind for event in events], ["error"])
        self.assertEqual(events[0].error, "Exegesis could not read the requested action. Please try again.")
        self.assertNotIn("QA_PRIVATE_ARG", events[0].error)
        self.assertTrue(all(client["http_client"].is_closed for client in clients))
        self.assertFalse(backend._streams)

    def test_all_provider_adapters_reject_bad_arguments_before_creating_tool_requests(self):
        from exegesis_textual.actions import providers as p
        fixtures = [(p.tool_call_request_from_openai, {"type": "function", "function": {"name": "show_context_status", "arguments": '{"QA_PRIVATE_ARG"'}}),
                    (p.tool_call_request_from_mistral, {"function": {"name": "show_context_status", "arguments": '{"QA_PRIVATE_ARG"'}}),
                    (p.tool_call_request_from_claude, {"type": "tool_use", "name": "show_context_status", "input": []}),
                    (p.tool_call_request_from_google, {"functionCall": {"name": "show_context_status", "args": []}})]
        for adapter, raw in fixtures:
            with self.subTest(adapter=adapter.__name__), self.assertRaises(p.InvalidToolArguments) as caught:
                adapter(raw)
            self.assertEqual(MistralChatBackend(InMemoryCredentialStore())._format_provider_error(caught.exception, provider="local_openai"), "Exegesis could not read the requested action. Please try again.")

    async def test_local_adapter_rejects_multiple_tools_before_emitting_any_call(self):
        settings = ModelSettings(provider="local_openai", model="qa-offline-local-model")
        backend, clients = MistralChatBackend(InMemoryCredentialStore()), []
        calls = [{"index": index, "id": f"qa-tool-{index}", "type": "function", "function": {"name": name, "arguments": args}} for index, name, args in
                 ((0, "search_documents", '{"query":"leadership"}'), (1, "show_context_status", '{}'))]
        class Chunk:
            choices = [SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=calls))]
            def model_dump(self, **kwargs):
                return {"choices": [{"delta": {"tool_calls": calls}}]}
        class Stream:
            async def __aiter__(self):
                yield Chunk()
        class Client:
            def __init__(self, **kwargs):
                clients.append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream())))
        with patch.object(__import__("openai"), "AsyncOpenAI", Client):
            events = [event async for event in backend._stream_local_openai(chat_slug="test", settings=settings, api_key="synthetic", system_prompt="system", messages=[{"role": "user", "content": "Help"}], tools=None)]
        self.assertEqual([event.kind for event in events], ["error"])
        self.assertEqual(events[0].error, "The local model requested multiple actions. Ask for one action at a time.")
        self.assertTrue(all(client["http_client"].is_closed for client in clients))
        self.assertFalse(backend._streams)

    async def test_local_adapter_assembles_fragments_like_the_mistral_adapter(self):
        settings = ModelSettings(provider="local_openai", model="qa-offline-local-model")
        backend = MistralChatBackend(InMemoryCredentialStore())
        fragments = [[{"index": 0, "id": "qa-call", "type": "function", "function": {"name": "search_documents", "arguments": None}}],
                     [{"index": 0, "function": {"name": "search_documents", "arguments": {"query": "leadership"}}}]]
        class Chunk:
            def __init__(self, calls):
                self.choices = [SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=calls))]
                self.calls = calls
            def model_dump(self, **kwargs):
                return {"choices": [{"delta": {"tool_calls": self.calls}}]}
        class Stream:
            async def __aiter__(self):
                for calls in fragments:
                    yield Chunk(calls)
        class Client:
            def __init__(self, **kwargs):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream())))
        with patch.object(__import__("openai"), "AsyncOpenAI", Client):
            events = [event async for event in backend._stream_local_openai(chat_slug="test", settings=settings, api_key="synthetic", system_prompt="system", messages=[{"role": "user", "content": "Help"}], tools=None)]
        self.assertEqual([event.kind for event in events], ["tool_call"])
        self.assertEqual((events[0].tool_call.tool_name, events[0].tool_call.arguments, events[0].tool_call.raw_call_id),
                         ("search_documents", {"query": "leadership"}, "qa-call"))
        self.assertFalse(backend._streams)

    def test_local_stream_identity_is_reported_not_inferred_and_native_replay_is_preserved(self):
        from copy import deepcopy
        from exegesis_textual.workflow.provider_streams import local_stream_replay
        settings = ModelSettings(provider="local_openai", model="configured-only")
        for models, expected in ((["served-version", "served-version"], "served-version"), ([None, ""], "unknown"), (["one", "two"], "unknown")):
            with self.subTest(models=models):
                chunks = [{"model": model, "id": "response-one", "choices": [{"delta": {"content": "text"}}]} for model in models]
                original = deepcopy(chunks)
                saved = local_stream_replay(settings, chunks, "Visible answer.")
                self.assertEqual((saved["model"], saved["_exegesis_model"], saved["id"], saved["content"]), (expected, "configured-only", "response-one", "Visible answer."))
                self.assertEqual(saved["_exegesis_native"], original)
                saved["_exegesis_native"][0]["id"] = "changed-copy"
                self.assertEqual(chunks, original)

    async def test_real_local_adapter_normalizes_reported_identity_without_reasoning_in_answer(self):
        settings = ModelSettings(provider="local_openai", model="configured-only")
        backend, clients = MistralChatBackend(InMemoryCredentialStore()), []
        class Chunk:
            def __init__(self, text):
                self.choices = [SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))]
                self.text = text
            def model_dump(self, **kwargs):
                return {"model": "served-version", "id": "response-one", "choices": [{"delta": {"content": self.text}}]}
        chunks = [Chunk("<think>Hidden trace.</think>Visible "), Chunk("answer.")]
        class Stream:
            async def __aiter__(self):
                for chunk in chunks:
                    yield chunk
        class Client:
            def __init__(self, **kwargs):
                clients.append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=Stream())))
        with patch.object(__import__("openai"), "AsyncOpenAI", Client):
            events = [event async for event in backend._stream_local_openai(chat_slug="test", settings=settings, api_key="synthetic", system_prompt="system", messages=[{"role": "user", "content": "Question"}], tools=None)]
        saved = events[-1].replay_content
        self.assertEqual((saved["model"], saved["_exegesis_model"], saved["id"], saved["content"]), ("served-version", "configured-only", "response-one", "Visible answer."))
        self.assertEqual(saved["_exegesis_native"], [chunk.model_dump() for chunk in chunks])
        self.assertEqual("".join(event.text for event in events if event.kind == "reasoning_delta"), "Hidden trace.")
        self.assertTrue(all(client["http_client"].is_closed for client in clients))
        self.assertFalse(backend._streams)

    async def test_observer_uses_verified_local_route_not_project_label_for_transcripts(self):
        from dataclasses import replace
        from exegesis_textual.services.model_run_observer import ModelRunObserver, ModelContextPolicyError
        from exegesis_textual.workflow.mistral_chat import ShellChatContext, ChatMessage

        service = SimpleNamespace(active_confidentiality_profile="standard", record_instruction_message=Mock(), record_model_request_event=Mock())
        host = SimpleNamespace(_project_ready=True, _engine_adapter=SimpleNamespace(service=service), _trust_io=AsyncMock(return_value="qa-instruction"))
        context = ShellChatContext("QA", "Archive", "transcript", "PRIVATE_TRANSCRIPT", "local-confidential", "")
        messages = [ChatMessage("user", "Quoted archive", local_only=True)]
        for settings in (ModelSettings(), ModelSettings(provider="local_openai", model="qa", endpoint_url="http://192.168.1.2:1234")):
            with self.assertRaises(ModelContextPolicyError):
                await ModelRunObserver(host).begin(settings, context, messages, "chat", "qa")
        host._trust_io.assert_not_called()
        local = ModelSettings(provider="local_openai", model="qa", endpoint_url="http://127.0.0.1:1234")
        with self.assertRaises(ModelContextPolicyError):
            await ModelRunObserver(host).begin(local, replace(context, confidentiality_mode="non-confidential"), messages, "chat", "qa")
        host._trust_io.assert_not_called()
        token = await ModelRunObserver(host).begin(local, context, messages, "chat", "qa")
        self.assertIs(token[0], service)
        self.assertEqual(host._trust_io.await_count, 2)
        host._trust_io.assert_awaited_with(service.record_model_request_event, "started", token[2])

    async def test_observer_refuses_transcript_selection_before_recording_or_provider(self):
        from exegesis_textual.services.model_run_observer import ModelRunObserver, ModelContextPolicyError
        from exegesis_textual.workflow.mistral_chat import ShellChatContext, ChatMessage
        host = SimpleNamespace(_project_ready=True, _engine_adapter=SimpleNamespace(service=SimpleNamespace(active_confidentiality_profile="standard")), _trust_io=AsyncMock())
        context = ShellChatContext("Project", "Transcript", "transcript", "", "non-confidential", "", selected_text="PRIVATE_TRANSCRIPT")
        with self.assertRaises(ModelContextPolicyError):
            await ModelRunObserver(host).begin(ModelSettings(), context, [ChatMessage("user", "Summarize")], "summary", "chat")
        host._trust_io.assert_not_called()

    async def test_keyring_presence_refresh_is_off_loop_and_rendering_uses_no_secrets(self):
        import threading
        from exegesis_textual.services.credentials import KeyringCredentialStore

        owner = threading.get_ident()
        reads = []

        class SlowOSStore(KeyringCredentialStore):
            def get_secret(self, account):
                self_test.assertNotEqual(threading.get_ident(), owner)
                reads.append(account)
                return "synthetic-key" if account == "mistral" else ""

        self_test = self
        backend = MistralChatBackend(SlowOSStore())
        self.assertFalse(backend.has_api_key("mistral"))
        await backend.refresh_credentials()
        read_count = len(reads)
        for _ in range(10):
            self.assertTrue(backend.has_api_key("mistral"))
            self.assertFalse(backend.has_api_key("local_openai"))
        self.assertEqual(len(reads), read_count)
        self.assertTrue(all(isinstance(value, bool) for value in backend._credential_presence.values()))

    async def test_local_connection_test_rejects_remote_host_before_request(self):
        backend = MistralChatBackend(InMemoryCredentialStore())
        with patch.object(backend, "_complete_local_openai_once", new_callable=AsyncMock) as request:
            result = await backend.test_connection(ModelSettings(provider="local_openai", model="fixture", endpoint_url="https://example.invalid"))
        self.assertFalse(result.ok)
        request.assert_not_awaited()

    def test_billing_and_rate_limits_do_not_trigger_compaction(self):
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        backend = MistralChatBackend(InMemoryCredentialStore())
        billing = backend._format_provider_error(RuntimeError("429 insufficient_quota"), provider="openai")
        rate = backend._format_provider_error(RuntimeError("429 rate_limit_exceeded"), provider="openai")
        context = backend._format_provider_error(RuntimeError("400 context_length_exceeded"), provider="openai")
        self.assertIn("billing", billing)
        self.assertFalse(WorkflowPane._is_context_limit_error(billing))
        self.assertFalse(WorkflowPane._is_context_limit_error(rate))
        self.assertTrue(WorkflowPane._is_context_limit_error(context))

    def test_provider_error_events_carry_a_structured_context_limit_kind(self):
        from exegesis_textual.workflow import provider_errors
        backend = MistralChatBackend(InMemoryCredentialStore())
        cases = (("429 insufficient_quota context window", ""), ("429 rate_limit_exceeded", ""),
                 ("400 context_length_exceeded", provider_errors.CONTEXT_LIMIT_ERROR), ("500 internal", ""))
        for raw, kind in cases:
            with self.subTest(raw=raw):
                event = backend._provider_error_event(RuntimeError(raw), provider="openai")
                self.assertEqual((event.kind, event.error_kind), ("error", kind))
                self.assertEqual(event.error, backend._format_provider_error(RuntimeError(raw), provider="openai"))
        connection = provider_errors.describe_provider_error(
            RuntimeError("400 context_length_exceeded"), provider="openai", for_connection=True)
        self.assertEqual(connection[1], "")

    async def test_reply_limit_stops_provider_and_discards_unfinished_output(self):
        from exegesis_textual.workflow.mistral_chat import ChatEvent, ChatMessage, ShellChatContext

        backend = MistralChatBackend(InMemoryCredentialStore())
        token = ("request", "instruction")
        backend.request_observer = SimpleNamespace(
            begin=AsyncMock(return_value=token), finish=AsyncMock(),
        )
        context = ShellChatContext("Project", "Document", "draft", "Source", "non-confidential", "")
        settings = ModelSettings(
            provider="local_openai", model="synthetic", endpoint_url="http://127.0.0.1:11434/v1",
        )
        closed = []

        for over_limit in (False, True):
            with self.subTest(over_limit=over_limit):
                backend.request_observer.finish.reset_mock()

                async def provider(*args, **kwargs):
                    try:
                        yield ChatEvent(kind="reasoning_delta", text="r")
                        yield ChatEvent(kind="assistant_delta", text="é" * 999_999)
                        if over_limit:
                            yield ChatEvent(kind="assistant_delta", text="x")
                            self.fail("The provider stream continued after the limit.")
                        yield ChatEvent(kind="assistant_done", replay_content={"model": "synthetic"})
                    finally:
                        closed.append(over_limit)

                with patch.object(backend, "model_settings", return_value=settings), patch(
                    "exegesis_textual.workflow.provider_streams.stream_local_openai", provider
                ):
                    events = [event async for event in backend.stream_reply(
                        "chat", [ChatMessage("user", "Draft this")], context, request_mode="draft",
                    )]
                self.assertIs(closed[-1], over_limit)
                if over_limit:
                    self.assertEqual([event.kind for event in events], ["reasoning_delta", "error"])
                    self.assertEqual(events[-1].error_kind, "model_reply_too_large")
                    backend.request_observer.finish.assert_awaited_once_with(token, "failed", "", None)
                else:
                    self.assertEqual(events[-1].kind, "assistant_done")
                    self.assertEqual(len(events[-2].text), 999_999)

    async def test_live_request_observer_refuses_to_invent_a_notebook_instruction(self):
        from exegesis_engine.api.app_service import ExegesisAppService
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_textual.services.model_run_observer import ModelRunObserver
        from exegesis_textual.workflow.mistral_chat import ChatEvent, ChatMessage, ShellChatContext

        async def trust_io(function, *args, **kwargs):
            return await asyncio.to_thread(function, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            service = ExegesisAppService(confidentiality_profile="standard")
            self.addCleanup(service.close)
            adapter = ShellEngineAdapter(service, trusted_ui_boundary=True)
            adapter.open_project(Path(tmp), password="observer-test-password")
            host = SimpleNamespace(_project_ready=True, _engine_adapter=adapter, _trust_io=trust_io)
            backend = MistralChatBackend(InMemoryCredentialStore())
            backend.request_observer = ModelRunObserver(host)
            context = ShellChatContext("Project", "Document", "draft", "Synthetic source", "non-confidential", "")

            async def provider_reply(*args):
                yield ChatEvent(kind="assistant_done", replay_content={"model": "synthetic-provider"})

            with (
                patch.object(backend, "model_settings", return_value=ModelSettings()),
                patch.object(backend, "_stream_reply_with_settings", side_effect=provider_reply) as provider,
            ):
                events = [
                    event async for event in backend.stream_reply(
                        "chat-main", [ChatMessage("assistant", "Prior answer."), ChatMessage("user", "  ")], context,
                    )
                ]

            provider.assert_not_called()
            self.assertEqual([(event.kind, event.error) for event in events], [
                ("error", "Enter a Notebook message before requesting a model response."),
            ])
            db = service._project_store.db
            self.assertFalse(db.get_audit_events("action.request.record_instruction_message"))
            self.assertFalse(db.get_audit_events("instruction.notebook.recorded"))
            self.assertFalse(db.get_audit_events("model.request.started"))

    async def test_live_request_observer_persists_instruction_and_actual_model(self):
        from exegesis_engine.api.app_service import ExegesisAppService
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_textual.services.model_run_observer import ModelRunObserver
        from exegesis_textual.workflow.mistral_chat import ChatEvent, ChatMessage, ShellChatContext
        class Host:
            _project_ready = True
            async def _trust_io(self, function, *args, **kwargs):
                return await asyncio.to_thread(function, *args, **kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            host = Host()
            host._engine_adapter = ShellEngineAdapter(ExegesisAppService(confidentiality_profile="standard"), trusted_ui_boundary=True)
            host._engine_adapter.open_project(Path(tmp), password="observer-test-password")
            service = host._engine_adapter.service
            self.addCleanup(service.close)
            db = service._project_store.db
            backend = MistralChatBackend(InMemoryCredentialStore())
            backend.request_observer = ModelRunObserver(host)
            starts_before_dispatch = []
            responses_before_dispatch = []
            async def reply(*args):
                starts_before_dispatch.extend(db.get_audit_events("model.request.started"))
                responses_before_dispatch.extend(db.get_audit_events("action.response.record_model_request_event"))
                yield ChatEvent(kind="assistant_delta", text="Synthetic answer")
                yield ChatEvent(kind="assistant_done", replay_content={"model": "actual-model-version"})
            context = ShellChatContext("Project", "Document", "draft", "Synthetic source", "non-confidential", "")
            with patch.object(backend, "model_settings", return_value=ModelSettings()), patch.object(backend, "_stream_reply_with_settings", reply):
                events = [event async for event in backend.stream_reply("chat-main", [ChatMessage("user", "Synthetic question")], context)]
            instruction_id = events[-1].instruction_message_id
            self.assertIsNotNone(instruction_id)
            message = db.get_instruction_message(instruction_id)
            self.assertEqual(message["instruction_text"], "Synthetic question")
            self.assertTrue(db.instruction_link_session_matches(message["session_id"], "sessions/chat-main.md"))
            request, = db.get_audit_events("action.request.record_instruction_message")
            response, = db.get_audit_events("action.response.record_instruction_message")
            instruction, = db.get_audit_events("instruction.notebook.recorded")
            self.assertEqual(request["payload"]["source"], "user_ui")
            self.assertEqual(response["payload"]["source"], "user_ui")
            self.assertEqual(response["payload"]["status"], "completed")
            self.assertEqual(request["payload"]["request_id"], response["payload"]["request_id"])
            self.assertEqual(request["payload"]["request_id"], instruction["payload"]["request_id"])
            self.assertNotIn("Synthetic question", repr((request, response, instruction)))
            starts, = db.get_audit_events("model.request.started")
            completes, = db.get_audit_events("model.request.completed")
            self.assertEqual(starts_before_dispatch, [starts])
            self.assertEqual(len(responses_before_dispatch), 1)
            phase_requests = db.get_audit_events("action.request.record_model_request_event")
            phase_responses = db.get_audit_events("action.response.record_model_request_event")
            self.assertEqual(len(phase_requests), 2)
            self.assertEqual(len(phase_responses), 2)
            self.assertIn(responses_before_dispatch[0], phase_responses)
            self.assertEqual(starts["event_type"], "model.request.started")
            self.assertEqual(completes["event_type"], "model.request.completed")
            for receipt in (*phase_requests, *phase_responses):
                self.assertEqual(receipt["payload"]["source"], "user_ui")
            for response in phase_responses:
                self.assertEqual(response["payload"]["status"], "completed")
            for observation in (starts, completes, *phase_requests, *phase_responses):
                self.assertEqual(observation["payload"]["request_id"], starts["payload"]["request_id"])
                for text in ("Synthetic source", "Synthetic question", "Synthetic answer"):
                    self.assertNotIn(text, repr(observation))
            run = service.get_model_run(instruction_id.removeprefix("inst-"))
            self.assertEqual(run["model_id"], "actual-model-version")
            self.assertEqual(run["output_text"], "Synthetic answer")
            self.assertEqual(run["instruction_message_id"], instruction_id)
            run_request, = db.get_audit_events("action.request.record_model_run")
            run_response, = db.get_audit_events("action.response.record_model_run")
            producing_run, = db.get_audit_events("model_run.recorded")
            for event in (run_request, run_response, producing_run):
                self.assertEqual(event["payload"]["request_id"], run_request["payload"]["request_id"])
                self.assertNotIn("Synthetic answer", repr(event))
            self.assertEqual(run_request["payload"]["source"], "user_ui")
            self.assertEqual(run_response["payload"]["source"], "user_ui")
            self.assertEqual(run_response["payload"]["status"], "completed")
            item = host._engine_adapter.create_document(category="Summaries", title="Summary", content="Synthetic answer",
                document_type="summary", model_run_id=instruction_id.removeprefix("inst-"))
            history = host._engine_adapter.document_history(item.id)
            self.assertEqual(history[0]["authorship"]["producing_model_id"], "actual-model-version")
            with self.assertRaises(Exception):
                host._engine_adapter.create_document(category="Summaries", title="Forged", content="Different answer",
                    document_type="summary", model_run_id=instruction_id.removeprefix("inst-"))

    async def test_local_tool_arguments_are_assembled_before_dispatch(self):
        backend = MistralChatBackend(InMemoryCredentialStore())
        settings = ModelSettings(provider="local_openai", model="local-test")
        kwargs_seen = []

        async def chunks():
            for fragment in (
                {"index": 0, "id": "call-1", "function": {"name": "search_documents", "arguments": '{"query":'}},
                {"index": 0, "function": {"arguments": '"leadership"}'}},
            ):
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[fragment], content=None))])

        class FakeClient:
            def __init__(self, **kwargs):
                kwargs_seen.append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=chunks())))

        with patch("openai.AsyncOpenAI", FakeClient):
            events = [event async for event in backend._stream_local_openai(chat_slug="chat", settings=settings,
                api_key="local", system_prompt="synthetic", messages=[], tools=None)]
        self.assertEqual([event.kind for event in events], ["tool_call"])
        self.assertEqual(events[0].tool_call.arguments, {"query": "leadership"})
        client = kwargs_seen[0]["http_client"]
        self.assertFalse(client.trust_env)
        self.assertFalse(client.follow_redirects)
        self.assertTrue(client.is_closed)


if __name__ == "__main__":
    unittest.main()
