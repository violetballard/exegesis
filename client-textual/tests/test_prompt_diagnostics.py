from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from exegesis_engine.storage.redaction import redact_support_bundle_data
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.services.projects import LOCAL_DEVELOPER_ENV
from exegesis_textual.workflow import mistral_chat
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


def _manifest() -> dict:
    return json.loads(mistral_chat.DEFAULT_SYSTEM_PROMPT_MANIFEST_PATH.read_text(encoding="utf-8"))


class SystemPromptDiagnosticLabelTests(unittest.TestCase):
    def test_packaged_prompt_label_names_id_version_and_short_hash_only(self) -> None:
        manifest = _manifest()
        with patch.dict(os.environ, {}, clear=True):
            label = MistralChatBackend().system_prompt_diagnostic_label()
        self.assertEqual(label, f"{manifest['prompt_id']}@{manifest['version']} ({manifest['sha256'][:12]})")
        prompt = mistral_chat.DEFAULT_SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")
        self.assertNotIn(prompt.strip()[:40], label)
        self.assertNotIn(str(mistral_chat.DEFAULT_SYSTEM_PROMPT_PATH.parent), label)
        # The label must survive the support-bundle redactor unchanged.
        diagnostics = {"diagnostics": {"system_instructions": label}}
        self.assertEqual(redact_support_bundle_data(diagnostics), diagnostics)

    def test_failed_integrity_check_is_reported_without_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch.object(
            mistral_chat, "DEFAULT_SYSTEM_PROMPT_MANIFEST_PATH", Path(tmp) / "missing.manifest.json"
        ):
            label = MistralChatBackend().system_prompt_diagnostic_label()
        self.assertEqual(label, "unavailable (integrity check failed)")

    def test_developer_override_is_named_without_its_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "override.md"
            override.write_text("Override instructions.", encoding="utf-8")
            with patch.dict(os.environ, {LOCAL_DEVELOPER_ENV: "1", "EXEGESIS_SYSTEM_PROMPT_PATH": str(override)}, clear=True):
                label = MistralChatBackend().system_prompt_diagnostic_label()
        self.assertEqual(label, "developer override (unverified)")
        self.assertNotIn(tmp, label)


class SupportBundlePromptIdentityTests(unittest.TestCase):
    def test_support_bundle_export_carries_the_prompt_identity(self) -> None:
        written = {}

        def write(project_root, bundle_id, payload):
            written["payload"] = payload
            return Path(project_root) / ".support" / f"{bundle_id}.json"

        async def trust_io(function, *args, **kwargs):
            return function(*args, **kwargs)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self.addCleanup(adapter.service.close)
        adapter.open_project(Path(tmp.name))
        host = SimpleNamespace(
            _engine_adapter=adapter,
            _workflow_backend=SimpleNamespace(system_prompt_diagnostic_label=lambda: "exegesis.writer@1 (0123456789ab)"),
            push_screen_wait=AsyncMock(side_effect=["create", None]),
            _trust_io=trust_io,
            _set_status=MagicMock(),
        )
        with patch("exegesis_textual.services.support_export.write_project_support_bundle", side_effect=write):
            asyncio.run(TrustControllerMixin.action_support_bundle(host))
        host._set_status.assert_not_called()
        self.assertEqual(written["payload"]["diagnostics"], {"system_instructions": "exegesis.writer@1 (0123456789ab)"})

    def test_support_bundle_refuses_same_path_reopen_after_review_starts(self) -> None:
        for phase in ("prompt", "export"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adapter = ShellEngineAdapter(trusted_ui_boundary=True)
                try:
                    adapter.open_project(root)
                    opening = adapter.current_project_opening

                    async def choose(modal):
                        if modal.title_text == "Local Support Bundle":
                            if phase == "prompt":
                                adapter.open_project(root)
                            return "create"
                        self.assertEqual(modal.title_text, "Support Bundle Not Saved")
                        return None

                    async def trust_io(function, *args, **kwargs):
                        if phase == "export":
                            adapter.open_project(root)
                        return function(*args, **kwargs)

                    host = SimpleNamespace(
                        _engine_adapter=adapter, _workflow_backend=SimpleNamespace(),
                        push_screen_wait=choose, _trust_io=AsyncMock(side_effect=trust_io), _set_status=MagicMock(),
                    )
                    with patch("exegesis_textual.services.support_export.write_project_support_bundle") as write:
                        asyncio.run(TrustControllerMixin.action_support_bundle(host))
                    write.assert_not_called()
                    self.assertEqual(host._trust_io.await_count, int(phase == "export"))
                    host._set_status.assert_called_once_with("Support bundle not saved.")
                    self.assertIsNot(adapter.current_project_opening, opening)
                    self.assertEqual(adapter.project_database.get_all_support_bundles(), [])
                finally:
                    adapter.service.close()


if __name__ == "__main__":
    unittest.main()
