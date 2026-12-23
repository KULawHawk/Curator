"""The folders and files the owner has approved, read from a plain list.

One full path per line, blank lines ignored: a folder (and everything in it)
or one exact file. Curator uses two such lists. ``--roots-file`` says what may
be listed by name, size and date. ``--hash-roots-file`` says what may also be
opened. Nothing is approved by default, and nothing outside a list is touched.

A line that is too broad or unclear is refused by itself, with its line number
and the reason. The other lines still count.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable


def canon(path: str | os.PathLike[str]) -> str:
    """One spelling per place: links resolved, and case folded on Windows."""
    return os.path.normcase(os.path.realpath(path))


def inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


@dataclass(frozen=True)
class Approved:
    folders: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()
    """Why a line does not count. Line numbers only, never the path."""

    def covers(self, canonical: str) -> bool:
        return canonical in self.files or any(inside(canonical, f) for f in self.folders)

    def __len__(self) -> int:
        return len(self.folders) + len(self.files)

    @classmethod
    def parse(cls, text: str, guarded: Callable[[str], str | None]) -> Approved:
        home = canon(Path.home())
        refused: dict[int, str] = {}
        good: dict[int, str] = {}
        for n, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line:
                continue
            place = canon(line)
            if not os.path.isabs(line):
                refused[n] = "not a full path"
            elif not os.path.exists(line):
                refused[n] = "does not exist"
            elif os.path.dirname(place) == place:
                refused[n] = "a whole drive"
            elif inside(home, place):
                refused[n] = "the user's home folder or a folder above it"
            elif rule := guarded(line):
                refused[n] = f"guarded ({rule})"
            else:
                good[n] = place
        for n, a in good.items():
            other = next((m for m, b in good.items() if m != n and (inside(a, b) or inside(b, a))), None)
            if other:
                refused[n] = f"overlaps line {other}"
        kept = [p for n, p in good.items() if n not in refused]
        return cls(
            folders=tuple(p for p in kept if os.path.isdir(p)),
            files=tuple(p for p in kept if not os.path.isdir(p)),
            refused=tuple(f"line {n}: {why}" for n, why in sorted(refused.items())),
        )
