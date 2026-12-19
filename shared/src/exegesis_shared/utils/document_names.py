"""How a document's name, folder and type follow from its category and title.

The engine and the Textual client both build a document's label from a title a
person typed. Both use these tables and this function, so a category or a
naming rule is written once.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Mapping

# The top-level folder that holds each category's documents.
DOCUMENT_CATEGORY_FOLDERS: Mapping[str, str] = MappingProxyType({
    "Drafts": "drafts",
    "Memos": "memos",
    "Summaries": "summaries",
    "Transcripts": "transcripts",
    "Literature": "literature",
})

# The document type each category creates; also the default stem of a name.
DOCUMENT_CATEGORY_TYPES: Mapping[str, str] = MappingProxyType({
    "Drafts": "draft",
    "Memos": "memo",
    "Summaries": "summary",
    "Transcripts": "transcript",
    "Literature": "literature",
})

# Suffixes that name a document format; any other text after a period in a
# title is part of the title.
DOCUMENT_FORMAT_SUFFIXES: frozenset[str] = frozenset({".md", ".markdown", ".mdown", ".txt", ".rst"})

_UNSAFE_NAME_CHARACTERS = re.compile(r"[^A-Za-z0-9._ -]+")


def document_label_folder(label: str) -> str | None:
    """Return the exact first folder segment of a stored document label."""
    folder, separator, _ = label.partition("/")
    return folder if separator else None


def document_category_for_label(label: str) -> str | None:
    """Resolve a stored label against the known top-level category folders."""
    top_level = document_label_folder(label)
    for category, folder in DOCUMENT_CATEGORY_FOLDERS.items():
        if folder == top_level:
            return category
    return None


def is_transcript_document_path(value: object) -> bool:
    """Identify transcript paths for confidentiality, including nested folders."""
    if not isinstance(value, str):
        return False
    path = value.casefold().strip().replace("\\", "/")
    return DOCUMENT_CATEGORY_FOLDERS["Transcripts"] in path.split("/")


def safe_document_filename(title: str, *, default_stem: str = "document", allow_extensionless: bool = False) -> str:
    """Make a document's file name from a title.

    A period in a title is punctuation unless what follows it names a document
    format, so the whole of such a title is made safe and gets ".md" (or no
    suffix where ``allow_extensionless`` is set).
    """
    raw = PurePosixPath(title.strip()).name
    suffix = PurePosixPath(raw).suffix
    if suffix.lower() in DOCUMENT_FORMAT_SUFFIXES:
        stem = PurePosixPath(raw).stem
    else:
        stem, suffix = raw, ("" if allow_extensionless else ".md")
    safe_stem = _UNSAFE_NAME_CHARACTERS.sub("-", stem).strip(" .-_")
    if not safe_stem:
        safe_stem = default_stem
    return f"{safe_stem}{suffix}"


def document_label(*parts: str) -> str:
    """Join label segments with '/', the only separator the project store takes."""
    return PurePosixPath(*parts).as_posix()
