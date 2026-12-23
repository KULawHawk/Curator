"""One approval card, for one batch of duplicates, when space has run out.

Duplicates normally wait 72 hours in the holding folder before anyone may
purge them. When a job has no room, the owner can approve a shorter wait for
one batch:

1. :meth:`OverrideService.propose` writes the batch to ``<id>.json``.
2. A *different* agent checks it and writes ``<id>.review.json``: the file's
   SHA-256, ``PASS`` or ``HOLD``, who, and when. Curator only reads that.
3. :meth:`OverrideService.card` reads every file again and makes the card.
4. :meth:`OverrideService.approve` takes the typed name, reads every file a
   third time, and moves the ones that still match to the holding folder.

Nothing is purged here, and nothing is remembered: each batch needs its own
card and its own typed name. ``[override]`` in ``curator.toml`` must be filled
in first; until then nothing is offered.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from loguru import logger

from curator.services.approved import canon, inside, plain
from curator.services.cleanup import ApplyReport, CleanupFinding, CleanupKind, CleanupReport
from curator.services.retire import RetireError, RetireService, require_identical, sha256_of
from curator.services.safety import SafetyLevel
from curator.services.scratch import NewFile

if TYPE_CHECKING:
    from curator.services.cleanup import CleanupService

DRIVE = "C:"

CARD = (
    "Override the 72-hour wait for THIS batch only. "
    "{count} exact duplicates on C:, total {gb:.2f} GB. "
    "Every file is listed below with its master. "
    "Two fresh SHA-256 matches passed at {checked}. "
    "A second agent marked PASS at {passed}. "
    "Type your name to approve this batch only: ____"
)

FREES_NOTHING = (
    "The holding folder is on the same drive, so moving files there frees no "
    "space until they are purged, which is a separate step outside Curator."
)


class OverrideError(RuntimeError):
    """No card can be shown, or the batch was not approved. Nothing moved."""


@dataclass(frozen=True)
class Item:
    path: str
    size: int
    sha256: str
    master: str
    source_id: str = "local"


@dataclass(frozen=True)
class Batch:
    id: str
    made: str
    proposer: str
    blocked_job: str
    items: tuple[Item, ...]

    @classmethod
    def load(cls, file: Path) -> "Batch":
        data = json.loads(file.read_text(encoding="utf-8"))
        return cls(**data | {"items": tuple(Item(**i) for i in data["items"])})


@dataclass(frozen=True)
class Card:
    """``text`` is what the owner sees. ``batch`` holds only what still matched."""

    batch: Batch
    text: str
    reviewer: str
    passed: str


def chicago(when: datetime) -> str:
    return when.astimezone(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %I:%M %p CT")


def _drive(path: str) -> str:
    return os.path.splitdrive(plain(os.path.abspath(path)))[0].upper()


def _free_gb(folder: str) -> float:
    return shutil.disk_usage(folder).free / 1e9


class OverrideService:
    def __init__(
        self,
        cleanup: "CleanupService",
        retire: RetireService,
        settings: dict[str, Any],
        *,
        free_gb: Callable[[str], float] | None = None,
    ) -> None:
        self.cleanup = cleanup
        self.retire = retire
        self.settings = settings
        self.free_gb = free_gb or _free_gb

    # ---- 1. the batch ----

    def propose(self, report: CleanupReport, blocked_job: str) -> Batch | None:
        """Write a batch from the exact duplicates in ``report``.

        Returns None, and says nothing, unless a job is blocked, the drive is
        below the owner's floor, and at least one file may be offered.
        """
        self._check_settings()
        if not blocked_job.strip() or not self._space_is_short():
            return None
        items: list[Item] = []
        for f in report.findings:
            item = Item(f.path, 0, "", f.details.get("kept_path") or "",
                        f.details.get("source_id") or "local")
            taken = {i.path for i in items}
            if f.path in {i.master for i in items} or item.master in taken:
                continue  # a master stays; it is never also a spare
            if checked := self._offerable(item):
                items.append(checked)
        if not items:
            return None
        now = datetime.now(timezone.utc)
        digest = hashlib.sha256(repr((now, items)).encode()).hexdigest()
        batch = Batch(
            id=f"{now:%Y%m%d-%H%M%S}-{digest[:8]}", made=now.isoformat(),
            proposer=self.retire.who, blocked_job=blocked_job.strip(), items=tuple(items),
        )
        self._write_new(self._file(batch.id), asdict(batch))
        return batch

    def _offerable(self, item: Item) -> Item | None:
        """``item`` with a fresh size and SHA-256, or None if it may not be offered."""
        try:
            why = self._why_not(item)
            if why is None:
                digest = require_identical(item.master, item.path)
                if not self._replaceable(item.path, digest):
                    why = "it may be the only copy outside this drive"
        except (RetireError, OSError) as e:  # GuardedPathError is an OSError
            why = str(e)
        if why:
            logger.info("not offered: {p}: {w}", p=item.path, w=why)
            return None
        return replace(item, size=os.path.getsize(item.path), sha256=digest)

    def _why_not(self, item: Item) -> str | None:
        for place in (item.path, item.master):
            if not place or _drive(place) != DRIVE:
                return f"it or its master is not on {DRIVE}"
            here = canon(place)
            if any(p.lower().startswith("onedrive") for p in Path(here).parts):
                return "it or its master is in OneDrive"
            if any(inside(here, canon(f)) for f in self.settings["never"]):
                return "it or its master is in a folder that is never offered"
            if self.retire.holding_root and inside(here, canon(self.retire.holding_root)):
                return "it or its master is in the holding folder"
        if os.lstat(item.path).st_dev != os.lstat(item.master).st_dev:
            return "it and its master are on different drives"
        if self.cleanup.safety.check_path(item.path).level == SafetyLevel.REFUSE:
            return "it is a system file"
        return None

    def _replaceable(self, path: str, digest: str) -> bool:
        """In a folder the owner calls rebuildable, or on another disk right now.
        A record saying it was copied elsewhere does not count."""
        if any(inside(canon(path), canon(f)) for f in self.settings.get("rebuildable") or []):
            return True
        for other in self.cleanup.file_repo.find_by_sha256(digest):
            if _drive(other.source_path) == DRIVE:
                continue
            try:
                require_identical(path, other.source_path)
                return True
            except (RetireError, OSError) as e:
                logger.info("not a second copy: {e}", e=e)
        return False

    # ---- 2 and 3. the review and the card ----

    def card(self, batch_id: str) -> Card:
        """Read every file again and make the card, or raise :class:`OverrideError`."""
        self._check_settings()
        file = self._file(batch_id)
        if not file.is_file():
            raise OverrideError(f"There is no batch {batch_id!r}.")
        if self._used(batch_id).exists():
            raise OverrideError(f"Batch {batch_id} was already used. A new batch needs a new card.")
        reviewer, passed = self._read_review(file, batch_id)
        if not self._space_is_short():
            raise OverrideError("There is enough free space, so the 72 hours run as usual.")
        batch = Batch.load(file)
        same = tuple(i for i in batch.items if self._offerable(i) == i)
        if not same:
            raise OverrideError(f"Batch {batch_id} has no file that still matches.")
        text = CARD.format(
            count=len(same), gb=sum(i.size for i in same) / 1e9,
            checked=chicago(datetime.now(timezone.utc)), passed=chicago(passed),
        )
        lines = [f"{i.path} | {i.size} bytes | {i.sha256} | {i.master}" for i in same]
        return Card(replace(batch, items=same), "\n".join([text, *lines]), reviewer, chicago(passed))

    def _read_review(self, file: Path, batch_id: str) -> tuple[str, datetime]:
        review = file.with_name(f"{batch_id}.review.json")
        if not review.is_file():
            raise OverrideError(f"Batch {batch_id} is waiting for a second agent's review.")
        try:
            said = json.loads(review.read_text(encoding="utf-8"))
            verdict, who, seen, time = (
                str(said.get(k) or "").strip() for k in ("verdict", "who", "batch_sha256", "time"))
        except (OSError, ValueError, AttributeError) as e:
            raise OverrideError(f"The review of batch {batch_id} could not be read.") from e
        if seen != sha256_of(file):
            raise OverrideError("The review is of a different version of this batch.")
        if verdict != "PASS":
            raise OverrideError(
                "The second agent said HOLD." if verdict == "HOLD"
                else "The review says neither PASS nor HOLD.")
        if not who:
            raise OverrideError("The review does not say who made it.")
        made = Batch.load(file)
        if who.casefold() in (made.proposer.casefold(), self.retire.who.casefold()):
            raise OverrideError("The review is by the same agent that proposed the batch.")
        try:
            when = datetime.fromisoformat(time)
            fits = (datetime.fromisoformat(made.made) <= when
                    <= datetime.now(timezone.utc) + timedelta(minutes=5))
        except (ValueError, TypeError):
            fits = False
        if not fits:
            raise OverrideError("The review's time is missing, unclear or impossible.")
        return who, when

    # ---- 4. the owner's answer ----

    def approve(self, card: Card, typed_name: str | None) -> ApplyReport:
        """Move the batch to holding if ``typed_name`` is exactly the owner's name.

        Files that changed since the card stay and are reported as failed.
        """
        if typed_name is None or typed_name.strip() != self.settings["approver"].strip():
            raise OverrideError("That is not the owner's name. The batch is not approved.")
        name, batch, now = typed_name.strip(), card.batch, datetime.now(timezone.utc)
        try:  # used up before anything moves, so it can never be used twice
            self._write_new(self._used(batch.id), {"approved_by": name, "time": now.isoformat()})
        except FileExistsError as e:
            raise OverrideError(f"Batch {batch.id} was already used.") from e
        report = CleanupReport(kind=CleanupKind.DUPLICATE_FILE, root=DRIVE)
        for i in batch.items:
            report.findings.append(CleanupFinding(
                path=i.path, kind=CleanupKind.DUPLICATE_FILE, size=i.size,
                details={
                    "kept_path": i.master, "source_id": i.source_id, "sha256": i.sha256,
                    "why": (
                        f"exact duplicate of {i.master}; batch {batch.id}; "
                        f"approved by typed name {name} at {chicago(now)}; override yes; "
                        f"sha256 of the file {i.sha256}; sha256 of the master {i.sha256}; "
                        f"second agent PASS by {card.reviewer} at {card.passed}; "
                        "72 h override, this batch only"
                    ),
                },
            ))
        return self.cleanup.apply(report)

    # ---- small things ----

    def _check_settings(self) -> None:
        s = self.settings
        floor = s.get("floor_gb")
        wrong = {
            "batches": not (s.get("batches") and Path(s["batches"]).is_dir()),
            "approver": not str(s.get("approver") or "").strip(),
            "floor_gb": isinstance(floor, bool) or not isinstance(floor, (int, float)) or floor <= 0,
            "never": not isinstance(s.get("never"), list),
            "rebuildable": not isinstance(s.get("rebuildable") or [], list),
        }
        for name, bad in wrong.items():
            if bad:
                raise OverrideError(f"override.{name} is not set up in curator.toml.")

    def _space_is_short(self) -> bool:
        return self.free_gb(str(self.retire.holding_root)) < self.settings["floor_gb"]

    def _file(self, batch_id: str) -> Path:
        if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", batch_id):
            raise OverrideError(f"There is no batch {batch_id!r}.")
        return Path(self.settings["batches"]) / f"{batch_id}.json"

    def _used(self, batch_id: str) -> Path:
        return self._file(batch_id).with_name(f"{batch_id}.used.json")

    @staticmethod
    def _write_new(path: Path, data: dict[str, Any]) -> None:
        with NewFile(path) as new:
            new.path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            new.publish()
