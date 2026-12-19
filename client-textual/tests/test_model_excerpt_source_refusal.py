"""A model's basket excerpt must quote its source exactly; otherwise it is refused, never attributed to it."""

from __future__ import annotations

import unittest
from pathlib import PurePosixPath
from unittest.mock import patch

from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG
from exegesis_textual.workflow.workflow_pane import WorkflowPane
from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

SLUG = "project-demo-essay"
INVENTED = "The memo concludes that every interview should be repeated in a second language."
QUOTED = "theoretical frameworks"


class ModelExcerptSourceRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def _started(self, pilot, app):
        await pilot.pause()
        content = app.document_registry[SLUG].content
        self.assertNotIn(INVENTED.casefold(), content.casefold())
        self.assertIn(QUOTED, content)
        return content

    def _assert_refused_by_name(self, app, result):
        fixture = app.document_registry[SLUG]
        self.assertEqual(result.status, "refused")
        self.assertIsNone(result.card)
        self.assertIn("does not occur exactly in", result.message)
        self.assertIn(fixture.title, result.message)
        self.assertEqual(result.status_label, "Excerpt not found in source")

    async def test_unverifiable_model_excerpt_is_refused_before_a_card(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            content = await self._started(pilot, app)
            start = content.index(QUOTED)
            requests = (
                ("add_excerpt_to_basket", {"document": SLUG, "excerpt": INVENTED}),
                ("add_document_to_basket", {"document": SLUG, "quote": INVENTED}),
                # Text that only matches the source when case is ignored is not the source's text.
                ("add_excerpt_to_basket", {"document": SLUG, "excerpt": QUOTED.upper()}),
                # A range that does not hold the stated text falls back to the text, which is not there.
                ("add_excerpt_to_basket", {"document": SLUG, "excerpt": INVENTED, "start": start, "end": start + len(QUOTED)}),
            )
            adapter = app._engine_adapter
            with patch.object(adapter, "add_excerpt_to_basket", side_effect=AssertionError("no admission")) as add:
                for action_id, payload in requests:
                    with self.subTest(action=action_id, payload=payload):
                        result = await app.dispatch_app_action(action_id, payload, source="model_tool")
                        self._assert_refused_by_name(app, result)
            add.assert_not_called()
            self.assertFalse(adapter.state.basket.items)

    async def test_exact_model_quote_is_reviewed_and_admitted_with_its_source_range(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            content = await self._started(pilot, app)
            start = content.index(QUOTED)
            pending = await app.dispatch_app_action("add_excerpt_to_basket", {"document": SLUG, "excerpt": QUOTED}, source="model_tool")
            self.assertEqual(pending.status, "pending_confirmation")
            self.assertEqual(pending.card["payload"]["_basket_excerpt"], (QUOTED, start, start + len(QUOTED), "matched_text"))
            entry = WorkflowPane._action_request_entry_from_result(
                pending, fallback_action_id="add_excerpt_to_basket", fallback_label="Add excerpt",
                fallback_payload={"document": SLUG, "excerpt": QUOTED}, conversation_turn_id=None,
            )
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()
            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual((item.payload["selected_text"], item.payload["start"], item.payload["end"]),
                             (QUOTED, start, start + len(QUOTED)))
            self.assertEqual(item.payload["source_match_status"], "matched_text")
            name = PurePosixPath(app._engine_adapter.service.active_document_label(app._document_id_by_slug[SLUG])).name
            self.assertEqual((item.label, item.payload["source_title"]), (f"Excerpt from {name}", name))

    async def test_exact_model_quote_of_unsaved_text_is_saved_before_the_engine_checks_it(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            quote = "Our Educational Leadership EdD"
            editor = app.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}")
            editor.text = "Unsaved lead paragraph.\n\n" + editor.text
            await pilot.pause()
            content = app.document_registry[CURRENT_DRAFT_SLUG].content
            source_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            adapter = app._engine_adapter
            self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
            self.assertTrue(content.startswith("Unsaved lead paragraph."))
            self.assertNotEqual(adapter.read_document(source_id), content)
            start = content.index(quote)
            payload = {"document": CURRENT_DRAFT_SLUG, "excerpt": quote}
            pending = await app.dispatch_app_action("add_excerpt_to_basket", payload, source="model_tool")
            self.assertEqual(pending.card["payload"]["_basket_excerpt"], (quote, start, start + len(quote), "matched_text"))
            entry = WorkflowPane._action_request_entry_from_result(
                pending, fallback_action_id="add_excerpt_to_basket", fallback_label="Add excerpt",
                fallback_payload=payload, conversation_turn_id=None,
            )
            workflow = app.query_one(WorkflowPane)
            # A save that leaves the document unsaved is reported as such; the engine is not asked.
            with patch.object(app, "_save_dirty_documents", return_value=False), \
                    patch.object(adapter, "add_excerpt_to_basket", side_effect=AssertionError("no admission")) as add:
                unsaved = await workflow._dispatch_confirmed_action_request(entry)
            self.assertEqual((unsaved.status, unsaved.message),
                             ("refused", f"Save {app.document_registry[CURRENT_DRAFT_SLUG].title} before adding a Notebook excerpt from it."))
            add.assert_not_called()
            result = await workflow._dispatch_confirmed_action_request(entry)
            await pilot.pause()
            self.assertEqual(result.status, "completed")
            [item] = adapter.state.basket.items
            self.assertEqual((item.payload["selected_text"], item.payload["start"], item.payload["end"]),
                             (quote, start, start + len(quote)))
            self.assertEqual(adapter.read_document(source_id), content)
            self.assertNotIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)

    async def test_confirmed_model_payload_naming_unverifiable_text_is_refused_by_the_handler(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await self._started(pilot, app)
            forged = {
                "document": SLUG, "excerpt": INVENTED,
                "_basket_source": app._document_confirmation_source(SLUG),
                "_basket_excerpt": (INVENTED, 0, 0, "provided"),
            }
            adapter = app._engine_adapter
            with patch.object(adapter, "add_excerpt_to_basket", side_effect=AssertionError("no admission")) as add:
                for payload in (forged, {key: value for key, value in forged.items() if key != "_basket_excerpt"}):
                    with self.subTest(keys=tuple(payload)):
                        result = await app.dispatch_app_action("add_excerpt_to_basket", payload, source="model_tool", confirmed=True)
                        self.assertIn(result.status, {"refused", "failed"})
                        self.assertNotEqual(result.status, "completed")
            add.assert_not_called()
            self.assertFalse(adapter.state.basket.items)

    async def test_engine_refuses_unverifiable_model_excerpt_without_the_client_check(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            content = await self._started(pilot, app)
            adapter = app._engine_adapter
            source_id = app._document_id_by_slug[SLUG]
            start = content.index(QUOTED)
            arguments = {"label": "Excerpt", "source_document_id": source_id, "source_document_type": "essay"}
            with adapter.confirmation_context(True, "model_tool", "user_ui"):
                for text, span in ((INVENTED, (0, 0)), (INVENTED, (start, start + len(QUOTED))), (QUOTED.upper(), (start, start + len(QUOTED)))):
                    with self.subTest(text=text, span=span), self.assertRaises(PermissionError):
                        adapter.add_excerpt_to_basket(item_id=f"excerpt:{source_id}:forged-{span[0]}", selected_text=text,
                                                      start=span[0], end=span[1], **arguments)
                self.assertFalse(adapter.state.basket.items)
                db = adapter.service._project_store.db
                self.assertFalse(db.get_audit_events("basket.item_added"))
                adapter.add_excerpt_to_basket(item_id=f"excerpt:{source_id}:{start}-{start + len(QUOTED)}", selected_text=QUOTED,
                                              start=start, end=start + len(QUOTED), **arguments)
            [item] = adapter.state.basket.items
            self.assertEqual(item.payload["selected_text"], QUOTED)

    async def _confirm_model_document(self, app, slug):
        payload = {"document": slug}
        pending = await app.dispatch_app_action("add_document_to_basket", payload, source="model_tool")
        self.assertEqual(pending.status, "pending_confirmation")
        entry = WorkflowPane._action_request_entry_from_result(
            pending, fallback_action_id="add_document_to_basket", fallback_label="Add document",
            fallback_payload=payload, conversation_turn_id=None,
        )
        return await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)

    async def test_model_whole_document_is_admitted_with_its_saved_text(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            content = await self._started(pilot, app)
            result = await self._confirm_model_document(app, SLUG)
            await pilot.pause()
            self.assertEqual(result.status, "completed", result.message)
            adapter = app._engine_adapter
            [item] = adapter.state.basket.items
            self.assertEqual(item.payload["content"], content)
            # The engine names a model-added source by its stored file name, not the client's display title.
            name = PurePosixPath(adapter.service.active_document_label(app._document_id_by_slug[SLUG])).name
            self.assertEqual((item.label, item.payload["source_title"]), (name, name))

    async def test_model_whole_document_with_unsaved_edits_is_saved_before_the_engine_checks_it(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            editor = app.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}")
            editor.text = "Unsaved lead paragraph.\n\n" + editor.text
            await pilot.pause()
            content = app.document_registry[CURRENT_DRAFT_SLUG].content
            source_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            adapter = app._engine_adapter
            self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
            self.assertNotEqual(adapter.read_document(source_id), content)
            result = await self._confirm_model_document(app, CURRENT_DRAFT_SLUG)
            await pilot.pause()
            self.assertEqual(result.status, "completed", result.message)
            [item] = adapter.state.basket.items
            self.assertEqual(item.payload["content"], content)
            self.assertEqual(adapter.read_document(source_id), content)
            self.assertNotIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)

    async def test_a_persons_own_excerpt_text_still_works_as_before(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await self._started(pilot, app)
            result = await app.dispatch_app_action("add_excerpt_to_basket", {"document": SLUG, "excerpt": INVENTED}, source="button")
            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual((item.payload["selected_text"], item.payload["start"], item.payload["end"],
                              item.payload["source_match_status"]), (INVENTED, 0, 0, "provided"))


if __name__ == "__main__":
    unittest.main()
