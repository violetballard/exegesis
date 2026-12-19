#!/usr/bin/env python3
"""Python steps of scripts/build_sqlite_lembed_metal.sh.

The shell script owns checkout, cmake and linkage checks; this helper owns the
source overlay, header generation and the load/smoke proofs so they can be
linted and tested as ordinary Python. Each step is one subcommand.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

OVERLAY_MARKER = "Exegesis overlay: reject inputs"
BATCH_MARKER = "  struct llama_batch batch = llama_batch_init(n_batch, 0, 1);"
DIMENSIONS_MARKER = "  int dimensions = llama_n_embd(model);"
FINISH_MARKER = "  char *result = sqlite3_str_finish(s);"
BATCH_GUARD = f"""  // {OVERLAY_MARKER} beyond the allocated native batch.
  if (token_count > n_batch || token_count > n_ctx) {{
    sqlite3_free(tokens);
    return SQLITE_TOOBIG;
  }}

"""

SMOKE_MODEL_NAME = "nomic-q8"
SMOKE_DIMENSIONS = 768
REGISTER_SMOKE_MODEL_SQL = f"""
    INSERT INTO temp.lembed_models(name, model, model_options, context_options)
    VALUES (
      '{SMOKE_MODEL_NAME}',
      lembed_model_from_file(?),
      lembed_model_options('n_gpu_layers', 99),
      lembed_context_options('n_ctx', 8192, 'rope_scaling_type', 'yarn', 'rope_freq_scale', 0.75)
    )
    """


def apply_overlay(source: Path) -> None:
    """Enable embedded Metal and bound native batches; safe to run repeatedly."""
    cmake = source / "CMakeLists.txt"
    text = cmake.read_text()
    if "set(LLAMA_METAL OFF)" in text:
        text = text.replace("set(LLAMA_METAL OFF)", "set(LLAMA_METAL ON)", 1)
    elif "set(LLAMA_METAL ON)" not in text:
        raise SystemExit("CMakeLists.txt does not contain LLAMA_METAL toggle")
    if "set(LLAMA_METAL_EMBED_LIBRARY ON)" not in text:
        marker = "set(LLAMA_OPENMP OFF)\n"
        if marker not in text:
            raise SystemExit("CMakeLists.txt does not contain expected LLAMA_OPENMP line")
        text = text.replace(marker, marker + "set(LLAMA_METAL_EMBED_LIBRARY ON)\n", 1)
    cmake.write_text(text)

    native = source / "sqlite-lembed.c"
    text = native.read_text()
    if OVERLAY_MARKER not in text:
        if BATCH_MARKER not in text or DIMENSIONS_MARKER not in text or FINISH_MARKER not in text:
            raise SystemExit("sqlite-lembed native batch boundary changed")
        text = text.replace(BATCH_MARKER, BATCH_GUARD + BATCH_MARKER, 1)
        text = text.replace(DIMENSIONS_MARKER, "  sqlite3_free(tokens);\n\n" + DIMENSIONS_MARKER, 1)
        text = text.replace(FINISH_MARKER, "  sqlite3_free(tokens);\n" + FINISH_MARKER, 1)
    native.write_text(text)


def generate_header(source: Path, ref: str) -> None:
    """Render sqlite-lembed.h from its template, reproducibly when SOURCE_DATE_EPOCH is set."""
    version = (source / "VERSION").read_text().strip()
    version = version[1:] if version.startswith("v") else version
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "--short=12", "HEAD"],
            text=True,
        ).strip()
    except Exception:
        commit = ref[:12]
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch:
        build_date = datetime.fromtimestamp(int(epoch), tz=timezone.utc).date().isoformat()
    else:
        try:
            build_date = subprocess.check_output(
                ["git", "-C", str(source), "show", "-s", "--format=%cs", "HEAD"],
                text=True,
            ).strip()
        except Exception:
            build_date = "1970-01-01"
    replacements = {
        "VERSION": version,
        "DATE": build_date,
        "SOURCE": commit,
    }
    text = (source / "sqlite-lembed.h.tmpl").read_text()
    for key, value in replacements.items():
        text = text.replace("${" + key + "}", value).replace("$" + key, value)
    (source / "sqlite-lembed.h").write_text(text)


def _connect(extension: Path, *, with_sqlite_vec: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.enable_load_extension(True)
    if with_sqlite_vec:
        import sqlite_vec  # injected by `uv run --with sqlite-vec` for this step only

        sqlite_vec.load(conn)
    conn.load_extension(str(extension))
    return conn


def _register_smoke_model(conn: sqlite3.Connection, model: Path) -> None:
    conn.execute(REGISTER_SMOKE_MODEL_SQL, [str(model)])


def load_proof(extension: Path) -> None:
    conn = _connect(extension)
    version = conn.execute("select lembed_version()").fetchone()[0]
    print(f"sqlite-lembed load proof: {version}")


def embedding_smoke(extension: Path, model: Path) -> None:
    conn = _connect(extension)
    started = time.time()
    _register_smoke_model(conn, model)
    blob = conn.execute(
        f"select lembed('{SMOKE_MODEL_NAME}', ?)",
        ["search_document: Exegesis tests local confidential retrieval and durable provenance."],
    ).fetchone()[0]
    print(f"{SMOKE_MODEL_NAME} smoke: dims={len(blob) // 4} bytes={len(blob)} seconds={time.time() - started:.3f}")
    if len(blob) // 4 != SMOKE_DIMENSIONS:
        raise SystemExit("expected 768-dimensional Nomic embedding")


def sqlite_vec_smoke(extension: Path, model: Path) -> None:
    conn = _connect(extension, with_sqlite_vec=True)
    conn.execute(f"create virtual table vec_documents using vec0(embedding float[{SMOKE_DIMENSIONS}])")
    _register_smoke_model(conn, model)
    texts = [
        "search_document: Exegesis stores qualitative research provenance durably.",
        "search_document: Bowling shoes and pizza are not about retrieval indexes.",
        "search_document: Confidential transcripts require local-only embeddings.",
    ]
    for rowid, text in enumerate(texts, 1):
        conn.execute(
            "insert into vec_documents(rowid, embedding) values (?, lembed(?, ?))",
            [rowid, SMOKE_MODEL_NAME, text],
        )
    rows = conn.execute(
        f"""
        select rowid, distance
        from vec_documents
        where embedding match lembed('{SMOKE_MODEL_NAME}', ?)
        order by distance
        limit 3
        """,
        ["search_query: confidential local transcript retrieval"],
    ).fetchall()
    print(f"sqlite-vec interop smoke: {rows}")
    if not rows or rows[0][0] != 3:
        raise SystemExit("expected confidential transcript row to rank first")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    steps = parser.add_subparsers(dest="step", required=True)
    overlay = steps.add_parser("overlay", help="patch the ignored sqlite-lembed checkout in place")
    overlay.add_argument("source", type=Path)
    header = steps.add_parser("header", help="generate sqlite-lembed.h")
    header.add_argument("source", type=Path)
    header.add_argument("ref")
    load = steps.add_parser("load-proof", help="load the built extension and print its version")
    load.add_argument("extension", type=Path)
    for name, help_text in (
        ("smoke", "embed one text with the registered Nomic Q8 model"),
        ("vec-smoke", "rank sqlite-vec rows by Nomic Q8 embeddings"),
    ):
        smoke = steps.add_parser(name, help=help_text)
        smoke.add_argument("extension", type=Path)
        smoke.add_argument("model", type=Path)
    args = parser.parse_args(argv)

    if args.step == "overlay":
        apply_overlay(args.source)
    elif args.step == "header":
        generate_header(args.source, args.ref)
    elif args.step == "load-proof":
        load_proof(args.extension)
    elif args.step == "smoke":
        embedding_smoke(args.extension, args.model)
    else:
        sqlite_vec_smoke(args.extension, args.model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
