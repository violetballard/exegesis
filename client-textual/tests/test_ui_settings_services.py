from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from exegesis_textual.services import projects, setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore


class SetupServicesTests(unittest.TestCase):
    def test_cloud_context_policy_and_retired_budget_normalization(self):
        from exegesis_textual.services.model_settings import (
            MISTRAL_MEDIUM_MODEL, MISTRAL_SMALL_MODEL, MODEL_CATALOG,
            default_profile_for_provider, normalize_provider_profile,
        )
        for model in MODEL_CATALOG.values():
            with self.subTest(model=model.model):
                if model.provider == "openai":
                    choices, default = (272_000, 1_000_000), 272_000
                elif model.model in {MISTRAL_SMALL_MODEL, MISTRAL_MEDIUM_MODEL}:
                    choices, default = (256_000,), 256_000
                else:
                    choices, default = (1_000_000,), 1_000_000
                self.assertEqual(model.context_windows, choices)
                self.assertEqual(model.default_context_window, default)
                self.assertEqual(model.supports_context_selector(), model.provider == "openai")
                profile = default_profile_for_provider(model.provider)
                if profile.model == model.model:
                    self.assertEqual(profile.context_window_tokens, default)
        for provider, old, expected in (("claude", 256_000, 1_000_000), ("google", 200_000, 1_000_000),
                                        ("mistral", 1_000_000, 256_000), ("openai", 270_000, 272_000),
                                        ("openai", 512_000, 1_000_000), ("local_openai", 200_000, 200_000)):
            with self.subTest(provider=provider, old=old):
                self.assertEqual(normalize_provider_profile(provider, {"context_window_tokens": old}).context_window_tokens, expected)
        for provider in ("claude", "google", "openai", "mistral"):
            profile = normalize_provider_profile(provider, {"context_window_tokens": "invalid"})
            self.assertEqual(profile.context_window_tokens, default_profile_for_provider(provider).context_window_tokens)

    def test_pricing_boundaries_and_introductory_expiration(self):
        from datetime import date
        from decimal import Decimal
        from exegesis_textual.services.model_pricing import PRICES, pricing_caption
        price = PRICES["gpt-6.1-sol"]
        self.assertEqual(price.rates(271_999), (Decimal("2"), Decimal("10")))
        self.assertEqual(price.rates(272_000), price.rates(271_999))
        self.assertEqual(price.rates(272_001), (Decimal("4"), Decimal("15")))
        self.assertNotIn("permits crossing", pricing_caption("gpt-6.1-sol", 270_000))
        self.assertIn("permits crossing", pricing_caption("gpt-6.1-sol", 1_000_000))
        terra = PRICES["gpt-6.1-terra"]
        self.assertEqual(terra.rates(272_000), (Decimal("1"), Decimal("5")))
        self.assertEqual(terra.rates(272_001), (Decimal("2"), Decimal("7.50")))
        for model in ("gemini-4-argon", "gemini-4-carbon"):
            end = date(2026, 11, 30)
            after = date(2026, 12, 1)
            self.assertEqual(PRICES[model].rates(999_999, today=end), (Decimal("2"), Decimal("10")))
            self.assertEqual(PRICES[model].rates(999_999, today=after), (Decimal("4"), Decimal("20")))
            self.assertIn("Introductory rates end", pricing_caption(model, 1_000_000, today=end))
            self.assertNotIn("Introductory rates end", pricing_caption(model, 1_000_000, today=after))
        hydrogen = PRICES["gemini-4-hydrogen"]
        self.assertEqual(hydrogen.rates(999_999), hydrogen.rates(1))
        large = PRICES["mistral-large-4-0"]
        self.assertEqual(large.rates(983_616), (Decimal("0.70"), Decimal("2.10")))
        self.assertEqual(large.rates(983_616), large.rates(1))

    def test_fresh_model_defaults_local_but_existing_settings_are_preserved(self):
        from exegesis_textual.services.model_settings import load_model_settings, save_model_settings, ModelSettings
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")
        }):
            self.assertEqual(load_model_settings().provider, "local_openai")
            self.assertEqual(load_model_settings().model, "")
            save_model_settings(ModelSettings())
            self.assertEqual(load_model_settings().provider, "mistral")

    def test_loopback_rejects_credentials_redirect_parameters_and_invalid_ports(self):
        from exegesis_textual.services.model_settings import is_loopback_endpoint
        for endpoint in ("https://user:secret@localhost:1234", "file://localhost/path", "http://localhost:99999", "http://localhost/?target=remote", "http://0.0.0.0:1234"):
            self.assertFalse(is_loopback_endpoint(endpoint))
        self.assertTrue(is_loopback_endpoint("http://[::1]:1234/v1"))

    def test_none_reasoning_is_explicit_when_the_api_supports_it(self):
        from exegesis_textual.services.model_settings import ModelSettings
        self.assertEqual(ModelSettings(reasoning_effort="none").provider_payload_reasoning_effort(), "none")
        self.assertEqual(ModelSettings(provider="openai", model="gpt-6.1-terra", reasoning_effort="none").provider_payload_reasoning_effort(), "none")
        from exegesis_textual.services.model_settings import MODEL_CATALOG
        self.assertNotIn("mistral-large-latest", MODEL_CATALOG)

    def test_sol_61_migrates_saved_profiles_without_changing_other_choices(self):
        from exegesis_textual.services.model_settings import normalize_model_settings, MODEL_CATALOG
        for schema in (1, 2):
            for effort in ("high", "xhigh", "none"):
                profile = {"model": "gpt-6-sol", "reasoning_effort": effort, "context_window_tokens": 1_000_000}
                raw = {"provider": "openai", **profile} if schema == 1 else {
                    "schema_version": 2, "active_provider": "openai", "profiles": {"openai": profile}}
                migrated = normalize_model_settings(raw)
                self.assertEqual(migrated.model, "gpt-6.1-sol")
                self.assertEqual(migrated.reasoning_effort, "medium" if effort == "none" else effort)
                self.assertEqual(migrated.context_window_tokens, 1_000_000)
        self.assertNotIn("gpt-6-sol", MODEL_CATALOG)
        self.assertNotIn("none", MODEL_CATALOG["gpt-6.1-sol"].reasoning_efforts)
        self.assertEqual(MODEL_CATALOG["gpt-6.1-sol"].label, "GPT-6.1 Sol")

    def test_retired_model_replacements_preserve_valid_saved_choices(self):
        from exegesis_textual.services.model_settings import normalize_model_settings
        for provider, old, new, effort in (
            ("claude", "claude-fable-5-1", "claude-fable-5-2", "xhigh"),
            ("google", "gemini-3.8-flash", "gemini-4-hydrogen", "low"),
            ("openai", "gpt-6-luna", "gpt-6.1-terra", "none"),
        ):
            with self.subTest(model=old):
                settings = normalize_model_settings({"active_provider": "mistral", "schema_version": 2,
                    "profiles": {provider: {"model": old, "reasoning_effort": effort, "context_window_tokens": 1_000_000}}})
                profile = settings.profile_for_provider(provider)
                self.assertEqual((profile.model, profile.reasoning_effort, profile.context_window_tokens),
                                 (new, effort, 1_000_000))

    def test_plaintext_keyring_backend_is_refused(self):
        from exegesis_textual.services.credentials import KeyringCredentialStore, CredentialStoreError
        backend_class = type("PlaintextKeyring", (), {"__module__": "keyrings.alt.file"})
        with patch("keyring.get_keyring", return_value=backend_class()):
            with self.assertRaises(CredentialStoreError):
                KeyringCredentialStore().set_secret("mistral", "synthetic-secret")

    def test_saved_notebook_roundtrip_expires_old_confirmations(self):
        from exegesis_textual.services.notebook_state import encode, decode
        from exegesis_textual.workflow.workflow_pane import HistoryReasoningEntry, HistoryActionRequestEntry, HistoryStatusEntry
        reasoning = HistoryReasoningEntry("synthetic reasoning", revealed=True)
        restored = decode(encode(reasoning))
        self.assertEqual(restored.content, "synthetic reasoning")
        self.assertFalse(restored.revealed)
        pending = HistoryActionRequestEntry("move_document_to_trash", "Trash", "Confirm", {})
        self.assertIsInstance(decode(encode(pending)), HistoryStatusEntry)

    def test_setup_steps_and_sharing_never_authorize_transmission(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")
        }):
            projects.save_textual_settings({"projects_dir": "preserved"})
            self.assertTrue(setup.needs_setup_step("privacy"))
            setup.complete_setup_step("privacy")
            setup.complete_setup_step("search", skipped=True)
            setup.save_sharing_preference(True)
            setup.set_model_download_allowed(False)
            self.assertFalse(setup.needs_setup_step("privacy"))
            self.assertFalse(setup.needs_setup_step("search"))
            self.assertTrue(setup.needs_setup_step("models"))
            state = projects.load_textual_settings()
            self.assertEqual(state["projects_dir"], "preserved")
            self.assertFalse(state["promotion_sharing"]["submission_enabled"])
            self.assertFalse(setup.model_download_allowed())

    def test_failed_atomic_write_keeps_previous_settings(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")
        }):
            projects.save_textual_settings({"a": 1})
            with patch.object(projects.os, "replace", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    projects.save_textual_settings({"a": 2})
            self.assertEqual(projects.load_textual_settings(), {"a": 1})
            self.assertEqual(list(Path(tmp).glob(".settings-*")), [])

    def test_view_sharing_is_versioned_explicit_and_separate_from_research(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")
        }):
            projects.save_textual_settings({"promotion_sharing": {"interested": True}})
            setup.complete_setup_step("sharing")
            self.assertTrue(setup.needs_setup_step("sharing"))
            setup.save_sharing_preference(True)
            self.assertEqual(setup.view_sharing_choice(), "share")
            self.assertFalse(setup.needs_setup_step("sharing"))
            saved = projects.load_textual_settings()
            self.assertTrue(saved["promotion_sharing"]["views_sharing_allowed"])
            self.assertFalse(saved["promotion_sharing"]["submission_enabled"])
            self.assertEqual(saved["design_research_consent"]["status"], "pending")
            self.assertFalse(saved["design_research_consent"]["consented"])
            declined = {"status": "declined", "consented": False, "consent_version": "future-fixture"}
            projects.update_textual_settings({"design_research_consent": declined})
            setup.save_sharing_preference(False)
            self.assertEqual(setup.view_sharing_choice(), "dont_share")
            self.assertFalse(setup.needs_setup_step("sharing"))
            setup.save_sharing_preference(True)
            self.assertEqual(projects.load_textual_settings()["design_research_consent"], declined)

    def test_project_credentials_are_redacted_and_do_not_cache_recovery(self):
        creds = ProjectCredentials(recovery_key="private-recovery", remember=True)
        self.assertNotIn("private-recovery", repr(creds))
        store = ProjectCredentialStore(InMemoryCredentialStore())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".exegesis_trust.envelopes.json").write_text(json.dumps({"project_id": "id"}))
            store.remember_verified(root, creds, None)
            self.assertIsNone(store.remembered(root))

    def test_research_consent_requires_sharing_and_remembers_version_and_withdrawal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")
        }):
            self.assertFalse(setup.needs_research_consent())
            with self.assertRaises(ValueError):
                setup.save_research_consent(True)
            setup.save_sharing_preference(True)
            self.assertTrue(setup.needs_research_consent())
            sharing = projects.load_textual_settings()["promotion_sharing"]
            setup.save_research_consent(False)
            self.assertIs(setup.research_consent_choice(), False)
            self.assertFalse(setup.needs_research_consent())
            setup.save_research_consent(True)
            self.assertIs(setup.research_consent_choice(), True)
            record = projects.load_textual_settings()["design_research_consent"]
            self.assertEqual(record["consent_version"], setup.RESEARCH_CONSENT_VERSION)
            self.assertEqual(record["notice_sha256"], setup.RESEARCH_CONSENT_SHA256)
            self.assertFalse(record["submission_enabled"])
            setup.save_research_consent(False)
            self.assertEqual(projects.load_textual_settings()["design_research_consent"]["status"], "withdrawn")
            self.assertEqual(projects.load_textual_settings()["promotion_sharing"], sharing)
            record["consent_version"] = "outdated"
            projects.update_textual_settings({"design_research_consent": record})
            self.assertTrue(setup.needs_research_consent())
            setup.save_sharing_preference(False)
            self.assertFalse(setup.needs_research_consent())


if __name__ == "__main__":
    unittest.main()
