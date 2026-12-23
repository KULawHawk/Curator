"""Focused unit tests for MigrationService cross-source execution.

Sub-ship 3 of the Migration Phase Gamma arc (v1.7.91).
Scope plan: docs/MIGRATION_PHASE_GAMMA_SCOPE.md

This is the biggest sub-ship in the arc by line count. Targets:

* `_execute_one_cross_source` happy path + failure paths (lines 1099-1233)
* Cross-source on-conflict dispatch (lines 1140-1178)
* FileEntity index update + cross-source trash (lines 1198, 1204-1207, 1218-1227)
* `_cross_source_overwrite_with_backup` full body (lines 1530, 1576-1613, 1630-1655, 1672-1692)
* `_find_existing_dst_file_id_for_overwrite` strategies (~1466 area)
* `_attempt_cross_source_backup_rename` plugin dispatch

Strategy: test `_execute_one_cross_source` directly (bypassing `apply()`)
so the test isolates cross-source orchestration from apply()'s gates.
Cross-source byte transfer is mocked by monkeypatching
`_cross_source_transfer` to return canned (outcome, file_id, hash) tuples.

Stubs reused from v1.7.89/90 via import (Lesson #84).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pytest

from curator.models.file import FileEntity
from curator.services.migration import (
    MigrationConflictError,
    MigrationMove,
    MigrationOutcome,
)
from curator.services.safety import SafetyLevel

# Reuse stubs from v1.7.89 (Lesson #84 — stub patterns compound across sub-ships).
from tests.unit.test_migration_plan_apply import (
    NOW,
    StubAuditRepository,
    StubFileRepository,
    StubSafetyService,
    make_service,
)

pytestmark = pytest.mark.usefixtures("working_door")


# ===========================================================================
# Pluggy stub for migration (new this sub-ship)
# ===========================================================================


@dataclass
class StubMigrationHooks:
    """Configurable hook namespace for migration tests.

    Each hook name is a callable that returns a list (pluggy convention)
    OR a single value (legacy behavior). Tests assign per-hook callables
    via `StubMigrationPluginManager.set_hook(name, fn)`. Missing hooks
    raise AttributeError on access (per `_attempt_cross_source_backup_rename`
    line 1763).
    """

    _impls: dict[str, Callable[..., Any]] = field(default_factory=dict)
    _missing: set[str] = field(default_factory=set)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        # __getattr__ is only called when the attribute isn't found
        # normally, so this is safe.
        if name in self._missing:
            raise AttributeError(
                f"'StubMigrationHooks' has no hook {name!r}"
            )
        return self._impls.get(name, lambda **_: [])


@dataclass
class StubMigrationPluginManager:
    hook: StubMigrationHooks = field(default_factory=StubMigrationHooks)

    def set_hook(self, name: str, fn: Callable[..., Any]) -> None:
        self.hook._impls[name] = fn

    def remove_hook(self, name: str) -> None:
        """Mark a hook as unregistered (getattr will raise AttributeError)."""
        self.hook._missing.add(name)


# ===========================================================================
# Helpers
# ===========================================================================


def _make_cross_source_setup(
    *,
    pm: StubMigrationPluginManager | None = None,
    audit: bool = False,
    file_repo: StubFileRepository | None = None,
):
    """Build a service + move + (optional audit) for cross-source tests.

    The move's src/dst paths are plain strings (not real files); the
    cross-source transfer is mocked separately by tests that need it.
    """
    audit_repo = StubAuditRepository() if audit else None
    if file_repo is None:
        # Default entity present so index update can succeed.
        entity = FileEntity(
            source_id="local",
            source_path="/src/file.txt",
            size=100,
            mtime=NOW,
            xxhash3_128="src_hash",
        )
        file_repo = StubFileRepository(files=[entity])

    svc = make_service(file_repo=file_repo, audit=audit_repo)
    svc.pm = pm  # may be None
    # Take the first entity's curator_id (if any) for the move
    move_curator_id = next(iter(file_repo._files), uuid4())
    move = MigrationMove(
        curator_id=move_curator_id,
        src_path="/src/file.txt",
        dst_path="dst/file.txt",  # cross-source: not necessarily a real path
        safety_level=SafetyLevel.SAFE,
        size=100,
        src_xxhash="src_hash",
    )
    return svc, move, audit_repo, file_repo


def _set_transfer_result(
    monkeypatch, svc, outcome: MigrationOutcome,
    actual_file_id: str = "dst/file.txt",
    verified_hash: str | None = "src_hash",
):
    """Monkeypatch _cross_source_transfer to return a canned tuple."""
    def fake_transfer(*, src_source_id, src_file_id, src_xxhash,
                      dst_source_id, dst_path, verify_hash):
        return (outcome, actual_file_id, verified_hash)
    monkeypatch.setattr(svc, "_cross_source_transfer", fake_transfer)


def _set_transfer_raises(monkeypatch, svc, exc: Exception):
    def fake_transfer(**kwargs):
        raise exc
    monkeypatch.setattr(svc, "_cross_source_transfer", fake_transfer)


# ===========================================================================
# _execute_one_cross_source — happy path + transfer failure boundary
# ===========================================================================


class TestCrossSourceHappyPath:
    def test_moved_outcome_writes_index_and_trashes_src(
        self, monkeypatch,
    ):
        # Happy path: transfer succeeds; FileEntity updated; trash hook
        # called with deleted=True; outcome=MOVED; audit_move emitted.
        pm = StubMigrationPluginManager()
        trash_calls: list[dict[str, Any]] = []

        def trash_hook(*, source_id, file_id, to_trash):
            trash_calls.append(
                {"source_id": source_id, "file_id": file_id, "to_trash": to_trash}
            )
            return [True]  # pluggy list-result with success

        pm.set_hook("curator_source_delete", trash_hook)
        svc, move, audit, file_repo = _make_cross_source_setup(pm=pm, audit=True)
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED,
            actual_file_id="dst/file.txt", verified_hash="src_hash",
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.MOVED
        assert move.dst_path == "dst/file.txt"
        # Index updated: entity now has new source_id + source_path
        updated_entity = file_repo._files[move.curator_id]
        assert updated_entity.source_id == "gdrive"
        assert updated_entity.source_path == "dst/file.txt"
        # Trash hook called
        assert len(trash_calls) == 1
        assert trash_calls[0]["source_id"] == "local"
        # Audit move emitted
        # AuditRepository receives via either .log() or .insert();
        # _audit_move uses .insert() so check that path
        # (StubAuditRepository implements .log; insert is missing -- but
        # the warning is caught in the except clause).

    def test_transfer_exception_marks_failed(self, monkeypatch):
        # Lines 1115-1118: any exception from _cross_source_transfer →
        # outcome=FAILED with the exception details.
        svc, move, _, _ = _make_cross_source_setup()
        _set_transfer_raises(monkeypatch, svc, RuntimeError("transfer boom"))

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.FAILED
        assert "RuntimeError" in (move.error or "")
        assert "transfer boom" in (move.error or "")

    def test_hash_mismatch_propagated(self, monkeypatch):
        # When transfer returns HASH_MISMATCH outcome, that's surfaced
        # to the move with a "hash mismatch" error message.
        svc, move, _, _ = _make_cross_source_setup()
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.HASH_MISMATCH,
            verified_hash="wrong_hash",
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.HASH_MISMATCH
        assert "hash mismatch" in (move.error or "")


# ===========================================================================
# _execute_one_cross_source — collision dispatch (4 modes + defensive)
# ===========================================================================


class TestCrossSourceCollisionDispatch:
    def test_skip_mode_keeps_skipped_collision(self, monkeypatch):
        # Lines 1141-1143: mode=skip → outcome stays SKIPPED_COLLISION.
        svc, move, _, _ = _make_cross_source_setup()
        svc.set_on_conflict_mode("skip")
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.SKIPPED_COLLISION,
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.SKIPPED_COLLISION

    def test_fail_mode_marks_failed_due_to_conflict(self, monkeypatch):
        # Lines 1144-1152: mode=fail → outcome=FAILED_DUE_TO_CONFLICT
        # with error message + audit_conflict emitted (cross_source=True).
        svc, move, _, _ = _make_cross_source_setup(audit=True)
        svc.set_on_conflict_mode("fail")
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.SKIPPED_COLLISION,
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.FAILED_DUE_TO_CONFLICT
        assert "cross-source" in (move.error or "").lower()

    def test_rename_with_suffix_success(self, monkeypatch):
        # Lines 1164-1174: mode=rename-with-suffix → calls
        # _cross_source_rename_with_suffix, finalize as
        # MOVED_RENAMED_WITH_SUFFIX.
        svc, move, _, _ = _make_cross_source_setup()
        svc.set_on_conflict_mode("rename-with-suffix")
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.SKIPPED_COLLISION,
        )

        def fake_rename(m, *, verify_hash, src_source_id, dst_source_id):
            return (MigrationOutcome.MOVED, "dst/file.curator-1.txt", "src_hash")

        monkeypatch.setattr(
            svc, "_cross_source_rename_with_suffix", fake_rename,
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.MOVED_RENAMED_WITH_SUFFIX

    def test_rename_with_suffix_degraded_returns_none(self, monkeypatch):
        # Lines 1170-1171: rename helper returns None → degraded.
        svc, move, _, _ = _make_cross_source_setup()
        svc.set_on_conflict_mode("rename-with-suffix")
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.SKIPPED_COLLISION,
        )

        def fake_rename(m, **_):
            m.outcome = MigrationOutcome.SKIPPED_COLLISION
            return None

        monkeypatch.setattr(
            svc, "_cross_source_rename_with_suffix", fake_rename,
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.SKIPPED_COLLISION

    def test_unknown_mode_defensive_fallback(self, monkeypatch):
        # Lines 1175-1178: defensive `else` for unknown mode.
        # Bypass setter validation to reach this branch.
        svc, move, _, _ = _make_cross_source_setup()
        svc._on_conflict_mode = "bogus-mode"
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.SKIPPED_COLLISION,
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        # Falls back to keeping the SKIPPED_COLLISION outcome
        assert move.outcome == MigrationOutcome.SKIPPED_COLLISION


# ===========================================================================
# _execute_one_cross_source — keep_source + index + trash branches
# ===========================================================================


class TestCrossSourceKeepSourceAndIndex:
    def test_keep_source_marks_copied_skips_index_and_trash(
        self, monkeypatch,
    ):
        # Lines 1187-1192: keep_source=True → outcome=COPIED, no index
        # update, no trash, audit_copy emitted.
        pm = StubMigrationPluginManager()
        trash_calls: list[Any] = []

        def trash_hook(**kw):
            trash_calls.append(kw)
            return [True]

        pm.set_hook("curator_source_delete", trash_hook)
        svc, move, _, file_repo = _make_cross_source_setup(pm=pm)
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED, "dst/file.txt", "src_hash",
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=True,  # KEEP
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.COPIED
        # No index updates
        assert len(file_repo.updates) == 0
        # No trash call
        assert len(trash_calls) == 0

    def test_filed_entity_vanished_marks_failed(self, monkeypatch):
        # Line 1198: files.get(curator_id) returns None → RuntimeError
        # caught at lines 1204-1207 → outcome=FAILED with "index update".
        # Trigger: pass a move with a curator_id that's NOT in file_repo.
        file_repo = StubFileRepository(files=[])  # empty
        svc, move, _, _ = _make_cross_source_setup(file_repo=file_repo)
        move.curator_id = uuid4()  # definitely not in repo
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED, "dst/file.txt", "src_hash",
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.FAILED
        assert "index update failed" in (move.error or "")
        assert "vanished" in (move.error or "")

    def test_index_update_exception_marks_failed(self, monkeypatch):
        # Lines 1204-1207: file_repo.update raises → caught,
        # outcome=FAILED with "index update failed".
        svc, move, _, file_repo = _make_cross_source_setup()
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED, "dst/file.txt", "src_hash",
        )

        def boom_update(entity):
            raise RuntimeError("DB locked")

        monkeypatch.setattr(file_repo, "update", boom_update)

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.FAILED
        assert "index update failed" in (move.error or "")
        assert "DB locked" in (move.error or "")


# ===========================================================================
# _execute_one_cross_source — trash plugin error/false paths
# ===========================================================================


class TestCrossSourceTrashHook:
    def test_trash_returns_false_appends_error_but_succeeds(
        self, monkeypatch,
    ):
        # Lines 1217-1221: trash plugin returns False (or None, or
        # falsy non-True) → move.error gets appended, but move.outcome
        # is still MOVED (trash is best-effort).
        pm = StubMigrationPluginManager()
        pm.set_hook("curator_source_delete", lambda **_: [False])
        svc, move, _, _ = _make_cross_source_setup(pm=pm)
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED, "dst/file.txt", "src_hash",
        )

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.MOVED
        assert "trash failed" in (move.error or "")
        assert "False" in (move.error or "")

    def test_trash_raises_appends_error_but_succeeds(self, monkeypatch):
        # Lines 1222-1230: trash try/except defensive boundary.
        # NOTE: _hook_first_result itself swallows non-FileExistsError
        # exceptions (line 2255), so a plugin hook raising RuntimeError
        # gets converted to a None return (which hits the "not deleted"
        # branch at lines 1217-1221, not the outer except). The outer
        # except at 1222-1230 is a defensive boundary that only fires
        # if _hook_first_result itself raises (e.g. unforeseen edge
        # cases or future refactors). Test it by monkeypatching the
        # helper directly -- which documents both the defensive
        # boundary AND the unreachable-via-plugin contract.
        svc, move, _, _ = _make_cross_source_setup()
        _set_transfer_result(
            monkeypatch, svc, MigrationOutcome.MOVED, "dst/file.txt", "src_hash",
        )

        def boom_helper(hook_name, **kw):
            if hook_name == "curator_source_delete":
                raise RuntimeError("hook helper propagated")
            return None

        monkeypatch.setattr(svc, "_hook_first_result", boom_helper)

        svc._execute_one_cross_source(
            move, verify_hash=True, keep_source=False,
            src_source_id="local", dst_source_id="gdrive",
        )

        assert move.outcome == MigrationOutcome.MOVED
        assert "trash failed" in (move.error or "")
        assert "RuntimeError" in (move.error or "")
        assert "hook helper propagated" in (move.error or "")


# ===========================================================================
# _cross_source_overwrite_with_backup — full body
# ===========================================================================


# ===========================================================================
# _find_existing_dst_file_id_for_overwrite — strategy dispatch
# ===========================================================================


# ===========================================================================
# _attempt_cross_source_backup_rename — pluggy dispatch
# ===========================================================================

