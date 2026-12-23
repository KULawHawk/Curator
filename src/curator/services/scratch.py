"""Temporary files Curator creates itself, and the only code that erases any.

Everything else in Curator that takes a file away goes through
:mod:`curator.services.retire`. This module may erase only what it made in the
same run: one private folder next to the destination, holding one new file.
"""

from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path
from typing import Callable

from curator.services import problems

_WINDOWS = os.name == "nt"


def rename_no_clobber(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """Rename ``src`` to ``dst`` on the same drive; never replace ``dst``.

    The check and the rename are one step, so a file that appears at the last
    moment is safe too. Raises :class:`FileExistsError` if ``dst`` exists.
    """
    if _WINDOWS:
        os.rename(src, dst)  # Windows refuses when dst exists
        return
    if os.path.isdir(src) and not os.path.islink(src):
        raise IsADirectoryError(f"only files can be moved this way: {src}")
    os.link(src, dst, follow_symlinks=False)  # fails when dst exists
    os.unlink(src)  # the same file now lives at dst; this drops the old name


def move_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """:func:`rename_no_clobber`, with a plain message for the common refusal.

    A move to another drive would mean copying and then erasing the original,
    so it is refused; ``curator migrate`` does that with checks.
    """
    try:
        rename_no_clobber(src, dst)
    except OSError as e:
        if e.errno == errno.EXDEV or getattr(e, "winerror", None) == 17:
            raise OSError(
                e.errno, f"{dst} is on another drive; use `curator migrate` instead"
            ) from e
        raise


def write_own_record(
    path: Path, text: str, *, prepare: Callable[[Path], None] | None = None,
) -> None:
    """Update a record file that Curator itself keeps (never a user's file).

    The new version is complete before it takes the old one's place, so a
    crash cannot leave half a record. ``prepare`` runs on the finished new
    version first, for example to restrict who may read it.
    """
    with NewFile(path) as new:
        new.path.write_text(text, encoding="utf-8")
        if prepare is not None:
            prepare(new.path)
        os.replace(new.path, path)


class NewFile:
    """Build a file privately, then publish it under a name that must be free.

    ::

        with NewFile(dst) as new:
            write_something(new.path)
            new.publish()

    Leaving the block without :meth:`publish` erases only the private copy.
    """

    def __init__(self, dst: str | os.PathLike[str]) -> None:
        self.dst = Path(dst)

    def __enter__(self) -> "NewFile":
        self.dst.parent.mkdir(parents=True, exist_ok=True)
        self._dir = Path(tempfile.mkdtemp(prefix=".curator-", dir=self.dst.parent))
        # Keep the extension: some writers choose a format by it.
        self.path = self._dir / ("new" + self.dst.suffix)
        return self

    def publish(self) -> Path:
        rename_no_clobber(self.path, self.dst)
        return self.dst

    def __exit__(self, *_exc: object) -> None:
        try:
            if os.path.lexists(self.path):
                os.unlink(self.path)
            os.rmdir(self._dir)
        except OSError as e:
            problems.note("a temporary folder was left behind", where=self._dir, error=e)
