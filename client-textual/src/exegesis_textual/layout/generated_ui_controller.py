from __future__ import annotations

import asyncio
import json
import re
from uuid import uuid4

from exegesis_textual.layout.trust_modals import ChoiceModal
from exegesis_textual.services import setup


def _chat_is_busy(pane, chat) -> bool:
    """Whether the chat is mid-patch, generating or awaiting an action request answer."""
    return bool(chat.pending_patch_id or chat.generating or pane._active_action_request_entry(chat) is not None)


def _blueprint_already_offered(pane, blueprint) -> bool:
    """Whether any open chat already shows an offer for the same generic preview."""
    from exegesis_textual.workflow.workflow_pane import HistoryPromotionEntry
    return any(isinstance(item, HistoryPromotionEntry) and item.details == blueprint for slug in pane._open_tabs
               for item in pane.chats[slug].history_entries)


class GeneratedUiPromotionControllerMixin:
    """Generated A2UI render acknowledgment, read-only views and promotion-offer review."""

    def on_workflow_pane_generated_view_ready(self, event) -> None:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane

        event.stop()
        if not self._project_ready or self._locking_project or self.query_one(WorkflowPane).active_chat.slug != event.chat_slug:
            return
        payload = None
        raw = event.response.strip()
        try:
            if len(raw.encode("utf-8")) <= 65536:
                fenced = re.fullmatch(r"```(?:json)?[ \t]*\n(.*)\n```", raw, re.DOTALL)
                payload = json.loads(fenced[1] if fenced else raw)
        except (ValueError, RecursionError):
            pass
        self.display_generated_read_only_view(payload, chat_slug=event.chat_slug)

    async def shell_history_rendered(self, entries) -> None:
        from exegesis_textual.workflow.workflow_pane import HistoryRewriteEntry
        service = self._engine_adapter.service
        for entry in entries:
            if not isinstance(entry, HistoryRewriteEntry) or entry.patch_id in self._rendered_candidates:
                continue
            if not service.has_workflow_card(entry.patch_id):
                continue
            try:
                await self._trust_io(service.acknowledge_generated_a2ui_surface_rendered, entry.patch_id)
                if service is self._engine_adapter.service:
                    self._rendered_candidates.add(entry.patch_id)
                    self._last_candidate_id = entry.patch_id
            except Exception:
                self._set_status("The proposal rendered, but its durable render acknowledgment failed. Retry before applying it.")
                continue

    async def shell_generated_ui_completed(self, candidate_id: str, chat_slug: str, service) -> None:
        if service is not self._engine_adapter.service or not self._project_ready or setup.view_sharing_choice(self._repo_root()) != "share":
            return
        try:
            offer = await self._trust_io(service.get_generated_a2ui_promotion_offer, candidate_id)
            if offer and service is self._engine_adapter.service:
                await self._show_ui_promotion_offer(candidate_id, chat_slug=chat_slug)
        except Exception:
            self._set_status("A view suggestion could not be prepared. The completed operation is unchanged.")

    def display_generated_read_only_view(self, payload, *, chat_slug: str, a2ui_version: int = 1):
        return self.run_worker(self._show_generated_read_only_view(payload, chat_slug=chat_slug, a2ui_version=a2ui_version),
            group="generated-ui", exclusive=True, exit_on_error=False)

    async def _show_generated_read_only_view(self, payload, *, chat_slug: str, a2ui_version: int = 1) -> None:
        from exegesis_engine.api import WorkflowCard
        from exegesis_textual.layout.trust_modals import GeneratedReadOnlyViewModal
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        if not self._project_ready or self._locking_project or chat_slug not in self.query_one(WorkflowPane)._open_tabs:
            raise ValueError("Generated view requires an active project and chat")
        try:
            modal = GeneratedReadOnlyViewModal(payload, a2ui_version=a2ui_version)
        except (TypeError, ValueError):
            failure = ChoiceModal("View Unavailable", "This view uses an unsupported format and cannot be displayed. No action was taken.", (("ok", "OK"),))
            failure.add_class("operation-failed")
            await self.push_screen_wait(failure)
            return
        service = self._engine_adapter.service
        card = WorkflowCard(id=f"generated-view-{uuid4().hex}", card_type="GenericCard", title=modal.payload["title"],
            body="", metadata={"blocks": modal.payload["blocks"]}, actions=[])
        candidate_id = await self._trust_io(service.capture_generated_a2ui_surface, card, review_version=2)
        if (service is not self._engine_adapter.service or not self._project_ready or self._locking_project
                or self.query_one(WorkflowPane).active_chat.slug != chat_slug):
            return
        async def acknowledge():
            await modal.rendered.wait()
            if service is self._engine_adapter.service and self._project_ready and not self._locking_project:
                await self._trust_io(service.acknowledge_generated_a2ui_surface_rendered, candidate_id)
                modal.render_recorded = True
        acknowledgement = asyncio.create_task(acknowledge())
        try:
            choice = await self.push_screen_wait(modal)
            await acknowledgement
            if choice == "close" and modal.render_recorded and service is self._engine_adapter.service and self._project_ready:
                await self._trust_io(service.dismiss_generated_a2ui_surface, candidate_id, source="button")
                await self.shell_generated_ui_completed(candidate_id, chat_slug, service)
        finally:
            acknowledgement.cancel()
            await asyncio.gather(acknowledgement, return_exceptions=True)

    async def _show_ui_promotion_offer(self, candidate_id: str, *, chat_slug: str | None = None) -> bool:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane, HistoryPromotionEntry
        if not self._project_ready or setup.view_sharing_choice(self._repo_root()) != "share":
            return False
        pane = self.query_one(WorkflowPane)
        chat = pane.chats.get(chat_slug) if chat_slug in pane._open_tabs else None
        if chat is None or _chat_is_busy(pane, chat) or any(isinstance(item, HistoryPromotionEntry)
                and item.candidate_id == candidate_id for item in chat.history_entries):
            return False
        service = self._engine_adapter.service
        blueprint = await self._trust_io(service.get_generated_a2ui_promotion_preview, candidate_id)
        if (not blueprint or service is not self._engine_adapter.service or setup.view_sharing_choice(self._repo_root()) != "share"
                or chat.slug not in pane._open_tabs or _chat_is_busy(pane, chat)):
            return False
        if _blueprint_already_offered(pane, blueprint):
            return False
        chat.history_entries.append(HistoryPromotionEntry(candidate_id, blueprint, interaction_completed=True))
        pane._render_chat(chat.slug)
        await self._persist_notebook()
        return True

    async def on_promotion_suggestion_card_decision_requested(self, event) -> None:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        event.stop()
        entry = event.card.source_entry
        pane = self.query_one(WorkflowPane)
        if (not self._project_ready or self._locking_project or not event.card.is_attached or entry.decision != "pending" or entry.interaction_completed is not True
                or not any(entry in pane.chats[slug].history_entries for slug in pane._open_tabs)
                or setup.view_sharing_choice(self._repo_root()) != "share"):
            self.query_one(WorkflowPane)._render_chat(self.query_one(WorkflowPane).active_chat.slug)
            return
        service = self._engine_adapter.service
        result = await self.dispatch_app_action(
            "review_generated_a2ui_promotion",
            {"candidate_id": entry.candidate_id, "decision": event.decision},
            source="button",
            confirmed=True,
        )
        if result.status != "completed":
            self._set_status("The view suggestion could not be saved. Please retry.")
            for button in event.card.query("Button"):
                button.disabled = False
            return
        if service is not self._engine_adapter.service:
            return
        entry.decision = event.decision
        event.card.refresh(recompose=True)
        await self._persist_notebook()
