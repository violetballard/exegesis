"""A saved local endpoint Exegesis will not use is explained by its real reason, not by a missing API key."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

from textual.widgets import Button, Input, Static

from textual.app import App

from exegesis_textual.layout.model_settings_modal import (
    MODEL_SETTINGS_CANCEL_ID,
    MODEL_SETTINGS_LOCAL_ENDPOINT_ID,
    MODEL_SETTINGS_LOCAL_MODEL_ID,
    MODEL_SETTINGS_STATUS_ID,
    ModelSettingsModal,
)
from exegesis_textual.services import model_settings
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_settings import (
    LOCAL_OPENAI_PROVIDER,
    MISTRAL_PROVIDER,
    ModelSettings,
    default_model_settings_for_provider,
)
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.workflow_pane import WORKFLOW_COMPOSER_INPUT_ID, WorkflowPane
from test_terminal_mistral_chat import ShellWorkflowTestApp

LAN_ENDPOINT = "http://192.168.1.20:1234/v1"
RULE = "Exegesis sends local model requests only to localhost, 127.0.0.1 or [::1]."


def local_endpoint_problem(settings):
    # Looked up at call time, so the Notebook tests below also run (and fail on their copy) before the fix.
    return model_settings.local_endpoint_problem(settings)


def local_model_id_problem(settings):
    return model_settings.local_model_id_problem(settings)


def _local(endpoint: str, model: str = "qa-local-model"):
    return replace(default_model_settings_for_provider(LOCAL_OPENAI_PROVIDER), model=model, endpoint_url=endpoint)


LAN_REASON = f"The local endpoint 192.168.1.20:1234 is not a supported local endpoint. {RULE}"
LAN_ACTION = "Change the local endpoint address in Model Settings to one of these."
MODEL_ID_COPY = "No local model ID is saved. No request was sent.\n\nEnter the local model ID in Model Settings."
INTRO = "Configure the notebook model provider. API keys are stored in the system keyring."


class LocalEndpointProblemTests(unittest.TestCase):
    def test_an_endpoint_on_another_host_names_only_its_host_and_port(self) -> None:
        for endpoint, address in (
            (LAN_ENDPOINT, "192.168.1.20:1234"),
            ("192.168.1.20:1234", "192.168.1.20:1234"),
            ("http://qauser:s3cret-pass@10.0.0.5:8080/v1?token=abc123#fragQ7", "10.0.0.5:8080"),
            ("https://models.lan/v1", "models.lan:443"),
            ("http://gpu-box.local/v1", "gpu-box.local:80"),
            ("http://192.168.1.5:0/v1", "192.168.1.5:0"),
            ("http://[fd00::5]:8080/v1", "[fd00::5]:8080"),
            ("http://127.0.0.2:1234/v1", "127.0.0.2:1234"),
        ):
            with self.subTest(endpoint=endpoint):
                problem = local_endpoint_problem(_local(endpoint))
                self.assertIsNotNone(problem)
                self.assertEqual(problem.reason, f"The local endpoint {address} is not a supported local endpoint. {RULE}")
                self.assertEqual((problem.action, problem.label), (LAN_ACTION, "Local endpoint not supported"))
                text = " ".join(problem)
                for leaked in ("API key", "/v1", "qauser", "s3cret", "token", "abc123", "fragQ7", "http"):
                    self.assertNotIn(leaked, text)

    def test_a_loopback_host_in_a_form_exegesis_refuses_is_not_echoed(self) -> None:
        for endpoint in (
            "http://localhost:1234/v1?token=abc123",
            "http://admin:s3cret-pass@127.0.0.1:1234/v1",
            "http://[::1]:1234/v1#fragQ7",
            "http://localhost:0/v1",
            "ftp://192.168.1.20/v1",
            "http://192.168.1.20:99999/v1",
            "http://bad\\host:1234",
        ):
            with self.subTest(endpoint=endpoint):
                problem = local_endpoint_problem(_local(endpoint))
                self.assertIsNotNone(problem)
                self.assertIn("not one Exegesis can use", problem.reason)
                self.assertIn("localhost, 127.0.0.1 or [::1] with a valid port", problem.reason)
                self.assertEqual(problem.action, "Correct the local endpoint address in Model Settings.")
                text = " ".join(problem)
                for leaked in ("API key", "abc123", "admin", "s3cret", "fragQ7", "192.168", "99999", "bad", ":0"):
                    self.assertNotIn(leaked, text)

    def test_loopback_endpoints_and_other_providers_have_no_endpoint_problem(self) -> None:
        for settings in (
            _local("http://127.0.0.1:1234"), _local("localhost:8080"), _local("http://[::1]:8080/v1"),
            # A loopback endpoint without a model ID is a model ID problem, not an endpoint problem.
            _local("http://127.0.0.1:1234", model=""),
            default_model_settings_for_provider(MISTRAL_PROVIDER),
        ):
            with self.subTest(provider=settings.provider, endpoint=settings.endpoint_url, model=settings.model):
                self.assertIsNone(local_endpoint_problem(settings))

    def test_a_loopback_endpoint_without_a_model_id_asks_for_the_model_id(self) -> None:
        for settings in (ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model=""), _local("http://127.0.0.1:1234", model=" "),
                         _local("localhost:8080", model="")):
            with self.subTest(endpoint=settings.endpoint_url, model=settings.model):
                self.assertEqual(local_model_id_problem(settings), (
                    "No local model ID is saved.", "Enter the local model ID in Model Settings.", "Enter a local model ID"))
        # A complete profile, a refused endpoint (reported as the endpoint) and a cloud provider have no model ID problem.
        for settings in (_local("http://127.0.0.1:1234"), _local(LAN_ENDPOINT, model=""),
                         default_model_settings_for_provider(MISTRAL_PROVIDER)):
            with self.subTest(provider=settings.provider, endpoint=settings.endpoint_url, model=settings.model):
                self.assertIsNone(local_model_id_problem(settings))


class LocalEndpointModelSettingsStatusTests(unittest.IsolatedAsyncioTestCase):
    async def _status(self, settings, **options):
        app = App()
        async with app.run_test() as pilot:
            await app.push_screen(ModelSettingsModal(settings=settings, has_api_key=False, **options))
            await pilot.pause()
            focused = app.focused.id if app.focused is not None else None
            return str(app.screen.query_one(f"#{MODEL_SETTINGS_STATUS_ID}", Static).render()), focused

    async def test_model_settings_names_a_refused_saved_endpoint_and_focuses_it(self) -> None:
        for options in ({}, {"secure_storage_available": False, "secure_storage_message": "Secure storage locked."}):
            with self.subTest(**options):
                status, focused = await self._status(_local(LAN_ENDPOINT), **options)
                self.assertEqual(status, f"Status: {LAN_REASON} {LAN_ACTION}")
                self.assertEqual(focused, MODEL_SETTINGS_LOCAL_ENDPOINT_ID)

    async def test_first_launch_and_other_profiles_keep_their_opening_status(self) -> None:
        intro = INTRO
        fresh_install = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="")
        for settings, options, expected in (
            (fresh_install, {"first_launch": True}, intro),
            (fresh_install, {}, intro),
            (_local("http://127.0.0.1:1234"), {}, intro),
            (default_model_settings_for_provider(MISTRAL_PROVIDER), {}, intro),
            (default_model_settings_for_provider(MISTRAL_PROVIDER),
             {"secure_storage_available": False, "secure_storage_message": "Secure storage locked."},
             "Status: Secure storage locked."),
        ):
            with self.subTest(provider=settings.provider, model=settings.model, **options):
                status, _focused = await self._status(settings, **options)
                self.assertEqual(status, expected)


class LocalEndpointSendCopyTests(unittest.IsolatedAsyncioTestCase):
    async def _app(self, settings):
        backend = MistralChatBackend(InMemoryCredentialStore({}))
        self.enterContext(patch.object(backend, "model_settings", return_value=settings))
        stream = self.enterContext(patch.object(backend, "stream_reply", side_effect=AssertionError("No request may start")))
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        # Onboarding is finished, as it is before anyone can send from the Notebook.
        app._data_handling_acknowledged = app._sharing_choice_recorded = True
        return backend, stream, app

    async def _wait_for_model_settings(self, app, pilot):
        deadline = asyncio.get_running_loop().time() + 20
        while not isinstance(app.screen, ModelSettingsModal):
            self.assertLess(asyncio.get_running_loop().time(), deadline, "Model Settings did not open")
            await pilot.pause(0.05)
        await pilot.pause()
        return str(app.screen.query_one(f"#{MODEL_SETTINGS_STATUS_ID}", Static).render())

    async def _close_model_settings(self, app, pilot):
        app.screen.query_one(f"#{MODEL_SETTINGS_CANCEL_ID}", Button).press()
        await pilot.pause()

    async def test_send_with_a_lan_endpoint_says_why_and_model_settings_opens_with_that_reason(self) -> None:
        backend, stream, app = await self._app(_local(LAN_ENDPOINT))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Summarize the draft"
            workflow.send_active_message()
            status = await self._wait_for_model_settings(app, pilot)

            self.assertEqual(workflow._status_message, f"{LAN_REASON} No request was sent.\n\n{LAN_ACTION}")
            self.assertEqual(workflow._status_label, "Local endpoint not supported")
            self.assertEqual(status, f"Status: {LAN_REASON} {LAN_ACTION}")
            self.assertNotIn("API key", workflow._status_message + status)
            # The rule itself is unchanged: the endpoint is still refused and nothing was sent.
            self.assertFalse(backend.is_configured())
            stream.assert_not_called()
            self.assertFalse(workflow.active_chat.generating)
            self.assertEqual(workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value, "Summarize the draft")
            await self._close_model_settings(app, pilot)

    async def test_a_summary_with_a_lan_endpoint_opens_model_settings_with_the_reason(self) -> None:
        _backend, stream, app = await self._app(_local(LAN_ENDPOINT))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertIsNone(app._request_summary("short", 100))
            status = await self._wait_for_model_settings(app, pilot)
            self.assertEqual(status, f"Status: {LAN_REASON} {LAN_ACTION}")
            stream.assert_not_called()
            await self._close_model_settings(app, pilot)

    async def _send(self, app, pilot):
        workflow = app.query_one(WorkflowPane)
        workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Summarize the draft"
        workflow.send_active_message()
        status = await self._wait_for_model_settings(app, pilot)
        return workflow, status

    async def test_send_without_a_local_model_id_asks_for_it_and_focuses_the_model_id_field(self) -> None:
        # A fresh install's default profile: the local provider, a loopback endpoint and no model ID.
        for settings in (ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model=""), _local("http://127.0.0.1:1234", model="")):
            with self.subTest(endpoint=settings.endpoint_url):
                backend, stream, app = await self._app(settings)
                async with app.run_test() as pilot:
                    await pilot.pause()
                    workflow, status = await self._send(app, pilot)
                    self.assertEqual((workflow._status_message, workflow._status_label), (MODEL_ID_COPY, "Enter a local model ID"))
                    self.assertNotIn("API key", workflow._status_message)
                    # Model Settings keeps its usual opening text and starts in the model ID field.
                    self.assertEqual(status, INTRO)
                    self.assertEqual(app.focused.id, MODEL_SETTINGS_LOCAL_MODEL_ID)
                    self.assertFalse(backend.is_configured())
                    stream.assert_not_called()
                    self.assertEqual(workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value, "Summarize the draft")
                    await self._close_model_settings(app, pilot)

    async def test_a_refused_endpoint_is_reported_before_a_missing_model_id(self) -> None:
        _backend, stream, app = await self._app(_local(LAN_ENDPOINT, model=""))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow, status = await self._send(app, pilot)
            self.assertEqual(workflow._status_message, f"{LAN_REASON} No request was sent.\n\n{LAN_ACTION}")
            self.assertEqual(status, f"Status: {LAN_REASON} {LAN_ACTION}")
            self.assertEqual(app.focused.id, MODEL_SETTINGS_LOCAL_ENDPOINT_ID)
            stream.assert_not_called()
            await self._close_model_settings(app, pilot)

    async def test_a_cloud_provider_without_a_key_keeps_the_api_key_copy(self) -> None:
        _backend, stream, app = await self._app(default_model_settings_for_provider(MISTRAL_PROVIDER))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow, status = await self._send(app, pilot)
            self.assertEqual((workflow._status_message, workflow._status_label),
                             ("Open Model Settings and save an API key before using model actions.", "Set up a model in Settings"))
            self.assertNotIn("local", status.casefold())
            stream.assert_not_called()
            await self._close_model_settings(app, pilot)

if __name__ == "__main__":
    unittest.main()
