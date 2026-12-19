"""Report projections shared by database diagnostics and support bundles."""

from __future__ import annotations

from collections.abc import Mapping


def format_database_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"
    elif size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    return f"{size_bytes / 1024:.2f} KB"


def document_status_section(counts: Mapping[str, object]) -> dict[str, object]:
    """Build the ``document_status`` section from a document rollup.

    ``counts`` carries ``document_count``, ``documents_by_deletion_state`` and
    ``document_version_count``, as ``_query_db_diagnostics`` and the
    support-bundle ``database`` section both name them.
    """
    deletion_counts = counts.get("documents_by_deletion_state", {})
    return {
        "total_documents": counts.get("document_count", 0),
        "active_documents": deletion_counts.get("active", 0),
        "documents_by_deletion_state": deletion_counts,
        "total_versions": counts.get("document_version_count", 0),
    }


def database_status_sections(data: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """Build the document, indexing and basket sections from one table rollup.

    ``data`` is what ``_query_db_diagnostics`` returns.  The db diagnostics
    report shows these sections as they are; the support-bundle database
    section flattens them through ``SUPPORT_BUNDLE_DB_ROLLUP_FIELDS``, so both
    count the same tables the same way.
    """
    index_jobs = data["index_jobs"]
    vector_jobs = data["vector_jobs"]
    basket_items = data["basket_items_by_status"]
    return {
        "document_status": document_status_section(data),
        "indexing_status": {
            "jobs_by_status": index_jobs,
            "total_jobs": sum(index_jobs.values()),
            "vectors_by_model": vector_jobs,
            "total_vectors": sum(vector_jobs.values()),
            "total_fts_entries": data["fts_count"],
        },
        "basket_status": {
            "items_by_status": basket_items,
            "total_items": sum(basket_items.values()),
        },
    }


# Support-bundle database field -> (section, key) in database_status_sections.
SUPPORT_BUNDLE_DB_ROLLUP_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("indexing_total_jobs", "indexing_status", "total_jobs"),
    ("indexing_jobs_by_status", "indexing_status", "jobs_by_status"),
    ("indexing_total_vectors", "indexing_status", "total_vectors"),
    ("indexing_vectors_by_model", "indexing_status", "vectors_by_model"),
    ("indexing_total_fts_entries", "indexing_status", "total_fts_entries"),
    ("basket_lifecycle_total_items", "basket_status", "total_items"),
    ("basket_lifecycle_by_status", "basket_status", "items_by_status"),
    ("document_count", "document_status", "total_documents"),
    ("documents_by_deletion_state", "document_status", "documents_by_deletion_state"),
    ("document_version_count", "document_status", "total_versions"),
)
