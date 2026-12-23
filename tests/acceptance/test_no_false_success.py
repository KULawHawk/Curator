"""E-01: a step that cannot finish says so and the command does not exit 0.

One forced error at a time, through the real commands. Every test names the
step that breaks; none of them may end in exit code 0 or a success line.
"""
from __future__ import annotations

import builtins
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from curator.cli.main import app
from curator.storage.repositories import AuditRepository, FileRepository


@pytest.fixture
def run(tmp_path):
    def go(*args):
        r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *map(str, args)])
        r.all = r.output + (r.stderr or "")
        return r
    return go


@pytest.fixture
def tree(box):
    for n in ("one.txt", "two.txt"):
        (box / n).write_text("same words")
    (box / "sub").mkdir()
    (box / "sub" / "three.txt").write_text("other words")
    return box


def broken(*_a, **_k):
    raise RuntimeError("forced")


def not_success(r):
    assert r.exit_code != 2, r.all  # a typing mistake in the test itself
    assert r.exit_code not in (0, None), f'exit {r.exit_code}: {r.all}'
    assert "INCOMPLETE" in r.all or "FAIL" in r.all, r.all
    for claim in ("No duplicates found", "Nothing to clean up", "Nothing to do",
                  "No files indexed", "Migration applied"):
        assert claim not in r.all


def test_everything_works_without_a_forced_error(run, tree, working_door):
    """The control: the same commands do exit 0."""
    for args in (
        ("scan", "local", tree),
        ("cleanup", "duplicates"),
        ("cleanup", "empty-dirs", tree),
        ("organize", "local"),
        ("migrate", "local", tree / "sub", tree.parent / "new", "--apply"),
        ("cleanup", "duplicates", "--apply"),
    ):
        r = run(*args)
        assert r.exit_code == 0, (args, r.all)
        assert "INCOMPLETE" not in r.all


@pytest.fixture
def locked_folder(tree, monkeypatch):
    """The system refuses to list ``sub`` (tests may run as administrator)."""
    real = os.scandir

    def scandir(path="."):
        if Path(os.fsdecode(path)).name == "sub":
            raise PermissionError(13, "denied", str(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)


@pytest.mark.parametrize("command", [
    ("scan", "local"), ("cleanup", "junk"), ("cleanup", "empty-dirs"),
    ("cleanup", "broken-symlinks"),
])
def test_a_folder_that_cannot_be_listed(command, run, tree, locked_folder):
    not_success(run(*command, tree))


def test_a_file_whose_details_cannot_be_read(run, tree, monkeypatch):
    real = Path.stat

    def stat(self, **kw):
        if self.name == "three.txt":
            raise PermissionError(13, "denied")
        return real(self, **kw)
    monkeypatch.setattr(Path, "stat", stat)
    not_success(run("scan", "local", tree))


def test_a_file_that_vanished_is_not_an_error(run, tree, monkeypatch):
    real = Path.stat

    def stat(self, **kw):
        if self.name == "three.txt":
            raise FileNotFoundError(2, "gone")
        return real(self, **kw)
    monkeypatch.setattr(Path, "stat", stat)
    assert run("scan", "local", tree).exit_code == 0


def test_a_file_that_cannot_be_hashed(run, tree, monkeypatch):
    real = builtins.open

    def opener(file, *a, **k):
        if str(file).endswith("one.txt"):
            raise PermissionError(13, "denied")
        return real(file, *a, **k)
    monkeypatch.setattr(builtins, "open", opener)
    not_success(run("scan", "local", tree))


@pytest.mark.parametrize("command", [
    ("cleanup", "duplicates"), ("organize", "local"), ("migrate", "local"),
])
def test_an_index_that_cannot_be_read(command, run, tree, monkeypatch):
    run("scan", "local", tree)
    monkeypatch.setattr(FileRepository, "query", broken)
    extra = (tree, tree.parent / "new") if command[0] == "migrate" else ()
    not_success(run(*command, *extra))


@pytest.mark.parametrize("output", [(), ("--json",)])
def test_a_copy_that_fails(output, run, tree, monkeypatch, working_door):
    run("scan", "local", tree)
    monkeypatch.setattr(shutil, "copyfileobj", broken)
    monkeypatch.setattr(shutil, "copy2", broken)
    r = run(*output, "migrate", "local", tree, tree.parent / "new", "--apply")
    not_success(r)
    if output:
        assert json.loads(r.stdout)["failed"] == 3
    assert (tree / "one.txt").exists()


def test_a_source_that_was_not_held_after_the_copy(run, tree, monkeypatch):
    """No removal tool is set up, so the originals stay where they are."""
    run("scan", "local", tree)
    not_success(run("migrate", "local", tree, tree.parent / "new", "--apply"))
    assert (tree / "one.txt").exists()


def test_a_ledger_line_that_was_not_written(run, tree, monkeypatch, broken_door):
    from curator.services.retire import RetireService
    run("scan", "local", tree)
    monkeypatch.setattr(RetireService, "from_config", classmethod(lambda cls, c: broken_door))
    not_success(run("cleanup", "duplicates", "--apply"))


@pytest.mark.parametrize("what", ["index", "log"])
def test_a_removal_that_was_not_recorded(what, run, tree, monkeypatch, working_door):
    run("scan", "local", tree)
    owner, name = {"index": (FileRepository, "mark_deleted"),
                   "log": (AuditRepository, "insert")}[what]
    monkeypatch.setattr(owner, name, broken)
    r = run("cleanup", "duplicates", "--apply")
    assert len(working_door) == 1
    not_success(r)


def test_an_undo_list_that_was_not_saved(run, tree, monkeypatch):
    from curator.services import organize
    run("scan", "local", tree)

    def full_disk(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(organize, "write_own_record", full_disk)
    not_success(run("organize", "local", "--type", "document",
                    "--target", tree.parent / "lib", "--stage", tree.parent / "stage"))


@pytest.mark.parametrize("hook", ["pre_trash", "pre_restore"])
def test_a_check_that_crashes_has_not_said_yes(hook):
    from types import SimpleNamespace

    from curator.services.trash import TrashService
    service = SimpleNamespace(pm=SimpleNamespace(
        hook=SimpleNamespace(**{f"curator_{hook}": broken})))
    answer = getattr(TrashService, f"_check_{hook}_veto")(service, None, "x")
    assert answer is not None and answer.allow is False


def test_a_system_folder_check_that_crashes_is_not_a_no(monkeypatch):
    from curator.services import safety

    def loop(self, strict=False):
        raise RuntimeError("Symlink loop")
    monkeypatch.setattr(Path, "resolve", loop)
    with pytest.raises(RuntimeError):
        safety._is_under(Path("a"), Path("b"))


def test_something_that_is_not_a_file_is_skipped(run, tree):
    if not hasattr(os, "mkfifo"):
        pytest.skip("this system has no named pipes in folders")
    os.mkfifo(tree / "pipe")
    r = run("scan", "local", tree)
    assert r.exit_code == 0 and "pipe" not in r.all


def test_a_folder_that_vanished_is_not_an_error(run, tree, monkeypatch):
    real = os.scandir

    def scandir(path="."):
        if Path(os.fsdecode(path)).name == "sub":
            raise FileNotFoundError(2, "gone", str(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    assert run("scan", "local", tree).exit_code == 0


def test_a_similarity_fingerprint_that_fails(run, tree, monkeypatch):
    from curator.services import hash_pipeline
    monkeypatch.setattr(hash_pipeline, "_ppdeep_hash", broken)
    not_success(run("scan", "local", tree))


def test_moving_and_undoing_report_what_was_not_recorded(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tests.unit.test_organize_stage import _build_plan_with_one_proposal, _build_service

    from curator.services import organize, problems
    src = tmp_path / "from" / "z.mp3"
    src.parent.mkdir()
    src.write_bytes(b"z")
    plan = _build_plan_with_one_proposal(
        src_file=src, target_root=tmp_path / "lib", proposed_relative="A/z.mp3")
    service = _build_service(audit=SimpleNamespace(log=broken))

    problems.reset()
    assert service.stage(plan, stage_root=tmp_path / "stage").moved_count == 1
    assert problems.NOT_LOGGED in problems.found()

    def full_disk(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(organize, "write_own_record", full_disk)
    problems.reset()
    assert service.revert_stage(tmp_path / "stage").restored_count == 1
    assert set(problems.found()) == {problems.NOT_LOGGED, "the undo list was not saved"}


def test_a_restore_reports_what_did_not_come_back(
    box, services, repos, local_source, monkeypatch, working_door,
):
    from curator.models import BundleEntity, BundleMembership
    from curator.services import problems
    f = box / "a.txt"
    f.write_text("a")
    services.scan.scan(source_id="local", root=str(box))
    entity = repos.files.find_by_path("local", str(f))
    bundle = BundleEntity(bundle_type="manual", name="b")
    repos.bundles.insert(bundle)
    repos.bundles.add_membership(
        BundleMembership(bundle_id=bundle.bundle_id, curator_id=entity.curator_id))
    trash = services.trash
    real = trash.pm.hook

    class Hook:
        curator_post_trash = curator_post_restore = staticmethod(broken)

        def __getattr__(self, name):
            return getattr(real, name)
    monkeypatch.setattr(trash, "pm", type("PM", (), {"hook": Hook()})())
    problems.reset()
    record = trash.send_to_trash(entity.curator_id, reason="t")
    assert set(problems.found()) == {"a follow-up step failed"}

    old = box / "old bin copy"
    old.write_text("a")
    monkeypatch.setattr(
        trash.trash, "get", lambda _id: record.model_copy(update={"os_trash_location": str(old)}))
    monkeypatch.setattr(trash.bundles, "add_membership", broken)
    problems.reset()
    trash.restore(entity.curator_id)
    assert f.exists()
    assert set(problems.found()) == {
        "a follow-up step failed", "a bundle membership was not restored"}


def test_a_bundle_member_that_cannot_be_read_is_not_missing():
    from curator.services import problems
    from tests.unit.test_bundle_service import (
        StubFileRepository, StubPluginManager, make_file_entity, make_service,
    )
    f = make_file_entity()
    pm = StubPluginManager()
    pm.set_source_stat(broken)
    service = make_service(file_repo=StubFileRepository(files=[f]), plugin_manager=pm)
    bundle = service.create_manual(name="b", member_ids=[f.curator_id])
    problems.reset()
    result = service.cross_source_check(bundle.bundle_id)
    assert result["missing"] == [] and result["unreadable"] == [str(f.curator_id)]
    assert problems.DETAILS in problems.found()


def test_only_a_file_that_is_gone_has_no_details(tree, monkeypatch):
    from curator.plugins.core.local_source import Plugin
    assert Plugin().curator_source_stat("local", str(tree / "gone")) is None
    real = Path.stat

    def stat(self, **kw):
        if self.name == "one.txt":
            raise PermissionError(13, "denied")
        return real(self, **kw)
    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(PermissionError):
        Plugin().curator_source_stat("local", str(tree / "one.txt"))


def test_an_unreadable_undo_list_is_reported(tmp_path):
    from curator.services import organize, problems
    from tests.unit.test_organize_stage import _build_plan_with_one_proposal, _build_service
    src, stage = tmp_path / "from" / "z.mp3", tmp_path / "stage"
    src.parent.mkdir()
    src.write_bytes(b"z")
    stage.mkdir()
    (stage / organize.STAGE_MANIFEST_NAME).write_text("{half a rec")
    problems.reset()
    _build_service().stage(_build_plan_with_one_proposal(
        src_file=src, target_root=tmp_path / "lib", proposed_relative="A/z.mp3"), stage_root=stage)
    assert any("undo list was set aside" in p for p in problems.found())


class Program:
    info = {"name": "p", "pid": 1}

    def __init__(self, answer):
        self.answer = answer

    def open_files(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return [SimpleNamespace(path=p) for p in self.answer]


@pytest.mark.parametrize("case", ["not installed", "denied", "odd path", "ended", "found"])
def test_an_open_file_check_that_could_not_look(case, tree, monkeypatch):
    import psutil

    from curator.services import problems, safety
    target = tree / "one.txt"
    programs = {"denied": [Program(psutil.AccessDenied())], "odd path": [Program(["\0"])],
                "ended": [Program(psutil.NoSuchProcess(1))],
                "found": [Program(psutil.AccessDenied()), Program([str(target)])]}
    monkeypatch.setattr(psutil, "process_iter", lambda _a: programs.get(case, []))
    if case == "not installed":
        monkeypatch.setattr(safety, "_psutil_available", lambda: False)
    if case == "odd path":
        real = Path.resolve

        def resolve(self, **kw):
            if "\0" in str(self):
                raise OSError("odd")
            return real(self, **kw)
        monkeypatch.setattr(Path, "resolve", resolve)
    problems.reset()
    assert safety.find_handle_holders(target) == (["p"] if case == "found" else [])
    assert (safety.UNSEEN in problems.found()) == (case not in ("ended", "found"))


def test_plugins_that_do_not_load_are_reported(monkeypatch):
    import pluggy

    from curator.plugins import core, manager
    from curator.services import problems
    problems.reset()
    pm = pluggy.PluginManager("curator")
    monkeypatch.setattr(pm, "register", broken)
    core.register_core_plugins(pm)
    once = sum(problems.found().values())
    assert once > 1
    monkeypatch.setattr(pluggy.PluginManager, "load_setuptools_entrypoints", broken)
    manager._create_plugin_manager()
    assert sum(problems.found().values()) == once + 1


def test_links_that_could_not_be_looked_for(run, tree, monkeypatch):
    real = FileRepository.query

    def query(self, q):
        if q.source_path_starts_with:
            raise RuntimeError("forced")
        return real(self, q)
    monkeypatch.setattr(FileRepository, "query", query)
    not_success(run("scan", "local", tree))


def test_the_window_shows_what_was_not_done(qtbot, monkeypatch):
    from curator.gui import main_window
    from curator.services import problems
    from tests.unit.test_gui_main_window_part3_coverage import make_runtime_stub
    problems.reset()
    window = main_window.CuratorMainWindow(make_runtime_stub())
    qtbot.addWidget(window)
    button = window._problems_button
    assert button.isHidden()
    problems.note("a file was not moved", count=3)
    qtbot.waitUntil(lambda: not button.isHidden(), timeout=3000)
    assert "INCOMPLETE" in button.text() and "3" in button.text()
    shown = []
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *a: shown.append(a[2]))
    button.click()
    assert "a file was not moved (3)" in shown[0]
    assert button.isHidden() and problems.found() == {}
