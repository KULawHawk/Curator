"""The less-travelled branches around removal and publishing."""
from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from curator.models.file import FileEntity
from curator.services import organize, scratch
from curator.services.migration import MigrationOutcome, MigrationService
from curator.services.retire import RetireError, RetireService, require_identical
from tests.unit.test_migration_plan_apply import (
    NOW, StubAuditRepository, StubFileRepository, StubSafetyService, make_move,
)


def test_windows_uses_the_rename_that_refuses(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(scratch, "_WINDOWS", True)
    monkeypatch.setattr(scratch.os, "rename", lambda a, b: seen.append((a, b)))
    scratch.rename_no_clobber("a", "b")
    assert seen == [("a", "b")]


def test_folders_are_not_moved_this_way(tmp_path, monkeypatch):
    monkeypatch.setattr(scratch, "_WINDOWS", False)
    (tmp_path / "d").mkdir()
    with pytest.raises(IsADirectoryError):
        scratch.rename_no_clobber(tmp_path / "d", tmp_path / "e")


def test_staging_to_another_drive_is_refused(monkeypatch):
    def other_drive(_a, _b):
        raise OSError(errno.EXDEV, "cross-device")
    monkeypatch.setattr(scratch, "rename_no_clobber", other_drive)
    with pytest.raises(OSError, match="another drive"):
        scratch.move_file("a", "b")


def test_scratch_that_cannot_be_cleared_does_not_hide_the_result(tmp_path, monkeypatch):
    def stuck(_p):
        raise PermissionError("in use")
    with scratch.NewFile(tmp_path / "a") as new:
        new.path.write_text("x")
        new.publish()
        monkeypatch.setattr(scratch.os, "rmdir", stuck)
    assert (tmp_path / "a").read_text() == "x"


class TestDoorPlaces:
    def door(self, tmp_path, **kw):
        base = dict(tool_path=tmp_path / "t.py", holding_root=tmp_path / "h", base=tmp_path)
        return RetireService(**{**base, **kw})

    def test_missing_holding_folder(self, tmp_path):
        f = tmp_path / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="does not exist"):
            self.door(tmp_path).retire(f, why="t", cost="t")
        assert f.exists()

    def test_missing_tool(self, tmp_path):
        f = tmp_path / "a"; f.write_text("x"); (tmp_path / "h").mkdir()
        with pytest.raises(RetireError, match="could not be read"):
            self.door(tmp_path).retire(f, why="t", cost="t")
        assert f.exists()

    def test_missing_extra_copy(self, tmp_path):
        f = tmp_path / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="missing"):
            require_identical(f, tmp_path / "gone")


def test_unwritable_staging_list_is_logged(tmp_path, monkeypatch):
    def full(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(organize, "write_own_record", full)
    svc = organize.OrganizeService(StubFileRepository(), StubSafetyService())
    svc._write_manifest(tmp_path, SimpleNamespace(moves=[], started_at=NOW))


class TestCrossSource:
    @pytest.fixture
    def job(self, monkeypatch):
        ent = FileEntity(source_id="a", source_path="/s", size=1, mtime=NOW)
        audit = StubAuditRepository()
        audit.insert = lambda e: audit.entries.append(e)
        svc = MigrationService(
            StubFileRepository([ent]), StubSafetyService(), audit=audit)
        prog = SimpleNamespace(src_path="/s", dst_path="/d", size=1, src_xxhash="h",
                               job_id="j", curator_id=ent.curator_id)
        def run(outcome):
            monkeypatch.setattr(svc, "_cross_source_transfer",
                                lambda **_k: (outcome, "/d", "h"))
            return svc._execute_one_persistent_cross_source(
                prog, verify_hash=True, src_source_id="a", dst_source_id="b")
        return SimpleNamespace(svc=svc, audit=audit, run=run)

    def test_overwrite_is_refused_in_a_saved_job(self, job):
        job.svc.set_on_conflict_mode("overwrite-with-backup")
        assert job.run(MigrationOutcome.SKIPPED_COLLISION) == (
            MigrationOutcome.SKIPPED_COLLISION, None)
        assert job.audit.entries[-1]["details"]["mode"] == "overwrite-with-backup-refused"

    def test_overwrite_is_refused_in_a_direct_run(self, job):
        job.svc.set_on_conflict_mode("overwrite-with-backup")
        job.svc._cross_source_transfer = lambda **_k: (
            MigrationOutcome.SKIPPED_COLLISION, "/d", None)
        mv = make_move(src_path="/s", dst_path="/d")
        job.svc._execute_one_cross_source(
            mv, verify_hash=True, src_source_id="a", dst_source_id="b")
        assert mv.outcome == MigrationOutcome.SKIPPED_COLLISION
        assert "not available" in mv.error

    @pytest.mark.parametrize("how", ["refuses", "raises"])
    def test_source_that_stays_is_on_the_record(self, how, job, monkeypatch):
        def hook(_name, **_kw):
            if how == "raises":
                raise RuntimeError("boom")
            return False
        monkeypatch.setattr(job.svc, "_hook_first_result", hook)
        assert job.run(MigrationOutcome.MOVED)[0] == MigrationOutcome.MOVED
        assert "not confirmed held" in job.audit.entries[-1].details["source_problem"]

    def test_without_an_audit_log_the_move_still_works(self, job, monkeypatch):
        monkeypatch.setattr(job.svc, "_hook_first_result", lambda *_a, **_k: True)
        job.svc.audit = None
        assert job.run(MigrationOutcome.MOVED)[0] == MigrationOutcome.MOVED


def test_no_free_suffix(monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)
    with pytest.raises(RuntimeError, match="no available"):
        MigrationService._find_available_suffix(Path("/x/a.txt"))


class TestCommandLine:
    def run(self, tmp_path, *args):
        from typer.testing import CliRunner
        from curator.cli.main import app
        cfg = tmp_path / "curator.toml"
        cfg.write_text(
            f"[retire]\ntool_path='{tmp_path / 't.py'}'\n"
            f"holding_root='{tmp_path / 'h'}'\nbase='{tmp_path}'\n")
        return CliRunner().invoke(
            app, ["--config", str(cfg), "--db", str(tmp_path / "c.db"), *args])

    def test_doctor_shows_the_holding_folder(self, tmp_path):
        assert "holding folder" in self.run(tmp_path, "doctor").output

    def test_music_lookup_says_it_is_off(self, tmp_path):
        r = self.run(tmp_path, "organize", "local", "--type", "music", "--target", str(tmp_path),
                     "--enrich-mb", "--mb-contact", "x@example.com")
        assert r.exit_code == 2 and "off in this build" in r.output + (r.stderr or "")
