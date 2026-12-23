"""Only approved folders are listed, and only approved files are opened."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from curator.cli.main import app
from curator.services import guard
from curator.services.guard import GuardedPathError, GuardError


@pytest.fixture
def world(tmp_path, monkeypatch):
    """``world.approve([...], opening=[...])`` then ``world.run(...)``."""
    class World:
        root = tmp_path

        def approve(self, listing, opening=None):
            for env, places in ((guard.ROOTS_ENV, listing),
                                (guard.HASH_ROOTS_ENV, listing if opening is None else opening)):
                f = tmp_path / f"{env}.txt"
                f.write_text("\n".join(str(p) for p in places) + "\n", encoding="utf-8")
                monkeypatch.setenv(env, str(f))
            guard.set_up()

        def run(self, *args):
            return CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *map(str, args)])

        def indexed(self):
            from curator.cli.runtime import build_runtime
            from curator.storage.queries import FileQuery
            files = build_runtime(db_path_override=tmp_path / "c.db").file_repo.query(FileQuery())
            return {Path(f.source_path).name: f.sha256 for f in files}

    return World()


def fill(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for n in names:
        (folder / n).write_text(n)
    return folder


def said(result):
    return result.output + (result.stderr or "")


def test_too_broad_or_unclear_lines_are_refused(world, tmp_path, monkeypatch):  # H-03
    home = fill(tmp_path / "people" / "me")
    monkeypatch.setattr(Path, "home", lambda: home)
    drive = Path(tmp_path.anchor)
    outer, inner = fill(tmp_path / "outer", "x.txt"), fill(tmp_path / "outer" / "inner", "y.txt")
    guarded = fill(tmp_path / "zzquokkaguardzz", "z.txt")
    good = fill(tmp_path / "good", "ok.txt")
    world.approve([drive, home, home.parent, outer, inner, guarded, "rel/ative",
                   tmp_path / "gone", good])
    why = guard.current().roots.refused
    assert why == (
        "line 1: a whole drive",
        "line 2: the user's home folder or a folder above it",
        "line 3: the user's home folder or a folder above it",
        "line 4: overlaps line 5",
        "line 5: overlaps line 4",
        "line 6: guarded (t001)",
        "line 7: not a full path",
        "line 8: does not exist",
    )
    for place in (drive, home, home.parent, outer, inner, guarded, tmp_path):
        # Ask first: if this ever breaks, stop here and do not scan a drive.
        assert guard.current().blocks(place), place
        r = world.run("scan", "local", place)
        assert r.exit_code == 3, said(r)
    assert world.run("scan", "local", good).exit_code == 0
    assert set(world.indexed()) == {"ok.txt"}
    shown = world.run("doctor").output
    assert "line 6: guarded (t001)" in shown and "1 approved" in shown
    assert "quokka" not in shown and str(good) not in shown


def test_exact_files_only(world, tmp_path):  # H-04
    d = fill(tmp_path / "d", "1.txt", "2.txt", "3.txt", "4.txt", "zzquokkaguardzz.txt", "other.txt")
    five = [d / n for n in ("1.txt", "2.txt", "3.txt", "4.txt", "zzquokkaguardzz.txt")]
    world.approve(five)
    codes = [world.run("scan", "local", f).exit_code for f in five]
    assert codes == [0, 0, 0, 0, 3]
    assert world.run("scan", "local", d).exit_code == 3
    assert world.run("scan", "local", d / "other.txt").exit_code == 3
    assert set(world.indexed()) == {"1.txt", "2.txt", "3.txt", "4.txt"}


def test_names_only_folders_are_listed_but_not_opened(world, tmp_path):
    a, b = fill(tmp_path / "a", "names.txt"), fill(tmp_path / "b", "open.txt")
    world.approve([a, b], opening=[b])
    r = world.run("scan", "local", a)
    assert r.exit_code == 0 and guard.NAMES_ONLY in r.output
    world.run("scan", "local", b)
    got = world.indexed()
    assert got["names.txt"] is None and got["open.txt"]


def test_nothing_is_approved_by_default(world, tmp_path, monkeypatch):
    d = fill(tmp_path / "d", "a.txt")
    monkeypatch.delenv(guard.ROOTS_ENV)
    monkeypatch.delenv(guard.HASH_ROOTS_ENV)
    r = world.run("scan", "local", d)
    assert r.exit_code == 3 and guard.NOT_APPROVED in said(r)
    assert str(d) not in said(r)


def test_command_options_work_too(world, tmp_path, monkeypatch):
    d = fill(tmp_path / "d", "a.txt")
    world.approve([d])
    listing = os.environ[guard.ROOTS_ENV]
    monkeypatch.delenv(guard.ROOTS_ENV)
    monkeypatch.delenv(guard.HASH_ROOTS_ENV)
    r = world.run("--roots-file", listing, "--hash-roots-file", listing, "scan", "local", d)
    assert r.exit_code == 0 and world.indexed()["a.txt"]


def test_a_link_does_not_lead_outside(world, tmp_path):
    inside, outside = fill(tmp_path / "in", "a.txt"), fill(tmp_path / "out", "b.txt")
    try:
        (inside / "way out").symlink_to(outside, target_is_directory=True)
        (inside / "b link.txt").symlink_to(outside / "b.txt")
    except OSError:
        pytest.skip("INCOMPLETE: this account cannot make symbolic links")
    world.approve([inside])
    world.run("scan", "local", inside)
    assert set(world.indexed()) == {"a.txt"}


def test_nothing_is_written_or_removed_outside(world, tmp_path, door):
    from curator.services.organize import _move_file
    from curator.services.retire import RetireError
    inside, outside = fill(tmp_path / "in", "a.txt"), fill(tmp_path / "out", "b.txt")
    world.approve([inside])
    with pytest.raises(GuardedPathError):
        _move_file(inside / "a.txt", outside / "a.txt")
    with pytest.raises(RetireError, match="not in an approved folder"):
        door.retire(outside / "b.txt", why="t", cost="t")
    assert (inside / "a.txt").exists() and (outside / "b.txt").exists()


def test_blank_lines_are_skipped_and_still_counted(world, tmp_path):
    good = fill(tmp_path / "good", "a.txt")
    world.approve(["", good, "", tmp_path / "gone"])
    roots = guard.current().roots
    assert len(roots) == 1
    assert roots.refused == ("line 4: does not exist",)


@pytest.mark.parametrize("how", ["missing", "not text"])
def test_a_list_that_cannot_be_read_stops_everything(how, world, tmp_path, monkeypatch):
    f = tmp_path / "list.txt"
    if how == "not text":
        f.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setenv(guard.ROOTS_ENV, str(f))
    guard.set_up()
    with pytest.raises(GuardError, match="Nothing was read"):
        guard.current()


@pytest.mark.parametrize("written, means", [
    ("\\\\?\\C:\\a\\b", "C:\\a\\b"),
    ("\\\\.\\C:\\a", "C:\\a"),
    ("\\\\?\\UNC\\server\\share\\a", "\\\\server\\share\\a"),
    ("C:\\a", "C:\\a"),
    ("/a/b", "/a/b"),
])
def test_long_path_spelling_is_the_same_place(written, means):
    from curator.services.approved import plain
    assert plain(written) == means


@pytest.mark.parametrize("line", ["\\\\server\\share\\a", "\\\\?\\UNC\\server\\share\\a",
                                  "\\\\?\\Volume{0}\\a"])
def test_network_places_are_refused(line):
    from curator.services.approved import Approved
    assert Approved.parse(line, lambda _p: None).refused == ("line 1: a network path",)


windows = pytest.mark.skipif(os.name != "nt", reason="only Windows has this spelling")


@windows
def test_a_protected_folder_is_protected_however_it_is_written(world, tmp_path):
    kept = guard.current().protected[0]
    for spelling in ("\\\\?\\" + kept, kept.upper(), kept.replace("\\", "/")):
        assert guard.current().guarded(spelling) == guard.PROTECTED, spelling
    d = fill(tmp_path / "d", "a.txt")
    world.approve([d])
    assert guard.current().blocks("\\\\?\\" + str(d / "a.txt")) is None


@windows
def test_a_folder_that_appears_while_a_path_is_resolved(world, tmp_path, monkeypatch):
    """What Python answers when another worker makes the folder at that moment."""
    d = fill(tmp_path / "d", "a.txt")
    world.approve([d])
    real = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda p, **k: "\\\\?\\" + real(p, **k))
    assert guard.current().blocks(d / "new" / "x.txt") is None


@windows
def test_a_system_folder_is_one_however_it_is_written():
    from curator.services.safety import SafetyLevel, SafetyService
    folder = os.environ["SystemRoot"]
    for spelling in (folder, "\\\\?\\" + folder):
        report = SafetyService().check_path(spelling + "\\win.ini")
        assert report.level == SafetyLevel.REFUSE, spelling


@windows
def test_the_holding_folder_is_known_however_it_is_written(world, tmp_path, holding, door):
    from curator.services.retire import RetireError
    f = holding / "a.txt"
    f.write_text("a")
    world.approve([holding])
    with pytest.raises(RetireError, match="holding folder"):
        door.retire("\\\\?\\" + str(f), why="t", cost="t")
