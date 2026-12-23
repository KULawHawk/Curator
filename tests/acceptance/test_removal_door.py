"""Removal and overwrite acceptance tests (ids follow the project's test list)."""
from __future__ import annotations

import errno
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import curator
from curator.models.migration import MigrationProgress  # noqa: F401
from curator.services.cleanup import (
    ApplyOutcome, CleanupFinding, CleanupKind, CleanupReport, CleanupService,
)
from curator.services.migration import (
    MigrationOutcome, MigrationPlan, MigrationService,
)
from tests.acceptance.conftest import build, held, ledger, sha, snapshot, use_stand_in
from tests.unit.test_migration_plan_apply import (
    NOW, StubFileRepository, StubSafetyService, make_file_entity, make_move,
)

SRC = Path(curator.__file__).parent


# --------------------------------------------------------------------- helpers

class OpenSafety:
    """Never refuses, so only the removal door decides."""
    def check_path(self, *_a, **_k):
        from curator.services.safety import SafetyLevel
        return SimpleNamespace(level=SafetyLevel.SAFE, concerns=[])


def cleanup(door):
    return build(CleanupService, OpenSafety(), retire=door)


def report(kind, *paths, **details):
    return CleanupReport(
        kind=kind, root="x", started_at=NOW,
        findings=[CleanupFinding(path=str(p), kind=kind, size=1,
                                 details=dict(details)) for p in paths],
    )


def dup_pair(box, body=b"same bytes"):
    keep, dup = box / "keep.txt", box / "dup.txt"
    keep.write_bytes(body); dup.write_bytes(body)
    return keep, dup


def dup_report(keep, dup):
    return report(CleanupKind.DUPLICATE_FILE, dup,
                  kept_path=str(keep), match_kind="exact")


def migration(door, repo=None, **kw):
    return build(MigrationService, file_repo=repo or StubFileRepository(),
                 safety=StubSafetyService(), audit=None, retire=door, **kw)


def run_move(svc, repo, src, dst, **kw):
    ent = make_file_entity(source_path=str(src))
    repo.update(ent)
    mv = make_move(src_path=str(src), dst_path=str(dst))
    mv.curator_id = ent.curator_id
    plan = MigrationPlan(src_source_id="local", src_root=str(src.parent),
                         dst_source_id="local", dst_root=str(dst.parent), moves=[mv])
    return svc.apply(plan, **kw).moves[0]


def local_plugin(door):
    from curator.plugins.core.local_source import Plugin
    p = Plugin()
    if door is not None and hasattr(p, "set_retire"):
        p.set_retire(door)
    return p


# ----------------------------------------------------------- the door itself

class TestDoor:
    def test_not_set_up_refuses(self, box):
        from curator.services.retire import RetireError, RetireService
        f = box / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="not set up"):
            RetireService().retire(f, why="t", cost="t")
        assert f.exists()

    def test_wrong_tool_refuses(self, box, door):
        from curator.services.retire import RetireError
        door.tool_path.write_text(door.tool_path.read_text() + "# changed\n")
        f = box / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="SHA-256"):
            door.retire(f, why="t", cost="t")
        assert f.exists()

    def test_pin_is_not_a_setting(self, tmp_path):
        """No config key can swap the pinned fingerprint."""
        from curator.config import Config
        from curator.services.retire import PINNED_SHA256, RetireService
        cfg = Config.from_dict({"retire": {
            "tool_path": str(tmp_path / "t.py"), "holding_root": str(tmp_path),
            "base": str(tmp_path), "expected_sha256": "0" * 64, "sha256": "0" * 64,
        }})
        assert RetireService.from_config(cfg).expected_sha256 == PINNED_SHA256

    def test_moves_and_writes_ledger(self, box, door, holding):  # R-08
        f = box / "a.txt"; f.write_text("x"); h = sha(f)
        door.retire(f, why="dup of b", cost="rebuildable")
        assert not f.exists()
        (line,) = ledger(holding)
        for part in (str(f), h, "acceptance", "dup of b", "rebuildable", "review: PENDING"):
            assert part in line

    def test_tool_failure_is_an_error(self, box, broken_door):  # R-02
        from curator.services.retire import RetireError
        f = box / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="exit 4"):
            broken_door.retire(f, why="t", cost="t")
        assert f.exists()

    def test_claimed_success_is_checked(self, box, door, holding):
        """Exit 0 with the file still there is a failure, not an OK."""
        use_stand_in(door)
        from curator.services.retire import RetireError
        (holding / "EXIT_CODE").write_text("0")
        f = box / "a"; f.write_text("x")
        with pytest.raises(RetireError, match="still there"):
            door.retire(f, why="t", cost="t")

    def test_other_drive_refused(self, box, door, monkeypatch):  # R-09
        from curator.services import retire
        f = box / "a"; f.write_text("x")
        monkeypatch.setattr(retire, "_device", lambda p: str(p))
        with pytest.raises(retire.RetireError, match="same drive"):
            door.retire(f, why="t", cost="t")
        assert f.exists()

    def test_missing_path_refused(self, box, door):
        from curator.services.retire import RetireError
        with pytest.raises(RetireError, match="does not exist"):
            door.retire(box / "nope", why="t", cost="t")

    def test_holding_folder_itself_refused(self, door, holding):
        from curator.services.retire import RetireError
        inner = holding / "x"; inner.write_text("x")
        for p in (holding, holding.parent, inner):
            with pytest.raises(RetireError, match="holding"):
                door.retire(p, why="t", cost="t")
        assert inner.exists()


# -------------------------------------------------------------- cleanup (CL)

class TestCleanup:
    @pytest.mark.parametrize("which", ["dup", "junk"])
    def test_no_permanent_fallback(self, which, box, broken_door, private_trash, monkeypatch):
        """CL-01, CL-02, CL-08, R-02."""
        import types
        fake = types.ModuleType("curator._vendored.send2trash")
        def boom(_p): raise OSError("trash is broken")
        fake.send2trash = boom
        monkeypatch.setitem(sys.modules, "curator._vendored.send2trash", fake)
        keep, dup = dup_pair(box)
        rep = (dup_report(keep, dup) if which == "dup"
               else report(CleanupKind.JUNK_FILE, dup))
        before = snapshot(box)
        out = cleanup(broken_door).apply(rep)
        assert snapshot(box) == before
        assert out.results[0].outcome == ApplyOutcome.FAILED

    @pytest.mark.parametrize("kind", ["dup", "junk"])
    def test_trash_off_cannot_delete(self, kind, box, door):  # CL-03, NT-03
        keep, dup = dup_pair(box)
        rep = (dup_report(keep, dup) if kind == "dup"
               else report(CleanupKind.JUNK_FILE, dup))
        before = snapshot(box)
        out = cleanup(door).apply(rep, use_trash=False)
        assert snapshot(box) == before
        assert "permanent delete is not available" in out.results[0].error.lower()

    def test_junk_and_duplicate_are_held(self, box, door, holding, private_trash):  # CL-07
        keep, dup = dup_pair(box)
        junk = box / "Thumbs.db"; junk.write_text("j")
        svc = cleanup(door)
        assert svc.apply(dup_report(keep, dup)).deleted_count == 1
        assert svc.apply(report(CleanupKind.JUNK_FILE, junk)).deleted_count == 1
        assert keep.exists() and not dup.exists() and not junk.exists()
        assert len(ledger(holding)) == 2
        assert not private_trash.exists()

    def test_empty_folder_and_its_junk_are_held(self, box, door, holding):  # CL-04, CL-05
        d = box / "emptydir"; d.mkdir(); (d / "Thumbs.db").write_text("j")
        out = cleanup(door).apply(
            report(CleanupKind.EMPTY_DIR, d, system_junk_present=["Thumbs.db"]))
        assert out.deleted_count == 1 and not d.exists()
        assert held(holding, "box/emptydir/Thumbs.db").exists()

    def test_folder_that_filled_up_is_left(self, box, door):
        d = box / "emptydir"; d.mkdir(); (d / "new.txt").write_text("arrived later")
        out = cleanup(door).apply(report(CleanupKind.EMPTY_DIR, d, system_junk_present=[]))
        assert out.results[0].outcome == ApplyOutcome.FAILED
        assert (d / "new.txt").exists()

    def test_broken_link_is_held_not_followed(self, box, door, holding):  # CL-06
        link = box / "broken"
        try:
            link.symlink_to(box / "gone")
        except OSError:
            pytest.skip("INCOMPLETE: this account cannot make symbolic links")
        assert cleanup(door).apply(report(CleanupKind.BROKEN_SYMLINK, link)).deleted_count == 1
        assert not os.path.lexists(link)
        assert held(holding, "box/broken").is_symlink()

    def test_duplicate_rehashed_before_removal(self, box, door):  # 5.1, O-02
        keep, dup = dup_pair(box)
        rep = dup_report(keep, dup)
        dup.write_bytes(b"edited after the scan")
        out = cleanup(door).apply(rep)
        assert dup.read_bytes() == b"edited after the scan"
        assert "no longer identical" in out.results[0].error

    def test_duplicate_without_its_master_is_left(self, box, door):
        keep, dup = dup_pair(box); rep = dup_report(keep, dup); keep.rename(box / "elsewhere")
        out = cleanup(door).apply(rep)
        assert dup.exists() and out.failed_count == 1

    def test_same_file_twice_is_left(self, box, door):
        """A hard link or the same path is not a spare copy."""
        keep = box / "keep.txt"; keep.write_text("x")
        twin = box / "twin.txt"; os.link(keep, twin)
        out = cleanup(door).apply(dup_report(keep, twin))
        assert twin.exists() and "same file" in out.results[0].error


class TestNoTrashSwitch:
    @pytest.mark.parametrize("cmd", [["cleanup", "junk"], ["cleanup", "duplicates"]])
    def test_switch_is_refused(self, cmd, box, cli_env):  # NT-01, NT-02
        (box / "Thumbs.db").write_text("j")
        args = cmd + ([str(box)] if cmd[1] == "junk" else [])
        before = snapshot(box)
        r = cli_env(*args, "--apply", "--no-trash")
        assert r.exit_code != 0
        assert "permanent delete is not available" in (r.output + (r.stderr or "")).lower()
        assert snapshot(box) == before

    @pytest.mark.parametrize("cmd", ["junk", "duplicates"])
    def test_help_does_not_offer_it(self, cmd, cli_env):  # NT-04
        out = cli_env("cleanup", cmd, "--help").output.lower()
        assert "permadelete" not in out and "no-trash" not in out


@pytest.fixture
def cli_env(tmp_path):
    from typer.testing import CliRunner
    from curator.cli.main import app
    db = tmp_path / "c.db"
    return lambda *a: CliRunner().invoke(app, ["--db", str(db), *a])


# ----------------------------------------------------------- local files (LS)

class TestLocalSource:
    @pytest.mark.parametrize("to_trash", [True, False])
    def test_no_direct_delete(self, to_trash, box, monkeypatch):  # LS-01, LS-02, LS-04
        monkeypatch.setitem(sys.modules, "send2trash", None)
        f = box / "a.txt"; f.write_text("x")
        got = local_plugin(None).curator_source_delete("local", str(f), to_trash)
        assert f.exists()
        assert got is False

    def test_delete_goes_through_the_door(self, box, door, holding):  # LS-03
        f = box / "a.txt"; f.write_text("x")
        assert local_plugin(door).curator_source_delete("local", str(f), True) is True
        assert not f.exists() and len(ledger(holding)) == 1

    def test_door_failure_is_reported(self, box, broken_door):
        f = box / "a.txt"; f.write_text("x")
        assert local_plugin(broken_door).curator_source_delete("local", str(f), True) is False
        assert f.exists()

    def test_move_never_replaces(self, box):  # LS-05, R-06
        a, b = box / "a", box / "b"; a.write_text("A"); b.write_text("B")
        with pytest.raises(FileExistsError):
            local_plugin(None).curator_source_move("local", str(a), str(b))
        assert (a.read_text(), b.read_text()) == ("A", "B")

    @pytest.mark.parametrize("overwrite", [False, True])
    def test_rename_never_replaces(self, overwrite, box):  # LS-05
        a, b = box / "a", box / "b"; a.write_text("A"); b.write_text("B")
        with pytest.raises(FileExistsError):
            local_plugin(None).curator_source_rename("local", str(a), "b", overwrite=overwrite)
        assert (a.read_text(), b.read_text()) == ("A", "B")

    @pytest.mark.parametrize("overwrite", [False, True])
    def test_write_never_replaces(self, overwrite, box):  # LS-06
        b = box / "b"; b.write_text("B")
        with pytest.raises(FileExistsError):
            local_plugin(None).curator_source_write(
                "local", str(box), "b", b"new", overwrite=overwrite)
        assert snapshot(box) == {"b": sha(b)} and b.read_text() == "B"

    def test_new_file_and_rename_still_work(self, box):
        p = local_plugin(None)
        p.curator_source_write("local", str(box), "n", b"new")
        p.curator_source_rename("local", str(box / "n"), "m")
        p.curator_source_move("local", str(box / "m"), str(box / "sub" / "k"))
        assert (box / "sub/k").read_bytes() == b"new"
        assert list(snapshot(box)) == ["sub", "sub/k"]


# --------------------------------------------------------------- moves (MG)

class TestMigration:
    @pytest.fixture
    def pair(self, box):
        s = box / "from"; d = box / "to"; s.mkdir(); d.mkdir()
        f = s / "a.txt"; f.write_text("payload")
        return f, d / "a.txt"

    def test_move_holds_the_source(self, pair, door, holding, private_trash):  # MG-07
        src, dst = pair; repo = StubFileRepository()
        mv = run_move(migration(door, repo), repo, src, dst)
        assert mv.outcome == MigrationOutcome.MOVED
        assert dst.read_text() == "payload" and not src.exists()
        assert len(ledger(holding)) == 1 and not private_trash.exists()

    def test_source_kept_when_the_door_fails(self, pair, broken_door):
        src, dst = pair; repo = StubFileRepository()
        mv = run_move(migration(broken_door, repo), repo, src, dst)
        assert src.exists() and dst.exists() and "exit 4" in mv.error

    def test_file_that_appears_late_is_not_overwritten(self, pair, door, monkeypatch):  # MG-04
        src, dst = pair; repo = StubFileRepository()
        real = shutil.copy2
        def late(s, d, **k):
            if not dst.exists():
                dst.write_text("someone else's file")
            return real(s, d, **k)
        monkeypatch.setattr("curator.services.migration.shutil.copy2", late)
        mv = run_move(migration(door, repo), repo, src, dst)
        assert dst.read_text() == "someone else's file"
        assert src.read_text() == "payload"
        assert mv.outcome == MigrationOutcome.SKIPPED_COLLISION

    def test_failed_copy_leaves_other_files_alone(self, pair, door, monkeypatch):  # MG-03
        src, dst = pair; repo = StubFileRepository()
        def fail(s, d, **k):
            dst.write_text("someone else's file")
            raise OSError(errno.EIO, "disk error")
        monkeypatch.setattr("curator.services.migration.shutil.copy2", fail)
        mv = run_move(migration(door, repo), repo, src, dst)
        assert dst.read_text() == "someone else's file" and src.exists()
        assert mv.outcome == MigrationOutcome.FAILED
        assert list(snapshot(dst.parent)) == ["a.txt"]

    def test_bad_copy_is_caught_by_sha256(self, pair, door, monkeypatch):  # MG-02, MG-09
        src, dst = pair; repo = StubFileRepository()
        def corrupt(s, d, **k):
            Path(d).write_text("payloaX")
        monkeypatch.setattr("curator.services.migration.shutil.copy2", corrupt)
        monkeypatch.setattr("curator.services.migration._xxhash3_128_of_file", lambda p: "same")
        mv = run_move(migration(door, repo), repo, src, dst)
        assert mv.outcome == MigrationOutcome.HASH_MISMATCH
        assert src.read_text() == "payload" and snapshot(dst.parent) == {}

    def test_overwrite_with_backup_is_off(self, pair, door):  # MG-06
        src, dst = pair; dst.write_text("original"); repo = StubFileRepository()
        mv = run_move(migration(door, repo), repo, src, dst, on_conflict="overwrite-with-backup")
        assert mv.outcome == MigrationOutcome.SKIPPED_COLLISION
        assert snapshot(dst.parent) == {"a.txt": sha(dst)} and dst.read_text() == "original"
        assert src.exists()

    def test_persistent_overwrite_with_backup_is_off(self, pair, door):  # MG-06
        src, dst = pair; dst.write_text("original")
        svc = migration(door); svc.set_on_conflict_mode("overwrite-with-backup")
        prog = SimpleNamespace(src_path=str(src), dst_path=str(dst), size=1,
                               job_id="j", curator_id="c")
        short, override, new, _err = svc._resolve_collision_for_progress(prog, dst)
        assert (short, override, new) == (True, None, None)
        assert snapshot(dst.parent) == {"a.txt": sha(dst)}

    def test_metadata_strip_makes_a_new_file(self, box, door):  # MG-05
        from curator.services.metadata_stripper import MetadataStripper
        f = box / "note.txt"; f.write_text("body"); h = sha(f)
        svc = migration(door, metadata_stripper=MetadataStripper())
        svc._auto_strip_metadata(make_move(dst_path=str(f)))
        assert sha(f) == h
        assert snapshot(box) == {"note.txt": h, "note.stripped.txt": h}

    @pytest.mark.parametrize("fail", ["unreadable", "mismatch"])
    def test_failed_cross_source_check_uses_the_door(self, fail, box, door, holding, monkeypatch):  # MG-01
        """The unverified copy this run made is held, never erased."""
        import pluggy
        from curator.plugins import hookspecs
        src = box / "a.txt"; src.write_text("payload"); (box / "out").mkdir()
        pm = pluggy.PluginManager("curator"); pm.add_hookspecs(hookspecs)
        pm.register(local_plugin(door))
        svc = migration(door, pm=pm)
        real = svc._read_bytes_via_hook
        def reread(sid, fid):
            if sid == "local:b":
                return None if fail == "unreadable" else b"garbled"
            return real(sid, fid)
        monkeypatch.setattr(svc, "_read_bytes_via_hook", reread)
        args = dict(src_source_id="local:a", src_file_id=str(src), src_xxhash=None,
                    dst_source_id="local:b", dst_path=str(box / "out/a.txt"), verify_hash=True)
        if fail == "unreadable":
            with pytest.raises(RuntimeError):
                svc._cross_source_transfer(**args)
        else:
            assert svc._cross_source_transfer(**args)[0] == MigrationOutcome.HASH_MISMATCH
        assert src.read_text() == "payload"
        assert held(holding, "box/out/a.txt").read_text() == "payload"


# ------------------------------------------------- restore, export, staging

class TestNoOverwrite:
    def test_restore_never_replaces(self, box):  # TR-01
        from curator.services.trash import TrashService
        held, target = box / "held", box / "target"
        held.write_text("old"); target.write_text("current")
        svc = build(TrashService, None, None, None, None, None)
        with pytest.raises(Exception):
            svc._restore_from_os_trash(str(held), str(target))
        assert (held.read_text(), target.read_text()) == ("old", "current")

    @pytest.mark.parametrize("name", ["a.bin", "a.png", "a.pdf", "a.docx"])
    def test_export_never_replaces(self, name, box):  # OW-01, OW-02, OW-03
        from curator.services.metadata_stripper import MetadataStripper, StripOutcome
        src, dst = box / name, box / ("out_" + name)
        if name.endswith("png"):
            from PIL import Image; Image.new("RGB", (2, 2)).save(src)
        elif name.endswith("pdf"):
            from pypdf import PdfWriter
            w = PdfWriter(); w.add_blank_page(10, 10); w.write(str(src))
        elif name.endswith("docx"):
            import zipfile
            with zipfile.ZipFile(src, "w") as z: z.writestr("word/document.xml", "<x/>")
        else:
            src.write_text("x")
        ok = MetadataStripper().strip_file(src, box / ("new_" + name))
        assert ok.outcome != StripOutcome.FAILED and Path(ok.destination).stat().st_size
        dst.write_text("existing")
        r = MetadataStripper().strip_file(src, dst)
        assert dst.read_text() == "existing" and r.outcome == StripOutcome.FAILED

    def test_audit_export_never_replaces(self, box, cli_env):  # OW-04
        out = box / "audit.jsonl"; out.write_text("existing")
        r = cli_env("audit-export", "--to", str(out))
        assert out.read_text() == "existing" and r.exit_code != 0

    @pytest.mark.parametrize("step", ["stage", "revert"])
    def test_staging_never_replaces_a_late_file(self, step, box, monkeypatch):  # OW-05
        """The target appears after the first check and before the move."""
        from curator.services import organize
        a, b = box / "from" / "a", box / "to" / "a"
        a.parent.mkdir(); a.write_text("A")
        real = Path.mkdir
        def late(self, *args, **kw):
            real(self, *args, **kw)
            if self == b.parent:
                b.write_text("late")
        svc = organize.OrganizeService(StubFileRepository(), StubSafetyService())
        if step == "stage":
            ent = make_file_entity(source_path=str(a))
            safe = SimpleNamespace(
                files=[ent], proposals={str(ent.curator_id): str(box / "t" / "to" / "a")})
            plan = SimpleNamespace(safe=safe, target_root=str(box / "t"))
            monkeypatch.setattr(Path, "mkdir", late)
            svc.stage(plan, stage_root=box)
        else:
            import json
            (a.parent / organize.STAGE_MANIFEST_NAME).write_text(json.dumps(
                [{"curator_id": str(make_file_entity().curator_id),
                  "original": str(b), "staged": str(a)}]))
            monkeypatch.setattr(Path, "mkdir", late)
            svc.revert_stage(a.parent)
        assert (a.read_text(), b.read_text()) == ("A", "late")

    def test_unreadable_staging_list_is_kept(self, box):
        """The only record of where files came from is never written over."""
        from curator.services import organize
        rec = box / organize.STAGE_MANIFEST_NAME
        rec.write_text("{half a rec")
        svc = organize.OrganizeService(StubFileRepository(), StubSafetyService())
        svc._write_manifest(box, SimpleNamespace(moves=[], started_at=NOW))
        assert "{half a rec" in [p.read_text() for p in box.iterdir()]


# ------------------------------------------------------------ source scans

REMOVAL = re.compile(
    r"\bos\.(remove|unlink|rmdir|removedirs)\(|\brmtree\(|\.unlink\(|\.rmdir\(|send2trash\(|"
    r"\bos\.replace\(|\bshutil\.move\(|SHFileOperation|IFileOperation")

# The only files allowed to remove anything, and why.
REGISTRY = {
    "services/scratch.py": "temporary files this run created itself",
}


def code_lines(path: Path):
    """Lines with strings and comments blanked, so prose never counts."""
    import io, tokenize
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for t in tokenize.generate_tokens(io.StringIO(text).readline):
        if t.type in (tokenize.STRING, tokenize.COMMENT) or t.type in (
                getattr(tokenize, "FSTRING_MIDDLE", -1),):
            (r1, c1), (r2, c2) = t.start, t.end
            for r in range(r1, r2 + 1):
                ln = lines[r - 1]
                a = c1 if r == r1 else 0
                b = c2 if r == r2 else len(ln)
                lines[r - 1] = ln[:a] + " " * (b - a) + ln[b:]
    return enumerate(lines, 1)


def test_removal_calls_only_in_the_registry():  # R-01, OW-06
    hits = []
    for f in SRC.rglob("*.py"):
        rel = f.relative_to(SRC).as_posix()
        if rel in REGISTRY:
            continue
        hits += [f"{rel}:{n} {ln.strip()}" for n, ln in code_lines(f) if REMOVAL.search(ln)]
    assert hits == []


def test_scan_can_see_a_removal(tmp_path):
    """Control: the scan is not blind."""
    f = tmp_path / "x.py"; f.write_text("import os\n# os.remove(a)\nos.remove(a)\n")
    assert [n for n, ln in code_lines(f) if REMOVAL.search(ln)] == [3]


# ------------------------------------------------------ switched-off features

class TestSwitchedOff:
    @pytest.mark.parametrize("args", [[], ["--http"], ["--http", "--no-auth"]])
    def test_claude_connection_refuses_to_start(self, args, monkeypatch, capsys):  # MCP-01, MCP-04
        from curator.mcp import server
        started = []
        monkeypatch.setattr(server, "create_server", lambda *_a: SimpleNamespace(
            run=lambda **k: started.append(k), streamable_http_app=lambda: None))
        monkeypatch.setattr("curator.cli.runtime.build_runtime",
                            lambda **k: SimpleNamespace(audit=None))
        code = server.main(args)
        assert started == [] and code != 0
        assert "off in this build" in capsys.readouterr().err

    def test_drive_is_unreachable(self, monkeypatch):  # GD-01, N-02
        from curator.plugins.core import gdrive_source
        calls = []
        class Client:
            def CreateFile(self, meta):
                calls.append(meta)
                return SimpleNamespace(Trash=lambda: calls.append("t"), Delete=lambda: calls.append("d"))
        p = gdrive_source.Plugin()
        p._client_cache["gdrive:x"] = Client()
        for to_trash in (True, False):
            assert not p.curator_source_delete("gdrive:x", "id", to_trash)
        with pytest.raises(Exception, match="off in this build"):
            gdrive_source._build_drive_client({"client_secrets_path": "a", "credentials_path": "b"})
        assert calls == []

    def test_music_lookup_never_calls_out(self, monkeypatch):  # N-01
        import types
        from curator.services.musicbrainz import MusicBrainzClient
        calls = []
        fake = types.ModuleType("musicbrainzngs")
        fake.set_useragent = lambda *a, **k: None
        fake.search_recordings = lambda **k: calls.append(k) or {"recording-list": []}
        monkeypatch.setitem(sys.modules, "musicbrainzngs", fake)
        assert MusicBrainzClient().lookup_recording(artist="A", title="T") is None
        assert calls == []

    def test_no_setting_turns_them_on(self, monkeypatch):  # N-02, F-02 pattern
        from curator import build_policy
        for k in ("NETWORK_FEATURES", "CLAUDE_CONNECTION"):
            for name in (k, "CURATOR_" + k):
                monkeypatch.setenv(name, "1")
        import importlib
        importlib.reload(build_policy)
        assert build_policy.NETWORK_FEATURES is False
        assert build_policy.CLAUDE_CONNECTION is False
