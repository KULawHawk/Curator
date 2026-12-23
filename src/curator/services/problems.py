"""What went wrong in this run without stopping it.

Code that carries on after an error calls :func:`note`. When a command ends,
the command line prints one INCOMPLETE line per kind and does not exit 0, so
work that was only partly done is never reported as finished.
"""

from __future__ import annotations

from collections import Counter

from loguru import logger

FOLDER = "a folder could not be listed"
DETAILS = "a file's details could not be read"
NOT_LOGGED = "an action was done but not written in the log"
NOT_INDEXED = "an action was done but the index still shows the old place"
NOT_HELD = "an original was not confirmed held after its copy was made"

_found: Counter[str] = Counter()


class StepFailed(RuntimeError):
    """A step could not be done at all. The command prints FAIL and exits 1."""


def note(what: str, *, where: object = None, error: object = None, count: int = 1) -> None:
    """Record ``count`` problems. ``what`` is shown to the user; the rest is logged."""
    if count < 1:
        return
    _found[what] += count
    logger.warning("{w}: {p} ({e})", w=what, p=where, e=error)


def unless_gone(what: str, where: object, error: OSError) -> None:
    """:func:`note`, except for something that is simply no longer there."""
    if not isinstance(error, FileNotFoundError):
        note(what, where=where, error=error)


def found() -> dict[str, int]:
    return dict(_found)


def reset() -> None:
    _found.clear()
