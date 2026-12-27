"""Guard and hold acceptance tests. Every guarded-looking name is made up."""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from curator import build_policy
from curator.cli.main import app
from curator.models.file import FileEntity
from curator.services import guard
from curator.services.guard import Guard, GuardedPathError, GuardError, parse_rules
from curator.services.retire import RetireError
from tests.unit.test_migration_plan_apply import NOW, make_move, make_service

REPO = Path(__file__).parents[2]
EXAMPLE = (REPO / "docs/guard/guard_names.EXAMPLE.tsv").read_text(encoding="utf-8")

# (path, is a folder, the rule that must catch it or None)
DECISIONS = [
    ("Flux_Capacitor_notes.txt", False, "n001"),
    ("FLUX-capacitor", True, "n001"),
    ("flux capacitors.doc", False, "n001"),
    ("flux.txt", False, None),
    ("XYZZY.txt", False, "n003"),
    ("xyzzyx.txt", False, None),
    ("myXyzzyFile.txt", False, "n003"),
    ("holiday.QZK", False, "n004"),
    ("holiday.qzk", True, None),
    (".MXENV.local", False, "n005"),
    ("mxenv.txt", False, None),
    ("A_PLUGH_b.txt", False, "n006"),
    ("plug.txt", False, None),
    ("quokkapen-2024", True, "n002"),
    ("quokkapen.txt", False, None),
    ("Hidden-Quokka", True, "n007"),
    ("hidden-quokka-2", True, None),
    ("D:\\Stuff\\Hidden-Quokka\\sub\\ok.txt", False, "n007"),
    ("ＦＬＵＸ ｃａｐａｃｉｔｏｒ.txt", False, "n001"),
    ("fluxcapacitör.txt", False, None),
    ("grue_CELLAR", True, "n008"),
    ("D:\\Stuff\\Grue Cellar\\a\\b\\c\\ok.txt", False, "n008"),
    ("ＧＲＵＥ cellar", True, "n008"),
    ("grue cellar", False, None),  # a file of that name
    ("grue cellars", True, None),
    ("D:\\Zorkmid\\ok.txt", False, "n009"),
    ("zorkmid.txt", False, None),
    ("zorkmid", False, None),
]


def rules_only(text=EXAMPLE) -> Guard:
    return Guard(parse_rules(text)[1], (), "x", "x", pdf_allowed=True)


@pytest.fixture
def kept(tmp_path):
    d = tmp_path / "Private Pile"
    d.mkdir()
    (d / "inside.txt").write_text("private")
    return d


@pytest.fixture
def folder(tmp_path, kept):
    d = tmp_path / "lists"
    d.mkdir()
    (d / guard.NAMES_FILE).write_text(EXAMPLE, encoding="utf-8", newline="")
    (d / guard.FOLDERS_FILE).write_text(f"{kept}\n", encoding="utf-8")
    return d


@pytest.fixture
def loaded(folder, monkeypatch):
    monkeypatch.setenv(guard.ENV_VAR, str(folder))  # for commands run in a test
    guard.set_up()
    return guard.current()


class TestNames:
    @pytest.mark.parametrize("path,is_dir,rule", DECISIONS)
    def test_decisions(self, path, is_dir, rule):  # GF-01, G-01, G-02
        assert rules_only().guarded(path, is_dir) == rule

    @pytest.mark.parametrize("rule_id", [f"n00{i}" for i in range(1, 10)])
    def test_each_rule_is_needed(self, rule_id):  # G-10, GF-01 control
        text = "\n".join(ln for ln in EXAMPLE.split("\n") if not ln.startswith(rule_id))
        g = rules_only(text)
        missed = [p for p, d, r in DECISIONS if r == rule_id and g.guarded(p, d) is None]
        assert missed

    def test_either_line_ending(self):
        assert parse_rules(EXAMPLE.replace("\n", "\r\n")) == parse_rules(EXAMPLE)

    @pytest.mark.parametrize("change,says", [
        (("# guard-format: 1", "# guard-format: 2"), "line 1"),
        (("# guard-format", "\ufeff# guard-format"), "line 1"),
        (("# list-version: example-2026-12-23", "n"), "line 2"),
        (("example-2026-12-23", ""), "version is empty"),
        (("rule_id\t", "id\t"), "column names"),
        (("\text\t", "\tregex\t"), "line 7: unknown kind"),  # GF-03
        (("n002", "n001"), "line 5: rule_id used twice"),  # GF-04
        (("n002", "n 2"), "bad rule_id"),
        ((".qzk\tfile", ".qzk\tany"), "bad applies_to"),
        (("fluxcapacitor\tany", "Flux Capacitor\tany"), "not in the form"),
        (("*plugh*", ""), "not in the form"),
        (("Grue Cellar\tdir", "Grue Cellar\tfile"), "bad applies_to"),
        (("Grue Cellar", "--"), "not in the form"),  # would match every such name
        (("\tmade-up glob rule", ""), "wrong number of columns"),
    ])
    def test_any_mistake_rejects_the_file(self, change, says):  # G-05
        with pytest.raises(GuardError, match=says) as e:
            parse_rules(EXAMPLE.replace(*change, 1))
        assert not any(v in str(e.value).lower() for v in ("flux", "plugh", "qzk"))

    @pytest.mark.parametrize("keep", [0, 2, 3])
    def test_a_cut_short_file_is_rejected(self, keep):
        with pytest.raises(GuardError):
            parse_rules("\n".join(EXAMPLE.split("\n")[:keep]))


class TestLoading:
    def test_reports_version_and_hash_not_paths(self, loaded, kept):  # GF-02
        line = guard.status()
        assert "example-2026-12-23" in line and loaded.sha256 in line
        assert "1 protected" in line and str(kept) not in line

    @pytest.mark.parametrize("name", [guard.NAMES_FILE, guard.FOLDERS_FILE])
    @pytest.mark.parametrize("how", ["missing", "empty", "not text"])
    def test_a_bad_file_stops_everything(self, name, how, folder, tmp_path):  # G-05
        f = folder / name
        if how == "missing":
            f.rename(tmp_path / "moved")
        else:
            f.write_bytes(b"" if how == "empty" else b"\xff\xfe\x00")
        guard.set_up(folder)
        with pytest.raises(GuardError, match="Nothing was read"):
            guard.current()
        assert guard.status().startswith("not ready")

    def test_no_folder_set(self, monkeypatch):
        monkeypatch.delenv(guard.ENV_VAR)
        guard.set_up()
        with pytest.raises(GuardError, match="No guard folder is set"):
            guard.current()

    @pytest.mark.parametrize("name", ["Hidden-Quokka", "Grue Cellar"])
    def test_optional_only_for_a_name_the_rules_guard(self, name, folder, kept, tmp_path):  # G-07
        listing = folder / guard.FOLDERS_FILE
        listing.write_text(f"{kept}\n\n?{tmp_path / 'later' / name}\n")
        assert len(Guard.load(folder).protected) == 2
        listing.write_text(f"{kept}\n?{tmp_path / 'Other'}\n")
        with pytest.raises(GuardError, match="line 2: this folder cannot be optional"):
            Guard.load(folder)

    @pytest.mark.parametrize("line,says", [
        ("relative/place", "not a full path"), ("{tmp}/No Such Folder", "not an existing"),
    ])
    def test_a_protection_that_points_nowhere(self, line, says, folder, tmp_path):
        (folder / guard.FOLDERS_FILE).write_text(line.format(tmp=tmp_path))
        with pytest.raises(GuardError, match=says):
            Guard.load(folder)

    def test_lists_must_not_be_where_they_could_be_shared(self, folder, tmp_path, monkeypatch):
        (tmp_path / ".git").mkdir()
        with pytest.raises(GuardError, match="Git"):
            Guard.load(folder)
        (tmp_path / ".git").rmdir()
        synced = tmp_path / "OneDrive - Example"
        synced.mkdir()
        with pytest.raises(GuardError, match="OneDrive"):
            Guard.load(synced)
        with pytest.raises(GuardError, match="full path"):
            Guard.load("lists")
        monkeypatch.setattr(guard, "__file__", str(tmp_path / "services" / "guard.py"))
        with pytest.raises(GuardError, match="Curator's own"):
            Guard.load(folder)


class TestProtectedFolders:
    def test_inside_and_beside(self, loaded, kept):  # G-06
        assert loaded.blocks(kept) == guard.PROTECTED
        assert loaded.blocks(kept / "sub" / "x.txt") == guard.PROTECTED
        assert loaded.blocks(str(kept) + "2") is None

    def test_through_a_link(self, loaded, kept, tmp_path):
        link = tmp_path / "shortcut"
        try:
            link.symlink_to(kept, target_is_directory=True)
        except OSError:
            pytest.skip("INCOMPLETE: this account cannot make symbolic links")
        assert loaded.blocks(link / "inside.txt") == guard.PROTECTED
        seen = [f for _d, _s, files, _h in loaded.walk(tmp_path) for f in files]
        assert "inside.txt" not in seen


# ------------------------------------------------------ nothing opens them

_watching: list[set] = []
_network: list[list] = []


def _hook(event, args):
    if _network and event.startswith("socket.") and event != "socket.__new__":
        _network[-1].append(event)
        raise OSError("no network in tests")
    if _watching and event in ("open", "os.listdir", "os.scandir") and args:
        if isinstance(args[0], (str, bytes, os.PathLike)):
            _watching[-1].add(os.path.normcase(os.path.realpath(os.fsdecode(args[0]))))


sys.addaudithook(_hook)


@pytest.fixture
def opened():
    _watching.append(set())
    yield _watching[-1]
    _watching.pop()


GUARDED = ["fluxcapacitor.mp3", "xyzzy.jpg", "a.qzk", "myXyzzy.docx", "plugh.txt",
           "Hidden-Quokka/song.mp3", "Hidden-Quokka/Thumbs.db", "Hidden-Quokka/.git/HEAD"]


@pytest.fixture
def tree(tmp_path, loaded, kept):
    root = tmp_path / "tree"
    for name in [*GUARDED, "ok.txt", "ok.jpg", "Thumbs.db", "sub/ok.mp3", "report.pdf"]:
        f = root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"same content")
    return root


def entry_points(root: Path, tmp_path: Path):
    """name -> a call that points the feature at the whole tree."""
    from curator.plugins.core import classify_filetype
    from curator.services.cleanup import CleanupService
    from curator.services.code_project import CodeProjectService
    from curator.services.document import DocumentService
    from curator.services.metadata_stripper import MetadataStripper
    from curator.services.music import MusicService
    from curator.services.photo import PhotoService
    from curator.services.pii_scanner import PIIScanner
    files = [root / g for g in GUARDED]
    cleanup = CleanupService(SimpleNamespace(check_path=lambda *_a, **_k: None))
    runner = CliRunner()
    db = str(tmp_path / "c.db")

    def each(fn):
        def go():
            for f in files:
                try:
                    fn(f)
                except GuardedPathError:
                    pass
        return go

    def move(f):
        mv = make_move(src_path=str(f), dst_path=str(tmp_path / "out" / f.name))
        make_service()._execute_one_same_source(mv, verify_hash=True, keep_source=True)
        assert "not allowed" in mv.error

    def classify(f):
        ent = FileEntity(source_id="local", source_path=str(f), size=1, mtime=NOW)
        assert classify_filetype.Plugin().curator_classify_file(ent) is None

    return {
        "scan command": lambda: runner.invoke(
            app, ["--db", db, "scan", "local", str(root)], catch_exceptions=False),
        "empty folders": lambda: cleanup.find_empty_dirs(root),
        "broken links": lambda: cleanup.find_broken_symlinks(root),
        "junk files": lambda: cleanup.find_junk_files(root),
        "code projects": lambda: CodeProjectService().find_projects(root),
        "personal data scan": lambda: PIIScanner().scan_directory(root),
        "personal data, one file": each(PIIScanner().scan_file),
        "metadata, folder": lambda: MetadataStripper().strip_directory(root, tmp_path / "clean"),
        "metadata, one file": each(lambda f: MetadataStripper().strip_file(f, tmp_path / "c" / f.name)),
        "photo": each(PhotoService().read_metadata),
        "document": each(DocumentService().read_metadata),
        "music": each(MusicService().read_tags),
        "move": each(move),
        "file type": each(classify),
    }


ENTRY_POINTS = [
    "scan command", "empty folders", "broken links", "junk files", "code projects",
    "personal data scan", "personal data, one file", "metadata, folder",
    "metadata, one file", "photo", "document", "music", "move", "file type",
]


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_no_entry_point_opens_a_guarded_file(name, tree, tmp_path, opened):  # G-04, G-08
    calls = entry_points(tree, tmp_path)
    assert list(calls) == ENTRY_POINTS
    calls[name]()
    bad = {os.path.normcase(os.path.realpath(tree / g)) for g in GUARDED}
    bad |= {str(Path(b).parent) for b in bad if "quokka" in b.lower()}
    assert not (opened & bad)


@pytest.fixture
def no_network():
    _network.append([])
    yield _network[-1]
    _network.pop()


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_no_entry_point_uses_the_network(name, tree, tmp_path, no_network):  # N-01
    entry_points(tree, tmp_path)[name]()
    assert no_network == []


def test_online_features_do_not_connect(no_network):  # N-01, N-02
    from curator.build_policy import FeatureOffError
    from curator.plugins.core import gdrive_source
    from curator.services.gdrive_auth import paths_for_alias, run_interactive_auth
    from curator.services.musicbrainz import MusicBrainzClient
    assert MusicBrainzClient().lookup_recording(artist="A", title="T") is None
    with pytest.raises(FeatureOffError):
        gdrive_source._build_drive_client({"client_secrets_path": "a", "credentials_path": "b"})
    with pytest.raises(FeatureOffError):
        run_interactive_auth(paths_for_alias("x"))
    assert no_network == []


def test_the_watch_on_the_network_is_not_blind(no_network):
    import socket
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 9))
    assert no_network


def test_the_watch_on_opens_is_not_blind(tree, opened):
    (tree / GUARDED[0]).read_bytes()
    assert opened


def test_scan_leaves_no_trace_of_a_guarded_name(tree, tmp_path):  # GF-05, G-06
    db = tmp_path / "c.db"
    r = CliRunner().invoke(app, ["--db", str(db), "scan", "local", str(tree)])
    assert r.exit_code == 0, r.output
    stored = b"".join(p.read_bytes() for p in tmp_path.glob("c.db*"))
    assert b"ok.txt" in stored
    for word in ("fluxcapacitor", "xyzzy", "plugh", "quokka"):
        assert word not in (r.output + (r.stderr or "")).lower()
        assert word.encode() not in stored.lower()


@pytest.mark.parametrize("flag,hashed", [([], False), (["--hash-pdf"], True)])
def test_pdf_needs_permission(flag, hashed, tree, tmp_path, opened):
    CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *flag, "scan", "local", str(tree)])
    assert (os.path.normcase(os.path.realpath(tree / "report.pdf")) in opened) is hashed


def test_a_guarded_scan_root_is_refused(loaded, kept, tmp_path):
    r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), "cleanup", "junk", str(kept)])
    assert r.exit_code == 3 and guard.PROTECTED in r.output + (r.stderr or "")
    assert "Private Pile" not in r.output + (r.stderr or "")


def test_folder_with_only_guarded_items_is_not_empty(tree):
    from curator.services.cleanup import CleanupService
    d = tree / "looks empty"
    d.mkdir()
    (d / "xyzzy.txt").write_text("x")
    assert CleanupService(None).find_empty_dirs(tree).findings == []


def test_removal_refuses_guarded_items(tree, door, tmp_path):
    for target in (tree / "xyzzy.jpg", tree):
        with pytest.raises(RetireError, match="not allowed|guarded"):
            door.retire(target, why="t", cost="t")
        assert target.exists()


def test_walk_refuses_a_guarded_start(loaded, kept):
    with pytest.raises(GuardedPathError):
        list(loaded.walk(kept))


def test_a_link_to_nothing_is_passed_over(tmp_path, loaded, services, local_source):
    from curator.services.metadata_stripper import MetadataStripper
    from curator.services.pii_scanner import PIIScanner
    d = tmp_path / "links"
    d.mkdir()
    try:
        (d / "dead.txt").symlink_to(d / "gone")
    except OSError:
        pytest.skip("INCOMPLETE: this account cannot make symbolic links")
    assert services.scan.scan(source_id="local", root=str(d)).files_seen == 0
    assert PIIScanner().scan_directory(d) == []
    assert MetadataStripper().strip_directory(d, tmp_path / "o").results == []


def test_a_clean_folder_can_be_held(tree, door):
    door.retire(tree / "sub", why="t", cost="t")
    assert not (tree / "sub").exists()


def test_local_files_plugin_refuses(tree):
    from curator.plugins.core.local_source import Plugin
    p, bad = Plugin(), str(tree / "xyzzy.jpg")
    for call in (
        lambda: p.curator_source_read_bytes("local", bad, 0, 9),
        lambda: p.curator_source_stat("local", bad),
        lambda: p.curator_source_move("local", bad, str(tree / "n")),
        lambda: p.curator_source_rename("local", str(tree / "ok.txt"), "xyzzy.txt"),
        lambda: p.curator_source_write("local", str(tree), "plugh.txt", b"x"),
    ):
        with pytest.raises(GuardedPathError):
            call()


def test_changed_files_are_checked_too(tree, repos, services, local_source):
    paths = [str(tree / "xyzzy.jpg"), str(tree / "ok.txt")]
    services.scan.scan_paths(source_id="local", paths=paths)
    assert repos.files.find_by_path("local", paths[0]) is None
    assert repos.files.find_by_path("local", paths[1]) is not None


def test_watcher_drops_guarded_events(tree, monkeypatch):
    import watchfiles
    from curator.services.watch import WatchService
    seen = [(watchfiles.Change.added, str(tree / n)) for n in ("xyzzy.jpg", "ok.txt")]
    monkeypatch.setattr(watchfiles, "watch", lambda *_a, **_k: iter([seen]))
    svc = WatchService(SimpleNamespace())
    monkeypatch.setattr(svc, "_resolve_roots", lambda _ids: {tree.resolve(): "local"})
    got = [c.path.name for c in svc.watch(stop_event=threading.Event())]
    assert got == ["ok.txt"]


# ---------------------------------------------------------------- the hold

class TestHold:
    @pytest.fixture(autouse=True)
    def hold(self, files_may_be_read, monkeypatch):
        monkeypatch.setattr(build_policy, "HOLD", True)

    @pytest.mark.parametrize("args", [
        ["scan", "local"], ["cleanup", "junk"], ["cleanup", "empty-dirs"],
        ["cleanup", "broken-symlinks"], ["scan-pii"], ["export-clean"],
    ])
    def test_refuses_every_folder(self, args, tmp_path, opened):  # F-01
        d = tmp_path / "made up"
        d.mkdir()
        (d / "a.txt").write_text("x")
        opened.clear()
        extra = [str(tmp_path / "out")] if args == ["export-clean"] else []
        r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *args, str(d), *extra])
        assert r.exit_code == 3, r.output
        assert "Hold in force" in r.output + (r.stderr or "")
        assert not [p for p in opened if "made up" in p]

    def test_nothing_turns_it_off(self, tmp_path, monkeypatch):  # F-02
        import importlib
        for name in ("HOLD", "CURATOR_HOLD"):
            monkeypatch.setenv(name, "0")
        cfg = tmp_path / "curator.toml"
        cfg.write_text("hold = false\n[build_policy]\nHOLD = false\n")
        r = CliRunner().invoke(app, ["--config", str(cfg), "--db", str(tmp_path / "c.db"),
                                     "cleanup", "junk", str(tmp_path)])
        assert r.exit_code == 3
        assert importlib.reload(build_policy).HOLD is True

    def test_doctor_still_works_and_says_so(self, tmp_path):
        r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), "doctor"])
        assert r.exit_code == 0 and "in force" in r.output


def test_private_lists_stay_out_of_the_repository():  # GF-06
    ignored = (REPO / ".gitignore").read_text().split("\n")
    for name in (guard.NAMES_FILE, guard.FOLDERS_FILE):
        assert name in ignored
        assert not [p for p in REPO.rglob(name) if ".venv" not in p.parts]
