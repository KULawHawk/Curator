"""A copy or a fingerprint made from part of a file is never accepted.

One source reads fine; the other can be told to hand back short pieces, stop
early or fail, the way a bad cable or a flaky drive does.
"""
from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import pytest

from curator.services import problems
from curator.services.migration import MigrationOutcome
from tests.acceptance.conftest import held

DATA = os.urandom(204_800)


class Flaky:
    """Wraps a real source plugin. ``plan[file name]`` maps a read's offset to
    a function that spoils its bytes."""

    def __init__(self, inner):
        self.inner, self.plan, self.sizes = inner, {}, {}

    def curator_source_read_bytes(self, source_id, file_id, offset, length):
        got = self.inner.curator_source_read_bytes(
            source_id=source_id, file_id=file_id, offset=offset, length=length)
        spoil = self.plan.get((source_id, offset))
        return spoil(got) if spoil else got

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.fixture
def transfer(box, door):
    from curator.plugins.core.local_source import Plugin
    from tests.unit.test_migration_cross_source import StubMigrationPluginManager
    from tests.unit.test_migration_plan_apply import (
        StubFileRepository, make_file_entity, make_move, make_service,
    )

    plugin = Plugin()
    plugin.set_retire(door)
    flaky = Flaky(plugin)
    pm = StubMigrationPluginManager()
    for hook in ("read_bytes", "write", "delete", "stat"):
        name = f"curator_source_{hook}"
        pm.set_hook(name, lambda _n=name, **kw: [getattr(flaky, _n)(**kw)])
    pm.set_hook("curator_source_write_post", lambda **_: [None])
    src, dst = box / "in" / "a.bin", box / "out" / "a.bin"
    src.parent.mkdir()
    dst.parent.mkdir()
    src.write_bytes(DATA)

    def go(verify=True, indexed=None):
        problems.reset()
        entity = make_file_entity(source_id="local:a", source_path=str(src))
        service = make_service(file_repo=StubFileRepository([entity]))
        service.pm = pm
        move = make_move(src_path=str(src), dst_path=str(dst))
        move.curator_id, move.src_xxhash = entity.curator_id, indexed
        service._execute_one_cross_source(
            move, verify_hash=verify, src_source_id="local:a", dst_source_id="local:b")
        return move
    return SimpleNamespace(go=go, plan=flaky.plan, pm=pm, src=src, dst=dst)


@pytest.mark.parametrize("verify", [True, False])
@pytest.mark.parametrize("where", ["local:a", "local:b"])
def test_a_short_piece_is_not_the_end(where, verify, transfer):  # B1
    transfer.plan[(where, 65_536)] = lambda b: b[:10]
    move = transfer.go(verify)
    assert move.outcome == MigrationOutcome.MOVED, move.error
    assert transfer.dst.read_bytes() == DATA


@pytest.mark.parametrize("verify", [True, False])
def test_a_source_that_ends_early_is_not_copied(verify, transfer):  # B1
    transfer.plan[("local:a", 131_072)] = lambda _b: b""
    move = transfer.go(verify)
    assert move.outcome == MigrationOutcome.FAILED and "131072 of 204800" in move.error
    assert transfer.src.read_bytes() == DATA and not transfer.dst.exists()


def fail(_b):
    raise PermissionError(13, "gone")


@pytest.mark.parametrize("verify", [True, False])
@pytest.mark.parametrize("spoil", [lambda _b: None, lambda _b: b"", fail, lambda b: b[::-1]],
                         ids=["none", "ends early", "error", "changed"])
@pytest.mark.parametrize("offset", [0, 65_536])
def test_an_unchecked_copy_does_not_stay(offset, spoil, verify, transfer, holding):  # B2
    transfer.plan[("local:b", offset)] = spoil
    move = transfer.go(verify)
    assert move.outcome in (MigrationOutcome.FAILED, MigrationOutcome.HASH_MISMATCH)
    assert transfer.src.read_bytes() == DATA
    assert not transfer.dst.exists()
    assert held(holding, "out/a.bin").read_bytes() == DATA

    transfer.plan.clear()
    assert transfer.go().outcome == MigrationOutcome.MOVED  # not "skipped"


def test_a_copy_refused_by_a_safety_plugin_does_not_stay(transfer):  # B2
    transfer.pm.set_hook("curator_source_write_post", lambda **_: fail(b""))
    assert transfer.go().outcome == MigrationOutcome.FAILED
    assert transfer.src.exists() and not transfer.dst.exists()


@pytest.mark.parametrize("answer", [lambda **_: [False], lambda **_: fail(b"")])
def test_an_unchecked_copy_that_cannot_be_held_is_reported(answer, transfer):
    transfer.plan[("local:b", 0)] = fail
    transfer.pm.set_hook("curator_source_delete", answer)
    move = transfer.go()
    assert move.outcome == MigrationOutcome.FAILED and transfer.dst.exists()
    assert "an unchecked copy is still at the destination" in problems.found()


def test_a_source_that_does_not_know_the_size_is_refused(transfer):
    transfer.pm.set_hook("curator_source_stat", lambda **_: [None])
    move = transfer.go()
    assert move.outcome == MigrationOutcome.FAILED and "size" in move.error
    assert transfer.src.exists() and not transfer.dst.exists()


@pytest.mark.parametrize("cut, hashed", [(lambda b: b[:10], True), (lambda _b: b"", False)],
                         ids=["short piece", "ends early"])
def test_a_fingerprint_covers_the_whole_file(
    cut, hashed, box, services, repos, local_source, monkeypatch,
):
    from curator.services.hash_pipeline import HashPipeline
    f = box / "a.bin"
    f.write_bytes(DATA)
    pipeline = next(v for v in vars(services.scan).values() if isinstance(v, HashPipeline))
    real = pipeline.pm.hook

    class Hook:
        def curator_source_read_bytes(self, **kw):
            got = real.curator_source_read_bytes(**kw)
            if kw["offset"] == 65_536:
                got = [cut(g) for g in got if g is not None]
            return got

        def __getattr__(self, name):
            return getattr(real, name)
    monkeypatch.setattr(pipeline, "pm", SimpleNamespace(hook=Hook()))
    report = services.scan.scan(source_id="local", root=str(box))
    stored = repos.files.find_by_path("local", str(f)).sha256
    if hashed:
        assert stored == hashlib.sha256(DATA).hexdigest() and report.errors == 0
    else:
        assert stored is None and report.errors == 1


def test_a_source_that_never_ends_is_stopped(transfer):
    """One that ignores ``offset`` would be read until memory runs out."""
    reads = []

    def same_again(offset, length, **_):
        reads.append(offset)
        assert len(reads) < 50, "still reading"
        return [b"x" * length]
    transfer.pm.set_hook("curator_source_read_bytes", same_again)
    move = transfer.go()
    assert move.outcome == MigrationOutcome.FAILED and "of 204800" in move.error
    assert transfer.src.exists() and not transfer.dst.exists()


@pytest.mark.parametrize("error", ["PermissionError", "GuardError"])
def test_the_real_reason_reaches_the_caller(error, transfer):
    from curator.services.guard import GuardError
    kind = {"PermissionError": PermissionError, "GuardError": GuardError}[error]

    def refuse(**_):
        raise kind("the real reason")
    transfer.pm.set_hook("curator_source_read_bytes", refuse)
    move = transfer.go()
    assert move.outcome == MigrationOutcome.FAILED and "the real reason" in move.error


def test_a_copy_that_does_not_match_the_index_is_refused(transfer):
    """The source changed since the scan; the index still has the old xxhash."""
    move = transfer.go(indexed="0" * 32)
    assert move.outcome == MigrationOutcome.HASH_MISMATCH
    assert transfer.src.exists() and not transfer.dst.exists()


def test_a_file_that_grew_gets_no_fingerprint(box, services, repos, local_source):
    from curator.services.hash_pipeline import HashPipeline
    f = box / "log.txt"
    f.write_text("one line")
    services.scan.scan(source_id="local", root=str(box))
    entity = repos.files.find_by_path("local", str(f))
    entity.size, entity.sha256 = entity.size - 3, None
    pipeline = next(v for v in vars(services.scan).values() if isinstance(v, HashPipeline))
    _files, stats = pipeline.process([entity])
    assert stats.errors == 1 and entity.sha256 is None


# ---- the same through the real command ----

FLAGS = [(), ("--workers", "2"), ("--keep-source",)]


@pytest.fixture
def command(box, tmp_path, working_door, monkeypatch):
    """``command(source, spoil, *flags)`` moves box/in/a.bin to box/out."""
    from typer.testing import CliRunner

    from curator.cli.main import app
    from curator.services.migration import MigrationService
    (box / "in").mkdir()
    (box / "out").mkdir()
    (box / "in" / "a.bin").write_bytes(DATA)

    def run(*args):
        r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *map(str, args)])
        r.all = r.output + (r.stderr or "")
        return r
    assert run("scan", "local", box / "in").exit_code == 0
    assert run("sources", "add", "local:out", "--type", "local").exit_code == 0
    real = MigrationService._hook_first_result
    plan = {}

    def hook(self, hook_name, /, **kw):
        got = real(self, hook_name, **kw)
        spoil = plan.get((hook_name, kw.get("source_id"), kw.get("offset")))
        return spoil(got) if spoil else got
    monkeypatch.setattr(MigrationService, "_hook_first_result", hook)

    def go(*flags):
        return run("migrate", "local", box / "in", box / "out",
                   "--dst-source-id", "local:out", "--apply", *flags)
    go.plan, go.src, go.dst = plan, box / "in" / "a.bin", box / "out" / "a.bin"
    return go


@pytest.mark.parametrize("flags", FLAGS)
def test_command_copies_the_whole_file(flags, command):  # B1
    command.plan["curator_source_read_bytes", "local", 65_536] = lambda b: b[:10]
    r = command(*flags)
    assert r.exit_code == 0, r.all
    assert command.dst.read_bytes() == DATA


@pytest.mark.parametrize("flags", FLAGS)
def test_command_leaves_no_unchecked_copy(flags, command):  # B2
    command.plan["curator_source_read_bytes", "local:out", 65_536] = lambda _b: None
    r = command(*flags)
    assert r.exit_code == 1 and "INCOMPLETE" in r.all
    assert command.src.read_bytes() == DATA and not command.dst.exists()
    command.plan.clear()
    again = command(*flags)
    assert again.exit_code == 0 and "SKIPPED: 0" in again.all, again.all
    assert command.dst.read_bytes() == DATA


@pytest.mark.parametrize("flags", FLAGS[:2])
def test_command_reports_an_original_that_was_not_held(flags, command):
    command.plan["curator_source_delete", "local", None] = lambda _r: False
    r = command(*flags)
    assert r.exit_code == 1 and problems.NOT_HELD in r.all
