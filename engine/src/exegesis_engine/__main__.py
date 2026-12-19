from __future__ import annotations

import sys

from exegesis_engine.api.cli import parse_args
from exegesis_engine.api.cli_dispatch import dispatch_cli


def _dispatch() -> int:
    return dispatch_cli(parse_args())


UNEXPECTED_FAILURE_EXIT = 1


def _unexpected_failure_text(exc: Exception) -> str:
    """Name a failure no handler answered, without the exception's own text.

    That text is whatever the store, SQLite or the file system raised, and can
    quote a local path, a label or a row; only the exception's type is named.
    """
    return f"Error: the command failed unexpectedly ({type(exc).__name__})"


def _main() -> int:
    """Run the command line for a person.

    The storage layer lets a test harness open projects under an empty
    passphrase when the environment says so. A person's command line is not
    a test run, so the opt-in is switched off before anything is dispatched.

    A handler answers its own failures with an exit code and a text. Anything
    it leaves as an exception is answered here on stderr with exit 1 and the
    exception's type only, instead of a traceback that carries local paths.
    SystemExit (argparse's usage errors and --help) and KeyboardInterrupt are
    not exceptions of that kind and pass through unchanged.
    """
    from exegesis_engine.storage.sqlite_store import forbid_default_passphrase_compat

    try:
        forbid_default_passphrase_compat()
        return _dispatch()
    except Exception as exc:
        sys.stderr.write(_unexpected_failure_text(exc) + "\n")
        return UNEXPECTED_FAILURE_EXIT


if __name__ == "__main__":
    raise SystemExit(_main())
