"""The one door for taking a file or folder out of its place.

Curator never deletes. It hands the path to the project's ``safe_retire`` tool,
which moves it into a holding folder on the same drive and writes a ledger
line. If the tool is missing, changed, refuses or fails, nothing else is tried:
the item stays where it is and the caller gets a :class:`RetireError`.

The tool is not shipped with Curator. ``[retire]`` in ``curator.toml`` says
where it is; its fingerprint is fixed here and cannot be set from there.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from curator.services import guard
from curator.services.approved import plain

if TYPE_CHECKING:
    from curator.config import Config

PINNED_SHA256 = "7ebd08ea0550e8c6ceb7a98557ab77c31cd030ca42c1be4e7fb4a49aceaec514"
"""safe_retire.py v3.1."""


class RetireError(Exception):
    """The item was not confirmed as safely held."""


def sha256_of(path: str | os.PathLike[str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def require_identical(kept: str | os.PathLike[str], extra: str | os.PathLike[str]) -> str:
    """The SHA-256 both files have. Raises unless ``extra`` is a spare copy of
    ``kept``, read fresh from disk."""
    kept, extra = Path(kept), Path(extra)
    if not kept.is_file():
        raise RetireError(f"The copy to keep is missing: {kept}")
    if not extra.is_file():
        raise RetireError(f"{extra} is missing or is not a file.")
    guard.current().require(kept)
    guard.current().require(extra)
    if os.path.samefile(kept, extra):
        raise RetireError(f"{extra} and {kept} are the same file, not two copies.")
    digest = sha256_of(kept)
    if digest != sha256_of(extra):
        raise RetireError(f"{extra} and {kept} are no longer identical.")
    return digest


def _device(path: Path) -> object:
    return os.lstat(path).st_dev


class RetireService:
    """Runs the pinned tool. Unconfigured, it refuses everything."""

    def __init__(
        self,
        *,
        tool_path: str | os.PathLike[str] | None = None,
        holding_root: str | os.PathLike[str] | None = None,
        base: str | os.PathLike[str] | None = None,
        who: str = "curator",
        expected_sha256: str = PINNED_SHA256,
    ) -> None:
        self.tool_path = Path(tool_path) if tool_path else None
        self.holding_root = Path(holding_root) if holding_root else None
        self.base = Path(base) if base else None
        self.who = who
        self.expected_sha256 = expected_sha256

    @classmethod
    def from_config(cls, config: "Config") -> "RetireService":
        return cls(
            tool_path=config.get("retire.tool_path"),
            holding_root=config.get("retire.holding_root"),
            base=config.get("retire.base"),
            who=config.get("retire.who") or "curator",
        )

    def retire(self, path: str | os.PathLike[str], *, why: str, cost: str) -> None:
        """Move ``path`` into holding, or raise :class:`RetireError`."""
        if not (self.tool_path and self.holding_root and self.base):
            raise RetireError(
                "Removal is not set up ([retire] in curator.toml), "
                "so nothing was removed."
            )
        target = Path(plain(os.path.abspath(path)))
        if not os.path.lexists(target):
            raise RetireError(f"{target} does not exist.")
        self._check_places(target, Path(plain(os.path.abspath(self.holding_root))))
        try:
            guard.current().require_all(target)  # the tool reads what it moves
        except guard.GuardedPathError as e:
            raise RetireError(f"Not removed: {e}") from e
        try:
            actual = sha256_of(self.tool_path)
        except OSError as e:
            raise RetireError(f"safe_retire could not be read ({e}). Nothing was removed.") from e
        if actual != self.expected_sha256:
            raise RetireError(
                "safe_retire does not match its approved SHA-256. Nothing was removed."
            )
        why, cost = (re.sub(r"[\r\n|]+", " ", s) for s in (why, cost))  # one ledger line
        run = subprocess.run(  # no timeout: stopping it mid-move would be worse
            [
                sys.executable, "-I", "-B", str(self.tool_path), str(target),
                "--who", self.who, "--why", why, "--cost", cost,
                "--holding-root", str(self.holding_root), "--base", str(self.base),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
        said = (run.stdout + run.stderr).strip()[-500:]
        if run.returncode != 0:
            raise RetireError(
                f"safe_retire did not finish (exit {run.returncode}). "
                f"Check the holding folder. It said: {said}"
            )
        if os.path.lexists(target):
            raise RetireError(f"safe_retire reported success, but {target} is still there.")
        logger.info("held {p}: {s}", p=target, s=said)

    @staticmethod
    def _check_places(target: Path, holding: Path) -> None:
        if target == holding or target in holding.parents or holding in target.parents:
            raise RetireError(f"{target} is, contains or is inside the holding folder.")
        if not holding.is_dir():
            raise RetireError(f"The holding folder {holding} does not exist.")
        if _device(target) != _device(holding):
            raise RetireError("The holding folder must be on the same drive as the item.")
