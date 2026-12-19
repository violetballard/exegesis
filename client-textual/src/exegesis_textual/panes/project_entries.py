"""Project entry records and the built-in demo project shown in the project browser."""

from __future__ import annotations

from dataclasses import dataclass

from exegesis_shared.utils.document_names import DOCUMENT_CATEGORY_FOLDERS


@dataclass(frozen=True)
class ProjectEntry:
    slug: str
    category: str
    title: str
    location: str
    summary: str
    bullets: tuple[str, ...]


@dataclass(frozen=True)
class ProjectNodeInfo:
    kind: str
    title: str
    summary: str
    bullets: tuple[str, ...]
    note: str | None = None
    slug: str | None = None


PROJECT_NAME = "Demo Project"
CURRENT_DRAFT_NAME = "current_draft.md"
CURRENT_DRAFT_LOCATION = "current_draft.md"
CURRENT_DRAFT_SUMMARY = (
    "The one primary manuscript for this project. Other materials support it, but this file stays"
    " at the top as the center of gravity."
)
CURRENT_DRAFT_BULLETS = (
    "This is the main draft the shell should privilege.",
    "The document pane should feel anchored to this file first.",
    "Everything else in the project rail supports this draft, not the other way around.",
)


PROJECT_SECTION_INFO = {
    "Drafts": ProjectNodeInfo(
        "section",
        "Drafts",
        "Drafts and other writing in this project.",
        (),
        "Project browser section",
    ),
    "Memos": ProjectNodeInfo(
        "section",
        "Memos",
        "Notes and reflections for this project.",
        (),
        "Project browser section",
    ),
    "Summaries": ProjectNodeInfo(
        "section",
        "Summaries",
        "Summaries of documents and selected excerpts.",
        (),
        "Project browser section",
    ),
    "Transcripts": ProjectNodeInfo(
        "section",
        "Transcripts",
        "Interview transcripts and saved chats.",
        (),
        "Project browser section",
    ),
    "Literature": ProjectNodeInfo(
        "section",
        "Literature",
        "Articles and other reference material.",
        (),
        "Project browser section",
    ),
    "Trash": ProjectNodeInfo(
        "section",
        "Trash",
        "Restore items from trash or delete them permanently.",
        (),
        "Project browser section",
    ),
}


PROJECT_ENTRIES = (
    ProjectEntry(
        "current-draft",
        "Drafts",
        "current_draft.md",
        "current_draft.md",
        "The primary manuscript for the project and the default writing tab.",
        (
            "This is the anchored main draft for the shell.",
            "It should remain easy to find and impossible to mistake for support material.",
            "The document pane should feel centered around this file first.",
        ),
    ),
    ProjectEntry(
        "project-demo-essay",
        "Memos",
        "Data Memo 1",
        "fieldwork/round_1/data_memo_1.md",
        "The draft we will use for the canonical retrieve -> basket -> revise loop.",
        (
            "Primary playground for tomorrow's shell iteration.",
            "Represents the browser-first demo path we care about most.",
            "Keeps the shell focused on one believable writing flow.",
        ),
    ),
    ProjectEntry(
        "project-root-memo",
        "Memos",
        "Root Memo Example",
        "root_memo_example.md",
        "A root-level memo that keeps the demo category from looking folder-only.",
        (
            "Useful for testing root-level organization beside nested folders.",
            "Shows that folders are optional within each document category.",
            "Gives import and move flows an easy visible root target.",
        ),
    ),
    ProjectEntry(
        "project-compaction-filler-1",
        "Memos",
        "Compaction Filler 1",
        "compaction_test_files/compaction_filler_1.md",
        "Large non-confidential memo for pushing the notebook context meter toward compaction prompts.",
        (
            "Add this to the basket when testing notebook compaction thresholds.",
            "The content is generated locally so the repo does not store giant fixture blobs.",
            "Use with the other compaction filler memos to trigger 75% and 90% warning cards.",
        ),
    ),
    ProjectEntry(
        "project-compaction-filler-2",
        "Memos",
        "Compaction Filler 2",
        "compaction_test_files/compaction_filler_2.md",
        "Large non-confidential memo for pushing the notebook context meter toward compaction prompts.",
        (
            "Add this to the basket when testing notebook compaction thresholds.",
            "The content is generated locally so the repo does not store giant fixture blobs.",
            "Use with the other compaction filler memos to trigger 75% and 90% warning cards.",
        ),
    ),
    ProjectEntry(
        "project-compaction-filler-3",
        "Memos",
        "Compaction Filler 3",
        "compaction_test_files/compaction_filler_3.md",
        "Large non-confidential memo for pushing the notebook context meter toward compaction prompts.",
        (
            "Add this to the basket when testing notebook compaction thresholds.",
            "The content is generated locally so the repo does not store giant fixture blobs.",
            "Use with the other compaction filler memos to trigger 75% and 90% warning cards.",
        ),
    ),
    ProjectEntry(
        "project-compaction-filler-4",
        "Memos",
        "Compaction Filler 4",
        "compaction_test_files/compaction_filler_4.md",
        "Large non-confidential memo for pushing the notebook context meter toward compaction prompts.",
        (
            "Add this to the basket when testing notebook compaction thresholds.",
            "The content is generated locally so the repo does not store giant fixture blobs.",
            "Use with the other compaction filler memos to trigger 75% and 90% warning cards.",
        ),
    ),
    ProjectEntry(
        "project-longform-essay",
        "Summaries",
        "Summary 1",
        "summary_1.md",
        "A slower editorial surface with a heavier document and context basket.",
        (
            "Useful for testing longer text in the writing pane.",
            "Lets us see whether the shell still reads as a writing environment.",
            "Good fallback once the demo manuscript path feels stable.",
        ),
    ),
    ProjectEntry(
        "project-notebook",
        "Transcripts",
        "Transcript 1 - Participant 1 - 5.1.26",
        "interviews/2026/participant_1/transcript_1_participant_1_5_1_26.md",
        "A notebook-shaped input for retrieval and source promotion experiments.",
        (
            "Makes the left rail feel like a real project selector.",
            "Provides a second document archetype without extra plumbing.",
            "Helps us test navigation labels before engine integration lands.",
        ),
    ),
    ProjectEntry(
        "project-root-transcript",
        "Transcripts",
        "Transcript Root Example",
        "transcript_root_example.md",
        "A root-level transcript placeholder beside the nested interview archive.",
        (
            "Shows that transcripts can live directly inside Transcripts.",
            "Keeps the nested interview example from being the only transcript shape.",
            "Useful for testing transcript restrictions without folder navigation.",
        ),
    ),
    ProjectEntry(
        "project-lit-review",
        "Literature",
        "Article 1 - Last, First - Title",
        "literature_reviews/leadership/article_1_last_first_title.md",
        "A source-heavy document for literature tracking, notes, and evidence selection.",
        (
            "Makes the literature section immediately visible in the browser.",
            "Gives tomorrow's browser iteration a stronger research-oriented shape.",
            "Useful once retrieval results start mapping to source documents.",
        ),
    ),
    ProjectEntry(
        "project-root-literature",
        "Literature",
        "Article Root Example",
        "article_root_example.md",
        "A root-level literature item beside the nested literature review folder.",
        (
            "Shows that literature files can live outside folders.",
            "Makes duplicate and move testing easier directly inside Literature.",
            "Keeps the demo browser from looking artificially folder-only.",
        ),
    ),
)

PROJECT_ENTRY_MAP = {entry.slug: entry for entry in PROJECT_ENTRIES}
PROJECT_CATEGORY_FOLDERS = dict(DOCUMENT_CATEGORY_FOLDERS)


__all__ = [
    "CURRENT_DRAFT_BULLETS",
    "CURRENT_DRAFT_LOCATION",
    "CURRENT_DRAFT_NAME",
    "CURRENT_DRAFT_SUMMARY",
    "PROJECT_CATEGORY_FOLDERS",
    "PROJECT_ENTRIES",
    "PROJECT_ENTRY_MAP",
    "PROJECT_NAME",
    "PROJECT_SECTION_INFO",
    "ProjectEntry",
    "ProjectNodeInfo",
]
