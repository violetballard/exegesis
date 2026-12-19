from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from textual.app import App
from textual.widgets import Button, Static
from exegesis_engine.services.a2ui_surface_lifecycle import A2UISurfaceLifecycle
from exegesis_shared.models.a2ui_candidate import A2UICandidateRecord, A2UICandidateStore
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.services.notebook_state import encode, decode
from exegesis_textual.workflow.workflow_pane import HistoryPromotionEntry, PromotionSuggestionCard, WorkflowPane


class PromotionLifecycleTests(unittest.TestCase):
    def test_cards_package_exports_its_active_card_types(self):
        from exegesis_textual import cards
        from exegesis_textual.cards import patch_card, promotion_preview

        self.assertEqual(
            sorted(cards.__all__),
            ["PatchReviewCardData", "PrimitiveBlocks", "PromotionPreview", "preview_shape"],
        )
        self.assertIs(cards.PatchReviewCardData, patch_card.PatchReviewCardData)
        self.assertIs(cards.PrimitiveBlocks, promotion_preview.PrimitiveBlocks)
        self.assertIs(cards.PromotionPreview, promotion_preview.PromotionPreview)
        self.assertIs(cards.preview_shape, promotion_preview.preview_shape)

    def test_versioned_review_preserves_ui_semantics_not_research_values(self):
        from copy import deepcopy
        from exegesis_shared.models.a2ui_review_preview import build_review_preview, canonical_review_preview
        from exegesis_engine.api.commands.a2ui_command import _is_review_safe_generic_preview_blueprint, _canonicalize_review_safe_generic_preview_blueprint
        blocks = [{"type": "KeyValueBlock", "items": [{"key": "Word count", "value": "PRIVATE_COUNT"}]},
                  {"type": "TableBlock", "columns": ["Source", "Included"], "rows": [["PRIVATE_NAME", "PRIVATE_VALUE"]]}]
        preview = build_review_preview("Context Overview", blocks, [{"id": "gather_context", "label": "PRIVATE_LABEL", "payload": {"text": "PRIVATE_PAYLOAD"}}])
        self.assertNotIn("PRIVATE", str(preview))
        self.assertEqual(preview["cards"][0]["title"], "Context Overview")
        self.assertEqual(preview["cards"][0]["actions"], [{"id": "gather_context", "label": "Gather Context"}])
        self.assertEqual(preview["cards"][0]["blocks"][0]["items"][0]["key"], "Word count")
        self.assertEqual(canonical_review_preview(preview), preview)
        self.assertTrue(_is_review_safe_generic_preview_blueprint(preview))
        self.assertEqual(_canonicalize_review_safe_generic_preview_blueprint(preview), preview)
        for field in ("title", "blocks", "actions", "extra"):
            bad = deepcopy(preview)
            bad["cards"][0][field] = {"title": "PRIVATE_TITLE", "blocks": [{"type": "Html", "html": "PRIVATE_HTML"}],
                "actions": [{"id": "execute_shell", "label": "Run"}], "extra": "PRIVATE_METADATA"}[field]
            self.assertIsNone(canonical_review_preview(bad))
            self.assertFalse(_is_review_safe_generic_preview_blueprint(bad))
        with self.assertRaises(ValueError):
            build_review_preview("Context", [{"type": "Html"}], [])

    def test_real_v2_capture_exports_identically_and_keeps_v1_records_unchanged(self):
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_engine.state.models import WorkflowCard
        from exegesis_engine.api.commands.a2ui_command import redact_a2ui_candidate
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            try:
                adapter.open_project(Path(tmp), password="synthetic-test-password")
                service = adapter.service
                base = WorkflowCard(id="legacy", card_type="GenericCard", title="Context Overview", body="PRIVATE_TEXT",
                    metadata={"blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_TEXT"}]}, actions=[])
                service.capture_generated_a2ui_surface(base)
                read = lambda candidate_id: service._with_a2ui_surface_lifecycle(lambda lifecycle: lifecycle._require_candidate(candidate_id))
                legacy = read("legacy")
                service.capture_generated_a2ui_surface(replace(base, id="modern"), review_version=2)
                preview = service.get_generated_a2ui_generic_preview("modern")
                self.assertEqual(preview["preview_version"], 2)
                self.assertEqual(redact_a2ui_candidate(read("modern"))["generic_preview"], preview)
                self.assertEqual(read("legacy"), legacy)
                service.close()
                adapter.open_project(Path(tmp), password="synthetic-test-password")
                service = adapter.service
                self.assertEqual(service.get_generated_a2ui_generic_preview("modern"), preview)
                self.assertEqual(read("legacy"), legacy)
            finally:
                adapter.service.close()

    def test_origin_is_trusted_signed_and_builtin_or_legacy_records_never_count(self):
        from exegesis_shared.contracts.cards import MINIMUM_V1_CAPABILITIES
        base = A2UICandidateRecord(candidate_id="base", a2ui_version=1, app_version="test",
            capability_set=MINIMUM_V1_CAPABILITIES, card_schema_ids=["GenericCard"], action_refs=[], validation_status="valid",
            provenance={"surface_origin": "generated"})
        with tempfile.TemporaryDirectory() as tmp, A2UICandidateStore(Path(tmp) / "origin.sqlite") as store:
            lifecycle = A2UISurfaceLifecycle(candidate_store=store, lifecycle_hmac_key=b"k" * 32, audit_sink=lambda *args: None)
            for index, origin in enumerate(("builtin", "generated", "builtin", "generated", "generated")):
                candidate_id = f"view-{index}"
                captured = lifecycle.capture(replace(base, candidate_id=candidate_id), surface_origin=origin)
                self.assertEqual(captured.provenance["surface_origin"], origin)
                lifecycle.record_rendered(candidate_id)
                lifecycle.record_dismissed(candidate_id)
                self.assertEqual(lifecycle.promotion_preview(candidate_id) is not None, origin == "generated")
                self.assertEqual(lifecycle.promotion_offer(candidate_id) is not None, index == 4)
            original = store.get_candidate("view-0")
            for provenance in ({**original.provenance, "surface_origin": "generated"},
                               {key: value for key, value in original.provenance.items() if key != "surface_origin"}):
                forged = replace(original, provenance=provenance)
                store.save_candidate(forged)
                self.assertIsNone(lifecycle.promotion_preview("view-0"))
                with self.assertRaises(ValueError):
                    lifecycle.review_promotion("view-0", decision="save")
                self.assertEqual(store.get_candidate("view-0"), forged)
            with self.assertRaises(ValueError):
                lifecycle.capture(replace(base, candidate_id="invalid-origin"), surface_origin="provider supplied")
            self.assertIsNone(store.get_candidate("invalid-origin"))

    def test_real_generated_read_only_composition_can_be_reviewed_after_dismissal(self):
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_engine.state.models import WorkflowCard
        for decision in ("save", "reject"):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as tmp:
                adapter = ShellEngineAdapter(trusted_ui_boundary=True)
                try:
                    adapter.open_project(Path(tmp), password="synthetic-test-password")
                    service = adapter.service
                    card = WorkflowCard(id="custom-view", card_type="GenericCard", title="PRIVATE_TITLE", body="PRIVATE_TEXT",
                        metadata={"blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_TEXT"},
                                             {"type": "TableBlock", "columns": ["PRIVATE_COLUMN"], "rows": [["PRIVATE_VALUE"]]}]}, actions=[])
                    candidate = service.capture_generated_a2ui_surface(card)
                    service.acknowledge_generated_a2ui_surface_rendered(candidate)
                    self.assertIsNone(service.get_generated_a2ui_promotion_preview(candidate))
                    service.dismiss_generated_a2ui_surface(candidate)
                    preview = service.get_generated_a2ui_promotion_preview(candidate)
                    self.assertTrue(preview)
                    self.assertNotIn("PRIVATE", str(preview))
                    reviewed = service.review_generated_a2ui_promotion(candidate, decision=decision, source="button", confirmed=True)
                    self.assertEqual(reviewed.promotion_status, "under_review" if decision == "save" else "rejected")
                    event = "a2ui_promotion_saved" if decision == "save" else "a2ui_promotion_rejected"
                    self.assertEqual(len(service._project_store.db.get_audit_events(event)), 1)
                finally:
                    adapter.service.close()

    def test_promotion_audit_names_are_canonical_without_allowing_lookalikes(self):
        from exegesis_engine.audit.redaction import sanitize_audit_event_name
        for name in ("a2ui_promotion_saved", "a2ui_promotion_rejected"):
            self.assertEqual(sanitize_audit_event_name(name), name)
            self.assertTrue(sanitize_audit_event_name(name + "_private_source_text").startswith("event_fp_"))

    def test_non_draft_generated_view_is_eligible_after_dismissal_not_rendering(self):
        with tempfile.TemporaryDirectory() as tmp, A2UICandidateStore(Path(tmp) / "views.sqlite") as store:
            lifecycle = A2UISurfaceLifecycle(candidate_store=store, lifecycle_hmac_key=b"k" * 32, audit_sink=lambda *args: None)
            record = A2UICandidateRecord(candidate_id="view", a2ui_version=1, app_version="test",
                capability_set={"a2ui_version": 1, "client_name": "test", "cards_supported": ["GenericCard"],
                    "primitive_blocks_supported": ["MarkdownBlock", "KeyValueBlock", "ListBlock", "TableBlock", "AlertBlock", "ProgressBlock", "CodeBlock"],
                    "actions_supported": [], "max_payload_bytes": 65536, "supports_streaming": False},
                card_schema_ids=["GenericCard"], action_refs=[], validation_status="valid")
            for i in range(3):
                candidate_id = f"generic-view-{i}"
                lifecycle.capture(replace(record, candidate_id=candidate_id))
                lifecycle.record_rendered(candidate_id)
                self.assertIsNone(lifecycle.promotion_preview(candidate_id))
                lifecycle.record_dismissed(candidate_id)
                self.assertTrue(lifecycle.promotion_preview(candidate_id))
                self.assertEqual(lifecycle.promotion_offer(candidate_id) is not None, i == 2)
            self.assertEqual(lifecycle.review_promotion(candidate_id, decision="save").usage_outcome, "dismissed")

    def test_save_reject_are_local_idempotent_and_preserve_operation_and_details(self):
        with tempfile.TemporaryDirectory() as tmp, A2UICandidateStore(Path(tmp) / "candidate.sqlite") as store:
            events = []
            lifecycle = A2UISurfaceLifecycle(
                candidate_store=store, lifecycle_hmac_key=b"k" * 32, audit_sink=lambda name, payload: events.append(name)
            )
            record = A2UICandidateRecord(candidate_id="view-1", a2ui_version=1, app_version="test",
                capability_set={"a2ui_version": 1, "client_name": "test", "cards_supported": ["GenericCard"],
                    "primitive_blocks_supported": ["MarkdownBlock", "KeyValueBlock", "ListBlock", "TableBlock", "AlertBlock", "ProgressBlock", "CodeBlock"],
                    "actions_supported": ["copy_to_clipboard"],
                    "max_payload_bytes": 65536, "supports_streaming": False}, card_schema_ids=["GenericCard"],
                action_refs=[{"id": "copy_to_clipboard", "label": "Copy", "payload": {"text": "private"}}], validation_status="valid")
            for i in range(2):
                other = replace(record, candidate_id=f"other-view-{i}",
                    capability_set={**record.capability_set, "actions_supported": ["open_section"]},
                    action_refs=[{"id": "open_section", "label": "Open", "payload": {"section_id": "synthetic-section"}}])
                lifecycle.capture(other)
                lifecycle.record_rendered(other.candidate_id)
                lifecycle.record_action(other.candidate_id, action_id="open_section")
            for i in range(3):
                candidate = replace(record, candidate_id=f"view-{i}")
                lifecycle.capture(candidate)
                lifecycle.record_rendered(candidate.candidate_id)
                self.assertIsNone(lifecycle.promotion_preview(candidate.candidate_id))
                self.assertIsNone(lifecycle.promotion_offer(candidate.candidate_id))
                with self.assertRaises(ValueError):
                    lifecycle.review_promotion(candidate.candidate_id, decision="save")
                lifecycle.record_action(candidate.candidate_id, action_id="copy_to_clipboard")
                self.assertEqual(lifecycle.promotion_offer(candidate.candidate_id) is not None, i == 2)
            original = store.get_candidate("view-2")
            saved = lifecycle.review_promotion("view-2", decision="save")
            self.assertEqual((saved.promotion_status, saved.usage_outcome), ("under_review", "acted_on:copy_to_clipboard"))
            self.assertEqual((saved.provenance, saved.action_refs, saved.feedback), (original.provenance, original.action_refs, original.feedback))
            self.assertEqual(lifecycle.review_promotion("view-2", decision="save"), saved)
            self.assertEqual(events.count("a2ui_promotion_saved"), 1)
            self.assertIsNone(lifecycle.promotion_offer("view-1"))
            rejected = lifecycle.review_promotion("view-1", decision="reject")
            self.assertEqual((rejected.promotion_status, rejected.usage_outcome), ("rejected", "acted_on:copy_to_clipboard"))
            with self.assertRaises(ValueError):
                lifecycle.review_promotion("view-1", decision="save")
            with self.assertRaises(ValueError):
                lifecycle.review_promotion("view-0", decision="promoted")

    def test_codec_retains_saved_details_without_revealing_the_block(self):
        entry = HistoryPromotionEntry("view-1", {"actions": ["internal detail"]}, decision="save", revealed=True, interaction_completed=True)
        restored = decode(encode(entry))
        self.assertEqual((restored.candidate_id, restored.details, restored.decision), (entry.candidate_id, entry.details, "save"))
        self.assertFalse(restored.revealed)
        self.assertTrue(restored.interaction_completed)

    def test_real_builtin_apply_reject_never_become_promotion_candidates(self):
        from exegesis_textual.engine_adapter import ShellEngineAdapter, ShellEngineRewriteAdapter
        for decision, promotion in (("apply", "reject"), ("reject", "save")):
            with self.subTest(operation=decision), tempfile.TemporaryDirectory() as tmp:
                adapter = ShellEngineAdapter(trusted_ui_boundary=True)
                try:
                    adapter.open_project(Path(tmp), password="synthetic-test-password")
                    item = adapter.create_document(category="Drafts", title="Working", content="Original text", document_type="draft")
                    rewrite = ShellEngineRewriteAdapter(adapter)
                    rewrite.set_selection(document_id=item.id, start=0, end=8, selected_text="Original")
                    proposal = rewrite.revise_selection(document_id=item.id, instruction_text="Revise", source_chat_slug="chat-main", proposed_text="Improved")
                    service = adapter.service
                    service.acknowledge_generated_a2ui_surface_rendered(proposal.patch_id)
                    self.assertIsNone(service.get_generated_a2ui_promotion_preview(proposal.patch_id))
                    getattr(rewrite, decision + "_patch")(proposal.patch_id)
                    self.assertIsNone(service.get_generated_a2ui_promotion_preview(proposal.patch_id))
                    expected = "Improved text" if decision == "apply" else "Original text"
                    self.assertEqual(adapter.read_document(item.id), expected)
                    with self.assertRaises(ValueError):
                        service.review_generated_a2ui_promotion(proposal.patch_id, decision=promotion, source="button", confirmed=True)
                    self.assertEqual(adapter.read_document(item.id), expected)
                    event_name = "a2ui_promotion_saved" if promotion == "save" else "a2ui_promotion_rejected"
                    events = service._project_store.db.get_audit_events(event_name)
                    self.assertEqual(events, [])
                finally:
                    adapter.service.close()


class PromotionCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_generated_view_close_button_records_its_appaction_source(self):
        from exegesis_textual.layout.generated_ui_controller import GeneratedUiPromotionControllerMixin
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        from exegesis_textual.workflow.mistral_chat import ChatEvent
        from test_terminal_mistral_chat import FakeBackend

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(root, password="synthetic-test-password")
            self.addCleanup(lambda: adapter.service.close())

            payload = {"type": "GenericCard", "title": "Context Overview", "actions": [],
                       "blocks": [{"type": "MarkdownBlock", "markdown": "Private synthetic view text"}]}

            class ViewBackend(FakeBackend):
                async def stream_reply(self, chat_slug, messages, shell_context, request_mode="chat", tools=None):
                    if request_mode != "view" or tools is not None or messages[-2].content != "Make a context overview":
                        raise AssertionError("View requests use the Notebook instruction without provider tools")
                    yield ChatEvent(kind="assistant_delta", text=json.dumps(payload))
                    yield ChatEvent(kind="assistant_done")

            class Panel(GeneratedUiPromotionControllerMixin, App):
                CSS = SHELL_CSS
                _project_ready = True
                _locking_project = False
                _engine_adapter = adapter
                _trust_io = staticmethod(asyncio.to_thread)

                def _repo_root(self):
                    return root

                def compose(self):
                    yield WorkflowPane(ViewBackend())

            app = Panel()
            action = "dismiss_generated_a2ui_surface"
            request_name = f"action.request.{action}"
            response_name = f"action.response.{action}"
            with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="dont_share"):
                async with app.run_test(size=(100, 35)) as pilot:
                    pane = app.query_one(WorkflowPane)
                    for close in (False, True):
                        composer = pane.query_one("#workflow-composer-input")
                        composer.value = "/view Make a context overview"
                        composer.focus()
                        await pilot.press("enter")
                        async with asyncio.timeout(5):
                            while not isinstance(app.screen, GeneratedReadOnlyViewModal) or not app.screen.render_recorded:
                                await pilot.pause(0.05)
                        self.assertEqual(adapter.project_database.get_audit_events(request_name), [])
                        if close:
                            self.assertTrue(await pilot.click("#trust-close"))
                        else:
                            await pilot.press("escape")
                        await app.workers.wait_for_complete()

            adapter.service.close()
            adapter.open_project(root, password="synthetic-test-password")
            try:
                db = adapter.project_database
                [request] = db.get_audit_events(request_name)
                [response] = db.get_audit_events(response_name)
                [dismissal] = db.get_audit_events("a2ui_surface_dismissed")
                self.assertEqual(request["payload"]["source"], "button")
                self.assertEqual(response["payload"]["status"], "completed")
                self.assertEqual(dismissal["payload"]["usage_outcome"], "dismissed")
                self.assertNotIn("Private synthetic view text", str((request, response, dismissal)))
            finally:
                adapter.service.close()

    async def test_generated_security_action_is_manual_only_and_refused_before_capture(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_shared.contracts.cards import validate_generic_card
        from exegesis_textual.actions.registry import get_app_action_spec, tool_action_specs
        from exegesis_textual.layout.shell import QualShellApp
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [],
                 "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_SECURITY_CANARY"}]}
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        for action_id in ("project_security", "lock_project", "model_settings", "privacy_settings"):
            with self.subTest(action_id=action_id):
                spec = get_app_action_spec(action_id)
                self.assertEqual(spec.safety, "system_only")
                self.assertFalse(spec.tool_visible)
                self.assertNotIn(action_id, {item.id for item in tool_action_specs()})
                invalid = deepcopy(valid)
                invalid["actions"] = [{"id": action_id, "label": "PRIVATE_SECURITY_LABEL", "payload": {}}]
                with self.assertRaisesRegex(ValueError, "Unsupported action id: " + action_id):
                    validate_generic_card(invalid, strict_actions=True)
                app = Mock(_project_ready=True, _locking_project=False, _data_handling_acknowledged=True, _sharing_choice_recorded=True)
                app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
                app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
                result = await QualShellApp.dispatch_app_action(app, action_id, source="model_tool", confirmed=True)
                self.assertEqual(result.status, "refused")
                getattr(app, "action_" + action_id).assert_not_called()
                app.push_screen_wait.assert_not_awaited()
                await TrustControllerMixin._show_generated_read_only_view(app, invalid, chat_slug="chat-main")
                app.push_screen_wait.assert_awaited_once()
                refusal = app.push_screen_wait.call_args.args[0]
                self.assertTrue(refusal.has_class("operation-failed"))
                self.assertEqual(refusal.title_text, "View Unavailable")
                self.assertNotIn("PRIVATE", refusal.message_text)
                app._trust_io.assert_not_awaited()
                app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()
                app.dispatch_app_action.assert_not_called()

    async def test_generated_view_rejects_unsupported_protocol_before_capture(self):
        from types import SimpleNamespace
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [],
                 "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_VERSION_CANARY"}]}
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        for version in (2, 0, -1, True, "1", None):
            with self.subTest(version=version):
                with self.assertRaisesRegex(ValueError, "Unsupported A2UI version"):
                    GeneratedReadOnlyViewModal(valid, a2ui_version=version)
                app = Mock(_project_ready=True, _locking_project=False)
                app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
                app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
                await TrustControllerMixin._show_generated_read_only_view(app, valid, chat_slug="chat-main", a2ui_version=version)
                app.push_screen_wait.assert_awaited_once()
                refusal = app.push_screen_wait.call_args.args[0]
                self.assertTrue(refusal.has_class("operation-failed"))
                self.assertEqual(refusal.title_text, "View Unavailable")
                self.assertNotIn("PRIVATE", refusal.message_text)
                app._trust_io.assert_not_awaited()
                app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()
                app.dispatch_app_action.assert_not_called()
        self.assertEqual(GeneratedReadOnlyViewModal(valid, a2ui_version=1).payload, valid)

    async def test_generated_view_byte_boundary_refuses_oversized_card_before_capture(self):
        import json
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_shared.contracts.cards import validate_generic_card
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [],
                 "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_SIZE_CANARY"}]}
        valid["blocks"][0]["markdown"] += "x" * (65536 - len(json.dumps(valid, allow_nan=False).encode("utf-8")))
        self.assertEqual(len(json.dumps(valid, allow_nan=False).encode("utf-8")), 65536)
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        oversized = deepcopy(valid)
        oversized["blocks"][0]["markdown"] += "x"
        self.assertEqual(len(json.dumps(oversized, allow_nan=False).encode("utf-8")), 65537)
        validate_generic_card(oversized, strict_actions=True)
        with self.assertRaisesRegex(ValueError, "Generated view exceeds display capability"):
            GeneratedReadOnlyViewModal(oversized)
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
        app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
        await TrustControllerMixin._show_generated_read_only_view(app, oversized, chat_slug="chat-main")
        app.push_screen_wait.assert_awaited_once()
        refusal = app.push_screen_wait.call_args.args[0]
        self.assertTrue(refusal.has_class("operation-failed"))
        self.assertEqual(refusal.title_text, "View Unavailable")
        self.assertNotIn("PRIVATE", refusal.message_text)
        app._trust_io.assert_not_awaited()
        app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()
        app.dispatch_app_action.assert_not_called()

    async def test_generated_view_refuses_oversized_collections_before_capture(self):
        from types import SimpleNamespace
        from exegesis_shared.contracts.cards import validate_generic_card
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        markdown = {"type": "MarkdownBlock", "markdown": "PRIVATE_BOUND_CANARY"}
        oversized = {
            "blocks": [dict(markdown) for _ in range(101)],
            "key_values": [{"type": "KeyValueBlock", "items": [{"key": f"Field {index}", "value": "PRIVATE"} for index in range(101)]}],
            "list_items": [{"type": "ListBlock", "items": ["PRIVATE"] * 101}],
            "columns": [{"type": "TableBlock", "columns": ["Source"] * 101, "rows": []}],
            "rows": [{"type": "TableBlock", "columns": ["Source"], "rows": [["PRIVATE"]] * 101}],
        }
        at_bound = {"type": "GenericCard", "title": "Context Overview", "actions": [],
                    "blocks": [dict(markdown) for _ in range(100)]}
        self.assertEqual(GeneratedReadOnlyViewModal(at_bound).payload, at_bound)
        for location, blocks in oversized.items():
            with self.subTest(location=location):
                payload = {"type": "GenericCard", "title": "Context Overview", "actions": [], "blocks": blocks}
                validate_generic_card(payload, strict_actions=True)
                with self.assertRaises(ValueError):
                    GeneratedReadOnlyViewModal(payload)
                app = Mock(_project_ready=True, _locking_project=False)
                app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
                app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
                await TrustControllerMixin._show_generated_read_only_view(app, payload, chat_slug="chat-main")
                app.push_screen_wait.assert_awaited_once()
                refusal = app.push_screen_wait.call_args.args[0]
                self.assertTrue(refusal.has_class("operation-failed"))
                self.assertEqual(refusal.title_text, "View Unavailable")
                self.assertNotIn("PRIVATE", refusal.message_text)
                app._trust_io.assert_not_awaited()
                app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()

    async def test_malformed_known_component_refuses_whole_card_before_capture(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_shared.contracts.cards import validate_generic_card
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [], "blocks": [
            {"type": "MarkdownBlock", "markdown": "PRIVATE_VALID_BEFORE"},
            {"type": "MarkdownBlock", "markdown": "PRIVATE_VALID_TEXT"},
            {"type": "KeyValueBlock", "items": [{"key": "Sources", "value": "PRIVATE_VALID_AFTER"}]}]}
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        invalid = deepcopy(valid)
        invalid["blocks"][1]["markdown"] = {"text": "PRIVATE_MALFORMED_BLOCK"}
        with self.assertRaisesRegex(ValueError, "MarkdownBlock field 'markdown' must be str"):
            validate_generic_card(invalid, strict_actions=True)
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
        app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
        await TrustControllerMixin._show_generated_read_only_view(app, invalid, chat_slug="chat-main")
        app.push_screen_wait.assert_awaited_once()
        refusal = app.push_screen_wait.call_args.args[0]
        self.assertTrue(refusal.has_class("operation-failed"))
        self.assertEqual(refusal.title_text, "View Unavailable")
        self.assertNotIn("PRIVATE", refusal.message_text)
        self.assertNotIn("markdown", refusal.message_text)
        app._trust_io.assert_not_awaited()
        app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()
        app.dispatch_app_action.assert_not_called()

    async def test_unknown_action_ref_is_rejected_before_presenter_capture_or_dispatch(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_shared.contracts.actions import ALLOWED_ACTION_IDS
        from exegesis_shared.contracts.cards import validate_generic_card
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [],
            "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_ACTION_BODY"}]}
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        invalid = deepcopy(valid)
        action_id = "unsupported_generated_action"
        self.assertNotIn(action_id, ALLOWED_ACTION_IDS)
        invalid["actions"] = [{"id": action_id, "label": "PRIVATE_UNKNOWN_ACTION_LABEL", "payload": {"text": "PRIVATE_UNKNOWN_ACTION_VALUE"}}]
        with self.assertRaisesRegex(ValueError, "Unsupported action id"):
            validate_generic_card(invalid, strict_actions=True)
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
        app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
        await TrustControllerMixin._show_generated_read_only_view(app, invalid, chat_slug="chat-main")
        app.push_screen_wait.assert_awaited_once()
        refusal = app.push_screen_wait.call_args.args[0]
        self.assertTrue(refusal.has_class("operation-failed"))
        self.assertEqual(refusal.title_text, "View Unavailable")
        self.assertNotIn("PRIVATE", refusal.message_text)
        self.assertNotIn(action_id, refusal.message_text)
        app._trust_io.assert_not_awaited()
        app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()
        app.dispatch_app_action.assert_not_called()

    async def test_unknown_component_refuses_the_entire_known_card_before_capture(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        valid = {"type": "GenericCard", "title": "Context Overview", "actions": [], "blocks": [
            {"type": "MarkdownBlock", "markdown": "PRIVATE_BEFORE_UNKNOWN"},
            {"type": "KeyValueBlock", "items": [{"key": "Sources", "value": "PRIVATE_AFTER_UNKNOWN"}]}]}
        self.assertEqual(GeneratedReadOnlyViewModal(valid).payload, valid)
        invalid = deepcopy(valid)
        invalid["blocks"].insert(1, {"type": "UnsupportedPrivateBlock", "text": "PRIVATE_UNKNOWN_BLOCK"})
        with self.assertRaisesRegex(ValueError, "Unsupported primitive block"):
            GeneratedReadOnlyViewModal(invalid)
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
        app._trust_io, app.push_screen_wait = AsyncMock(), AsyncMock(return_value="ok")
        await TrustControllerMixin._show_generated_read_only_view(app, invalid, chat_slug="chat-main")
        app.push_screen_wait.assert_awaited_once()
        refusal = app.push_screen_wait.call_args.args[0]
        self.assertTrue(refusal.has_class("operation-failed"))
        self.assertEqual(refusal.title_text, "View Unavailable")
        self.assertNotIn("PRIVATE", refusal.message_text)
        self.assertNotIn("UnsupportedPrivateBlock", refusal.message_text)
        app._trust_io.assert_not_awaited()
        app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()

    async def test_unknown_generated_card_refusal_is_safe_and_visible(self):
        from types import SimpleNamespace
        from exegesis_textual.layout.trust_modals import ChoiceModal
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = SimpleNamespace(_open_tabs=["chat-main"])
        app._trust_io = AsyncMock()
        app.push_screen_wait = AsyncMock(return_value="ok")
        payload = {"type": "UnsupportedPrivateCard", "title": "PRIVATE_UNKNOWN_TITLE", "actions": [],
            "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_UNKNOWN_PAYLOAD"}]}
        await TrustControllerMixin._show_generated_read_only_view(app, payload, chat_slug="chat-main")
        app.push_screen_wait.assert_awaited_once()
        dialog = app.push_screen_wait.call_args.args[0]
        self.assertIs(type(dialog), ChoiceModal)
        self.assertEqual((dialog.title_text, dialog.message_text, dialog.choices),
            ("View Unavailable", "This view uses an unsupported format and cannot be displayed. No action was taken.", (("ok", "OK"),)))
        self.assertTrue(dialog.has_class("operation-failed"))
        self.assertNotIn("PRIVATE", dialog.title_text + dialog.message_text)
        app._trust_io.assert_not_awaited()
        app._engine_adapter.service.capture_generated_a2ui_surface.assert_not_called()

    async def test_notebook_autosave_ignores_transient_promotion_expansion_but_saves_decisions(self):
        import hashlib
        import json
        from copy import deepcopy
        from types import SimpleNamespace
        from exegesis_textual.services.notebook_state import storage_snapshot
        snapshot = {"version": 1, "active_slug": "chat-main", "chats": [{"slug": "chat-main", "title": "Main Chat",
            "messages": [], "command_history": ["Hello"], "history": [encode(HistoryPromotionEntry(
                "candidate-1", {"safe": "review"}, revealed=True, interaction_completed=True))]}]}
        original = deepcopy(snapshot)
        stored = storage_snapshot(snapshot)
        expected = deepcopy(snapshot)
        expected["chats"][0]["history"][0]["fields"]["revealed"] = False
        self.assertEqual(stored, expected)
        self.assertEqual(snapshot, original)
        project_snapshot = Mock(return_value=snapshot)
        host = SimpleNamespace(_engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True, save_project_notebook=Mock())),
            _project_ready=True, is_mounted=True, query=lambda _: [SimpleNamespace(project_snapshot=project_snapshot, chats={})],
            _trust_io=AsyncMock(),
            _notebook_digest=hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest())
        await TrustControllerMixin._persist_notebook(host)
        project_snapshot.assert_called_once_with(for_storage=True)
        host._trust_io.assert_not_awaited()
        snapshot["chats"][0]["history"][0]["fields"]["decision"] = "save"
        expected["chats"][0]["history"][0]["fields"]["decision"] = "save"
        await TrustControllerMixin._persist_notebook(host)
        host._trust_io.assert_awaited_once_with(host._engine_adapter.service.save_project_notebook, expected)
        self.assertTrue(snapshot["chats"][0]["history"][0]["fields"]["revealed"])

    async def test_generated_read_only_view_and_review_use_the_same_primitive_renderer(self):
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        from exegesis_textual.cards.promotion_preview import PrimitiveBlocks, PromotionPreview
        from exegesis_shared.models.a2ui_review_preview import build_review_preview
        blocks = [{"type": "KeyValueBlock", "items": [{"key": "Word count", "value": "PRIVATE_COUNT"}]},
                  {"type": "TableBlock", "columns": ["Source", "Included"], "rows": [["PRIVATE_SOURCE", "PRIVATE_VALUE"]]},
                  {"type": "MarkdownBlock", "markdown": "PRIVATE_TEXT"}]
        payload = {"type": "GenericCard", "title": "Context Overview", "blocks": blocks, "actions": []}
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield PromotionPreview(build_review_preview(payload["title"], blocks, []))
        app = Panel()
        async with app.run_test() as pilot:
            preview = app.query_one(PromotionPreview)
            self.assertEqual(preview.query_one(PrimitiveBlocks).blocks[0]["items"][0]["key"], "Word count")
            self.assertNotIn("PRIVATE", str(preview.review))
            modal = GeneratedReadOnlyViewModal(payload)
            await app.push_screen(modal)
            await pilot.pause()
            self.assertEqual(modal.query_one(PrimitiveBlocks).blocks, blocks)
            self.assertEqual([b.label.plain for b in modal.query(Button)], ["Close"])
            await pilot.click("#trust-close")
            self.assertEqual(len(app.screen_stack), 1)
        for bad in ({**payload, "type": "Html"}, {**payload, "subtitle": "PRIVATE_SUBTITLE"},
                    {**payload, "actions": [{"id": "copy_to_clipboard", "label": "Copy", "payload": {"text": "PRIVATE_TEXT"}}]}):
            with self.assertRaises(ValueError):
                GeneratedReadOnlyViewModal(bad)

    async def test_review_preview_is_canonicalized_once_at_construction_and_once_at_compose(self):
        from exegesis_shared.models import a2ui_review_preview
        from exegesis_shared.models.a2ui_review_preview import build_review_preview
        from exegesis_textual.cards import promotion_preview
        from exegesis_textual.cards.promotion_preview import PrimitiveBlocks, PromotionPreview
        blocks = [{"type": "KeyValueBlock", "items": [{"key": "Word count", "value": "PRIVATE_COUNT"}]}]
        blueprint = build_review_preview("Context Overview", blocks, [{"id": "gather_context", "label": "PRIVATE"}])
        counter = Mock(wraps=a2ui_review_preview.canonical_review_preview)
        with patch.object(a2ui_review_preview, "canonical_review_preview", counter):
            # Also patch the widget module in case it binds the function directly.
            with patch.object(promotion_preview, "canonical_review_preview", counter, create=True):
                preview = PromotionPreview(blueprint)
                self.assertEqual(counter.call_count, 1)
                self.assertEqual(preview.shape, ((("KeyValueBlock",), 1),))
                class Panel(App):
                    CSS = SHELL_CSS
                    def compose(self):
                        yield preview
                async with Panel().run_test() as pilot:
                    await pilot.pause()
                    self.assertEqual(preview.query_one(PrimitiveBlocks).blocks[0]["items"][0]["key"], "Word count")
                    self.assertEqual([b.label.plain for b in preview.query(Button)], ["Gather Context"])
                self.assertEqual(counter.call_count, 2)

    async def test_primitive_blocks_render_every_block_type_in_order(self):
        from textual.widgets import ProgressBar
        from exegesis_textual.cards.promotion_preview import Markdown as PreviewMarkdown, PrimitiveBlocks
        blocks = [
            {"type": "MarkdownBlock", "markdown": "Intro [link](https://example.invalid)"},
            {"type": "KeyValueBlock", "items": [{"key": "Status", "value": 3}, {"key": "Length"}]},
            {"type": "TableBlock", "columns": ["Source", "Included"], "rows": [["A", None]]},
            {"type": "ProgressBlock", "title": "Indexing", "status_text": "half", "percentage": 50.0},
            {"type": "ProgressBlock", "title": "Waiting", "status_text": "queued"},
            {"type": "ListBlock", "items": ["one", {"label": "two"}]},
            {"type": "AlertBlock", "severity": "info", "message": "[bold]Notice[/bold]"},
            {"type": "CodeBlock", "language": "text", "code": "print(1)"},
        ]
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield PrimitiveBlocks(blocks)
        app = Panel()
        async with app.run_test(size=(120, 60)) as pilot:
            await pilot.pause()
            container = app.query_one(PrimitiveBlocks)
            kinds = [type(child).__name__ for child in container.children]
            self.assertEqual(kinds, [PreviewMarkdown.__name__, "ViewStatic", "ViewStatic", "ViewStatic", "ProgressBar",
                                     "ViewStatic", "ProgressBar", "ViewStatic", "ViewStatic", "ViewStatic"])
            statics = [child for child in container.children if type(child).__name__ == "ViewStatic"]
            key_values, table = statics[0].content, statics[1].content
            self.assertEqual([[str(cell) for cell in column._cells] for column in key_values.columns], [["Status", "Length"], ["3", ""]])
            self.assertEqual([column.header.plain for column in table.columns], ["Source", "Included"])
            self.assertEqual([[str(cell) for cell in column._cells] for column in table.columns], [["A"], [""]])
            self.assertEqual([widget.visual.plain for widget in statics[2:]],
                             ["Indexing: half", "Waiting: queued", "one\ntwo", "[bold]Notice[/bold]", "print(1)"])
            bars = list(container.query(ProgressBar))
            self.assertEqual([(bar.progress, bar.show_percentage) for bar in bars], [(50.0, True), (0, False)])

    async def test_expanded_preview_renders_all_placeholder_blocks_and_inert_actions(self):
        from copy import deepcopy
        from textual.widgets import ProgressBar
        from exegesis_textual.cards.promotion_preview import BLOCKS, PromotionPreview
        blueprint = {"a2ui_version": 1, "cards": [{"type": "GenericCard", "title": "[PLACEHOLDER_TITLE]",
            "subtitle": "[PLACEHOLDER_SUBTITLE]", "blocks": list(deepcopy(BLOCKS).values()),
            "actions": [{"id": f"placeholder_action_{i}", "label": "[PLACEHOLDER_ACTION]"} for i in range(2)]}]}
        original = deepcopy(blueprint)
        entry = HistoryPromotionEntry("view-1", blueprint, interaction_completed=True)
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield PromotionSuggestionCard(entry)
            def on_promotion_suggestion_card_decision_requested(self, event):
                self.decision = event.decision
        app = Panel()
        async with app.run_test(size=(100, 45)) as pilot:
            card = app.query_one(PromotionSuggestionCard)
            self.assertFalse(list(card.query(PromotionPreview)))
            await pilot.click(card.query_one(".workflow-history-label", Static))
            preview = card.query_one(PromotionPreview)
            self.assertEqual(preview.shape, ((tuple(BLOCKS), 2),))
            self.assertEqual(len(list(preview.query(ProgressBar))), 1)
            self.assertEqual([(b.label.plain, b.disabled, b.id) for b in preview.query(Button)], [("Action 1", True, None), ("Action 2", True, None)])
            preview.scroll_end(animate=False)
            await pilot.pause()
            await pilot.click(preview.query(Button).first())
            self.assertFalse(hasattr(app, "decision"))
            self.assertEqual((entry.decision, entry.revealed, entry.details), ("pending", True, original))
            self.assertTrue(all(not button.disabled for button in card.query("#promotion-save, #promotion-reject")))
            self.assertNotIn("PLACEHOLDER_", " ".join(str(w.render()) for w in preview.query(Static)))

    def test_preview_rejects_content_bearing_or_malformed_blueprints(self):
        from copy import deepcopy
        from exegesis_textual.cards.promotion_preview import BLOCKS, preview_shape
        valid = {"a2ui_version": 1, "cards": [{"type": "GenericCard", "title": "[PLACEHOLDER_TITLE]",
            "subtitle": "[PLACEHOLDER_SUBTITLE]", "blocks": [deepcopy(BLOCKS["MarkdownBlock"])],
            "actions": [{"id": "placeholder_action_0", "label": "[PLACEHOLDER_ACTION]"}]}]}
        self.assertEqual(preview_shape(valid), ((("MarkdownBlock",), 1),))
        for location in ("title", "subtitle", "blocks", "actions", "extra", "version", "card_count", "block_count"):
            bad = deepcopy(valid)
            if location == "version":
                bad["a2ui_version"] = True
            elif location == "card_count":
                bad["cards"] *= 101
            elif location == "block_count":
                bad["cards"][0]["blocks"] *= 101
            else:
                bad["cards"][0][location] = {"title": "PRIVATE_TITLE", "subtitle": "PRIVATE_DESCRIPTION",
                    "blocks": [{"type": "MarkdownBlock", "markdown": "PRIVATE_RESEARCH"}],
                    "actions": [{"id": "delete_forever", "label": "PRIVATE_ACTION"}], "extra": "PRIVATE_METADATA"}[location]
            with self.subTest(location=location):
                self.assertEqual(preview_shape(bad), ())

    async def test_malformed_preview_falls_back_without_rendering_private_values(self):
        from exegesis_textual.cards.promotion_preview import PromotionPreview
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield PromotionPreview({"cards": [{"title": "PRIVATE_TITLE", "actions": [{"id": "delete_forever"}]}]})
        app = Panel()
        async with app.run_test() as pilot:
            preview = app.query_one(PromotionPreview)
            self.assertEqual(str(preview.query_one(Static).render()), "Preview unavailable. No project content is displayed.")
            self.assertFalse(list(preview.query(Button)))

    async def test_resolved_promotion_uses_the_same_status_chrome_as_draft_outcomes(self):
        from exegesis_textual.workflow.workflow_pane import HistoryMarkdownEntry, HistoryStatusEntry
        for decision, message in (("save", "Saved view suggestion locally. Nothing was uploaded."),
                                  ("reject", "Rejected view suggestion.")):
            with self.subTest(decision=decision):
                entry = HistoryPromotionEntry("view-1", {"details": ["HIDDEN_DETAIL"]}, decision=decision, interaction_completed=True)
                class Panel(App):
                    CSS = SHELL_CSS
                    def compose(self):
                        yield HistoryMarkdownEntry(HistoryStatusEntry("Rejected draft for current_draft.md."))
                        yield PromotionSuggestionCard(entry)
                app = Panel()
                async with app.run_test(size=(100, 30)) as pilot:
                    card = app.query_one(PromotionSuggestionCard)
                    outcome = card.query_one(HistoryMarkdownEntry)
                    status = outcome.query_one(".workflow-history-status-content", Static)
                    draft = app.query_one(HistoryMarkdownEntry).query_one(".workflow-history-status-content", Static)
                    self.assertEqual(str(status.render()), message)
                    self.assertTrue(outcome.has_class("workflow-history-status"))
                    self.assertEqual(status.styles.border_left, draft.styles.border_left)
                    self.assertEqual(status.styles.background, draft.styles.background)
                    self.assertEqual(status.styles.color, draft.styles.color)
                    self.assertEqual((status.region.x, status.region.width), (draft.region.x, draft.region.width))
                    self.assertFalse(entry.revealed)
                    self.assertFalse(list(card.query(Button)))
                    self.assertNotIn("HIDDEN_DETAIL", " ".join(str(w.render()) for w in card.query(Static)))
                    self.assertEqual(entry.details, {"details": ["HIDDEN_DETAIL"]})

    async def test_generic_completion_hook_does_not_require_a_draft_card(self):
        service = Mock()
        app = Mock(_project_ready=True)
        app._engine_adapter.service = service
        app._trust_io = AsyncMock(return_value={"cards": [{"type": "GenericCard"}]})
        app._show_ui_promotion_offer = AsyncMock()
        with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="share"):
            await TrustControllerMixin.shell_generated_ui_completed(app, "generic-view", "chat-data", service)
        app._show_ui_promotion_offer.assert_awaited_once_with("generic-view", chat_slug="chat-data")

    async def test_draft_review_contains_only_proposed_text_and_decision_buttons(self):
        from exegesis_textual.workflow.workflow_pane import HistoryRewriteEntry, RewriteReviewHistoryCard
        entry = HistoryRewriteEntry("draft-ui-test", "Internal title", "Internal instruction", "chat-main", "Original", "Actual proposal text")
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield RewriteReviewHistoryCard(entry)
        app = Panel()
        async with app.run_test() as pilot:
            card = app.query_one(RewriteReviewHistoryCard)
            self.assertEqual(card.border_title, "Draft Review")
            self.assertFalse(list(card.query(".workflow-card-title, .workflow-card-meta")))
            self.assertEqual(str(card.query_one(".workflow-card-body", Static).render()), entry.proposed_text)
            self.assertEqual([button.label.plain for button in card.query(Button)], ["Apply", "Reject"])
            self.assertEqual(entry.instruction_text, "Internal instruction")
    async def test_block_collapses_details_and_buttons_are_separate_decisions(self):
        entry = HistoryPromotionEntry("view-1", {"private_details": ["HIDDEN_DETAIL"]})
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield Static("Normal operation remains above", id="operation")
                yield PromotionSuggestionCard(entry)
            def on_promotion_suggestion_card_decision_requested(self, event):
                self.decision = event.decision
        app = Panel()
        async with app.run_test(size=(100, 30)) as pilot:
            card = app.query_one(PromotionSuggestionCard)
            self.assertFalse(entry.revealed)
            self.assertEqual([b.label.plain for b in card.query(Button)], ["Save", "Reject"])
            self.assertTrue(card.query_one(".workflow-reasoning-card").styles.height.is_auto)
            self.assertNotIn("HIDDEN_DETAIL", " ".join(str(w.render()) for w in card.query(Static)))
            self.assertGreater(card.query_one("#promotion-save").region.y, card.query_one(".workflow-reasoning-card").region.bottom - 1)
            await pilot.click("#promotion-save")
            self.assertEqual(app.decision, "save")
            self.assertFalse(entry.revealed)
            self.assertTrue(all(b.disabled for b in card.query(Button)))
            self.assertEqual(str(app.query_one("#operation").render()), "Normal operation remains above")

    async def test_opt_out_blocks_offer_before_loading_candidate(self):
        app = Mock(_project_ready=True)
        app._repo_root.return_value = Path("/private/synthetic")
        app._trust_io = AsyncMock()
        with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="dont_share"):
            self.assertFalse(await TrustControllerMixin._show_ui_promotion_offer(app, "view-1"))
        app._trust_io.assert_not_awaited()

    async def test_displayed_promotion_decision_dispatches_the_confirmed_button_action(self):
        from types import MethodType, SimpleNamespace
        from exegesis_textual.layout.shell import QualShellApp
        entry = HistoryPromotionEntry("view-1", {}, interaction_completed=True)
        chat = SimpleNamespace(history_entries=[entry])
        pane = SimpleNamespace(_open_tabs=["chat-main"], chats={"chat-main": chat})
        service = SimpleNamespace(review_generated_a2ui_promotion=Mock())
        app = SimpleNamespace(
            _project_ready=True, _locking_project=False, _data_handling_acknowledged=True, _sharing_choice_recorded=True,
            _project_root=Path("/private/synthetic"), _repo_root=lambda: Path("/private/synthetic"),
            query_one=Mock(return_value=pane), _trust_io=AsyncMock(), _persist_notebook=AsyncMock(),
            _engine_adapter=SimpleNamespace(service=service),
        )
        app.dispatch_app_action = MethodType(QualShellApp.dispatch_app_action, app)
        app._execute_app_action = MethodType(QualShellApp._execute_app_action, app)
        event = Mock(card=Mock(source_entry=entry, is_attached=True), decision="reject")
        action_id = "review_generated_a2ui_promotion"
        payload = {"candidate_id": entry.candidate_id, "decision": "reject"}
        with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="share"):
            refused = await app.dispatch_app_action(action_id, payload, source="model_tool", confirmed=True)
            self.assertEqual(refused.status, "refused")
            unconfirmed = await app.dispatch_app_action(action_id, payload, source="button")
            self.assertEqual(unconfirmed.status, "refused")
            app._trust_io.assert_not_awaited()
            await TrustControllerMixin.on_promotion_suggestion_card_decision_requested(app, event)
        app._trust_io.assert_awaited_once_with(
            service.review_generated_a2ui_promotion, "view-1", decision="reject", source="button", confirmed=True
        )
        event.stop.assert_called_once()
        self.assertEqual(entry.decision, "reject")
        app._persist_notebook.assert_awaited_once()

    async def test_resolved_attached_card_cannot_review_a_delayed_decision(self):
        from types import SimpleNamespace
        for decision, delayed in (("save", "save"), ("reject", "reject"), ("reject", "save"), ("save", "reject")):
            with self.subTest(decision=decision, delayed=delayed):
                entry = HistoryPromotionEntry("view-1", {}, interaction_completed=True, decision=decision)
                pane = SimpleNamespace(_open_tabs=["chat-main"], active_chat=SimpleNamespace(slug="chat-main"), _render_chat=Mock(),
                                       chats={"chat-main": SimpleNamespace(history_entries=[entry])})
                app = Mock(_project_ready=True, _locking_project=False)
                app.query_one.return_value = pane
                app._trust_io = AsyncMock()
                event = Mock(card=Mock(source_entry=entry, is_attached=True), decision=delayed)
                with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="share"):
                    await TrustControllerMixin.on_promotion_suggestion_card_decision_requested(app, event)
                app._trust_io.assert_not_awaited()
                event.stop.assert_called_once()
                pane._render_chat.assert_called_once_with("chat-main")
                self.assertEqual(entry.decision, decision)

    async def test_revoked_permission_blocks_save_even_for_an_existing_card(self):
        from types import SimpleNamespace
        entry = HistoryPromotionEntry("view-1", {}, interaction_completed=True)
        pane = SimpleNamespace(_open_tabs=["chat-main"], active_chat=SimpleNamespace(slug="chat-main"), _render_chat=Mock(),
                                       chats={"chat-main": SimpleNamespace(history_entries=[entry])})
        app = Mock(_project_ready=True, _locking_project=False)
        app.query_one.return_value = pane
        app._trust_io = AsyncMock()
        event = Mock(card=Mock(source_entry=entry, is_attached=True), decision="save")
        with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="dont_share"):
            await TrustControllerMixin.on_promotion_suggestion_card_decision_requested(app, event)
        app._trust_io.assert_not_awaited()
        self.assertEqual(entry.decision, "pending")
        pane._render_chat.assert_called_once_with("chat-main")

    async def test_opt_out_hides_promotion_but_not_the_operation(self):
        from test_terminal_mistral_chat import WorkflowTestApp, FakeBackend
        from exegesis_textual.workflow.workflow_pane import HistoryStatusEntry
        app = WorkflowTestApp(FakeBackend())
        app._repo_root = lambda: Path("/private/synthetic")
        async with app.run_test(size=(100, 40)) as pilot:
            pane = app.query_one(WorkflowPane)
            pane.active_chat.history_entries = [HistoryStatusEntry("Operation unchanged"), HistoryPromotionEntry("view-1", {}, interaction_completed=True)]
            with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="dont_share"):
                pane._render_chat(pane.active_chat.slug)
                await pilot.pause()
                self.assertFalse(list(pane.query(PromotionSuggestionCard)))
                self.assertIn("Operation unchanged", str(pane.active_chat.history_entries[0].content))
            with patch("exegesis_textual.services.setup.view_sharing_choice", return_value="share"):
                pane._render_chat(pane.active_chat.slug)
                await pilot.pause()
                self.assertEqual(len(list(pane.query(PromotionSuggestionCard))), 1)
                pane.active_chat.history_entries[-1].interaction_completed = False
                pane._render_chat(pane.active_chat.slug)
                await pilot.pause()
                self.assertFalse(list(pane.query(PromotionSuggestionCard)))
