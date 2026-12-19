"""A refused connection to the configured loopback model server names the server and points to Model Settings."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

import httpx
import httpx2
import openai

from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_settings import LOCAL_OPENAI_PROVIDER, OPENAI_PROVIDER, default_model_settings_for_provider
from exegesis_textual.workflow import local_reasoning
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.provider_errors import describe_provider_error
from exegesis_textual.workflow.provider_streams import INCOMPLETE_RESPONSE_MESSAGE

ENDPOINT = "http://127.0.0.1:8765"


def _refused(endpoint=ENDPOINT, *, module=httpx2):
    request = httpx2.Request("POST", f"{endpoint}/v1/chat/completions")
    error = openai.APIConnectionError(request=request)
    error.__cause__ = module.ConnectError("[Errno 61] Connection refused")
    return error


def _local_settings(endpoint=ENDPOINT):
    return replace(default_model_settings_for_provider(LOCAL_OPENAI_PROVIDER), model="qa-loopback-model", endpoint_url=endpoint)


def _stream_local(settings, handler):
    """Run the real local stream with only the HTTP transport replaced, and return its events and request URLs."""
    attempts = []
    real_factory = local_reasoning.local_openai_http_client

    async def recording(request):
        attempts.append(str(request.url))
        return await handler(request)

    def scripted_client():
        client = real_factory()
        client._transport = httpx2.MockTransport(recording)
        return client

    backend = MistralChatBackend(InMemoryCredentialStore({}))

    async def run():
        with patch.object(local_reasoning, "local_openai_http_client", side_effect=scripted_client):
            return [event async for event in backend._stream_local_openai(
                chat_slug="fixture", settings=settings, api_key="", system_prompt="Synthetic",
                messages=[{"role": "user", "content": "Synthetic"}], tools=None,
            )]

    return asyncio.run(run()), attempts


class LocalServerUnreachableCopyTests(unittest.TestCase):
    def _assert_names(self, message, address):
        self.assertIn(f"local model server at {address}", message)
        self.assertIn("No request was sent", message)
        self.assertIn("Model Settings", message)
        for leaked in ("Errno", "ConnectError", "Connection error", "/v1", "chat/completions", "Traceback"):
            self.assertNotIn(leaked, message)

    def test_refused_loopback_connection_names_host_and_port(self):
        for endpoint, address in (
            ("http://127.0.0.1:8765", "127.0.0.1:8765"),
            ("http://localhost:8765/v1", "localhost:8765"),
            ("http://[::1]:8765", "[::1]:8765"),
            ("127.0.0.1:1234", "127.0.0.1:1234"),
            ("http://127.0.0.1/v1", "127.0.0.1:80"),
        ):
            for module in (httpx, httpx2):
                with self.subTest(endpoint=endpoint, module=module.__name__):
                    message, kind = describe_provider_error(_refused(endpoint, module=module), provider=LOCAL_OPENAI_PROVIDER,
                                                            local_endpoint=endpoint)
                    self._assert_names(message, address)
                    self.assertEqual(kind, "")
        message, _kind = describe_provider_error(ConnectionRefusedError(61, "Connection refused"),
                                                 provider=LOCAL_OPENAI_PROVIDER, local_endpoint=ENDPOINT)
        self._assert_names(message, "127.0.0.1:8765")

    def test_other_failures_and_endpoints_keep_their_existing_copy(self):
        def raises(error_type, text):
            async def handler(request):
                raise error_type(text, request=request)
            return handler

        cases = (
            ("timeout", _local_settings(), raises(httpx2.ConnectTimeout, "timed out"), INCOMPLETE_RESPONSE_MESSAGE),
            ("accepted then dropped", _local_settings(), raises(httpx2.RemoteProtocolError, "Server disconnected"),
             INCOMPLETE_RESPONSE_MESSAGE),
            # The app refuses a non-loopback local endpoint before any stream starts; driven directly, the
            # transport's own loopback refusal must still win over the new copy.
            ("non-loopback endpoint", _local_settings("http://192.168.1.20:8765"),
             raises(httpx2.ConnectError, "[Errno 61] Connection refused"),
             "Could not verify a loopback model connection. No request was sent."),
        )
        for name, settings, handler, expected in cases:
            with self.subTest(case=name):
                events, _attempts = _stream_local(settings, handler)
                self.assertEqual([(event.kind, event.error) for event in events], [("error", expected)])
        for name, provider, kwargs in (("cloud provider", OPENAI_PROVIDER, {}), ("no endpoint given", LOCAL_OPENAI_PROVIDER, {}),
                                       ("connection test", LOCAL_OPENAI_PROVIDER, {"for_connection": True})):
            with self.subTest(case=name):
                message = describe_provider_error(_refused(), provider=provider, **kwargs)[0]
                self.assertEqual(message, "The connection test failed. Check the network and your connection settings, then try again."
                                 if kwargs else INCOMPLETE_RESPONSE_MESSAGE)

    def test_stopped_local_server_stream_reports_the_endpoint_without_any_other_attempt(self):
        async def stopped_server(request):
            raise httpx2.ConnectError("[Errno 61] Connection refused", request=request)

        events, attempts = _stream_local(_local_settings(), stopped_server)
        self.assertEqual([event.kind for event in events], ["error"])
        self._assert_names(events[0].error, "127.0.0.1:8765")
        self.assertTrue(attempts)
        self.assertEqual({url.split("/v1")[0] for url in attempts}, {ENDPOINT})


if __name__ == "__main__":
    unittest.main()
