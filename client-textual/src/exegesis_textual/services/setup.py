"""Versioned, non-secret setup preferences. No research transport lives here."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path

from exegesis_textual.services.projects import _SETTINGS_LOCK, load_textual_settings, update_textual_settings

SETUP_VERSION = 1
NOTICE_VERSION = "developer-data-handling-4"
SHARING_NOTICE_VERSION = "view-sharing-1"
RESEARCH_CONSENT_VERSION = "design-research-1"
RESEARCH_CONSENT_TITLE = "Implied Consent to Participate in Research"
RESEARCH_CONSENT_NOTICE = """By opting in, you agree to allow the software-generated interface proposals produced during your use of Exegesis to be collected for research conducted San Francisco State University on the design of confidential, AI-assisted research tools. You must be 18 years of age or older to participate. Interface proposals are collected anonymously, are not linked to your name or identity, and contain none of your research data. There are no anticipated risks or benefits to you. All data is stored on SFSU Box, which is approved for storage of research data. Participation is voluntary and opt-in; you may choose not to opt in, and you may withdraw at any time by turning this option off, with no penalty to yourself. Your decision will have no influence on your present or future status at San Francisco State University. Opting in indicates your consent to these conditions. Any questions or concerns may be directed to the principal investigator, Dr. Violet Ballard, EdD, at [vballard@sfsu.edu](mailto:vballard@sfsu.edu)."""
RESEARCH_CONSENT_SHA256 = hashlib.sha256((RESEARCH_CONSENT_TITLE + "\n\n" + RESEARCH_CONSENT_NOTICE).encode()).hexdigest()
STEPS = ("privacy", "models", "search", "sharing")

LOCAL_SEARCH_NOTICE = """Download a small model so you can search your project by meaning, not just exact words.

**What it adds**
- Search by meaning: find passages about an idea even when they use different words.
- Combined search: results that match your keywords and your meaning, ranked together.
- Grounded answers: the assistant can find the passages in your sources that bear on your question, so its answers trace back to your material.

**How it works**
- Exegesis downloads the pinned model from models.exegesis.studio and verifies its checksum. The model and indexing run on this computer.
- Indexing runs in the background after the download. You can keep working; large projects take longer the first time.
- The model is pinned to one version and never changes, so your search results stay consistent over time.

**Without it**, local keyword search always works, and the assistant finds passages in your sources by keyword matching instead. You can download the model any time in Settings.

Model: Nomic Embed Text v1.5 (Q8)
"""

DATA_HANDLING_NOTICE = """**How Exegesis handles your data**

Exegesis stores your research on this computer in an encrypted project database.

**Stored locally, encrypted**
- Documents, transcripts, versions, and notebook state live in an encrypted project database. No plaintext copies are kept.
- Project and folder names, and some security metadata, are not encrypted and may be visible to anyone with access to this computer.

**Your password and recovery key**
- They are the only way into an encrypted project. If you lose both, the project cannot be recovered, by you or by us.
- Store your recovery key somewhere safe, outside the project.

**What leaves this computer**
- Local models and search indexing never send research content anywhere.
- If you connect a cloud model with your own API key, Exegesis sends permitted context to that provider. Use a loopback model for confidential work.
- Search by meaning can download a pinned model from models.exegesis.studio after you opt in.

**Deleting and importing**
- Importing copies files in. It does not remove the originals.
- Permanent delete removes an item from use but keeps an encrypted audit record. It is not secure erasure, and it does not remove copies in filesystem snapshots or backups.

© 2026 Exegesis Incorporated. All rights reserved.
"""
SHARING_NOTICE = """**Help shape what Exegesis builds**

As you work, Exegesis can create custom views. Choose whether you would be willing to share view layouts and the actions they connect to. A shareable view describes the arrangement of interface elements without research content or values displayed from your project.

This Developer preview saves your choice on this computer. Candidate views and feedback stay in encrypted local storage. You can change your choice in Settings.

If you choose to share, Exegesis also asks whether you want to take part in design research. That is a separate choice. Any future submission requires a release that supports it and the applicable consent.
"""


def setup_state(repo_root: Path | None = None) -> dict[str, object]:
    raw = load_textual_settings(repo_root).get("setup")
    if not isinstance(raw, dict) or raw.get("version") != SETUP_VERSION:
        return {"version": SETUP_VERSION, "steps": {}}
    return dict(raw)


def manual_unlock_required(repo_root: Path | None = None) -> bool:
    return load_textual_settings(repo_root).get("manual_unlock_required") is True


def manual_unlock_project_id(repo_root: Path | None = None) -> str | None:
    value = load_textual_settings(repo_root).get("manual_unlock_project_id")
    return value if isinstance(value, str) and value else None


def set_manual_unlock_required(required: bool, repo_root: Path | None = None, *, project_id: str | None = None) -> None:
    values: dict[str, object] = {"manual_unlock_required": required}
    if not required or project_id is not None:
        values["manual_unlock_project_id"] = project_id if required else None
    update_textual_settings(values, repo_root)


def needs_setup_step(step: str, repo_root: Path | None = None) -> bool:
    if step not in STEPS:
        raise ValueError("Unknown setup step")
    steps = setup_state(repo_root).get("steps", {})
    if step == "privacy":
        return not isinstance(steps, dict) or steps.get(step) != "completed" or setup_state(repo_root).get("notice_version") != NOTICE_VERSION
    if step == "sharing":
        return not isinstance(steps, dict) or steps.get(step) != "completed" or view_sharing_choice(repo_root) is None
    return not isinstance(steps, dict) or steps.get(step) not in {"completed", "skipped"}


def complete_setup_step(step: str, *, skipped: bool = False, repo_root: Path | None = None) -> None:
    if step not in STEPS:
        raise ValueError("Unknown setup step")
    with _SETTINGS_LOCK:
        state = setup_state(repo_root)
        old = state.get("steps")
        steps = dict(old) if isinstance(old, dict) else {}
        steps[step] = "skipped" if skipped else "completed"
        state.update(steps=steps)
        if step == "privacy" and not skipped:
            state["notice_version"] = NOTICE_VERSION
        update_textual_settings({"setup": state}, repo_root)


def view_sharing_choice(repo_root: Path | None = None) -> str | None:
    value = load_textual_settings(repo_root).get("promotion_sharing")
    if not isinstance(value, dict) or value.get("notice_version") != SHARING_NOTICE_VERSION:
        return None
    choice = value.get("choice")
    return choice if choice in ("share", "dont_share") and value.get("views_sharing_allowed") is (choice == "share") else None


def save_sharing_preference(share_views: bool, repo_root: Path | None = None) -> None:
    with _SETTINGS_LOCK:
        settings = load_textual_settings(repo_root)
        research = settings.get("design_research_consent")
        if not isinstance(research, dict) or research.get("status") in {None, "pending", "not_requested"}:
            research = {"status": "pending" if share_views else "not_requested", "consented": False, "consent_version": None}
        update_textual_settings({"promotion_sharing": {
            "choice": "share" if share_views else "dont_share",
            "views_sharing_allowed": bool(share_views),
            "submission_enabled": False,
            "notice_version": SHARING_NOTICE_VERSION,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, "design_research_consent": research}, repo_root)


def model_download_allowed(repo_root: Path | None = None) -> bool:
    return load_textual_settings(repo_root).get("local_search_download_allowed") is True


def research_consent_choice(repo_root: Path | None = None) -> bool | None:
    record = load_textual_settings(repo_root).get("design_research_consent")
    if not isinstance(record, dict) or record.get("consent_version") != RESEARCH_CONSENT_VERSION or record.get("notice_sha256") != RESEARCH_CONSENT_SHA256:
        return None
    if record.get("status") == "consented" and record.get("consented") is True:
        return True
    if record.get("status") in {"declined", "withdrawn"} and record.get("consented") is False:
        return False
    return None


def needs_research_consent(repo_root: Path | None = None) -> bool:
    return view_sharing_choice(repo_root) == "share" and research_consent_choice(repo_root) is None


def save_research_consent(consented: bool, repo_root: Path | None = None) -> None:
    if not isinstance(consented, bool):
        raise ValueError("Choose whether to consent to research.")
    with _SETTINGS_LOCK:
        if consented and view_sharing_choice(repo_root) != "share":
            raise ValueError("View sharing must be enabled before consenting to this research.")
        previous = load_textual_settings(repo_root).get("design_research_consent", {})
        withdrew = isinstance(previous, dict) and (previous.get("consented") is True or previous.get("status") == "withdrawn")
        update_textual_settings({"design_research_consent": {
            "status": "consented" if consented else "withdrawn" if withdrew else "declined",
            "consented": consented,
            "consent_version": RESEARCH_CONSENT_VERSION,
            "notice_sha256": RESEARCH_CONSENT_SHA256,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "submission_enabled": False,
        }}, repo_root)


def set_model_download_allowed(allowed: bool, repo_root: Path | None = None) -> None:
    update_textual_settings({"local_search_download_allowed": bool(allowed)}, repo_root)
