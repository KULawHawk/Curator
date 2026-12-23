"""Pytest fixtures shared across all Curator test modules.

These fixtures replace the per-step smoke scripts that drove development.
The fixture set covers:

  * **DB fixtures**: temp-path :class:`CuratorDB` with migrations applied.
  * **Plugin fixtures**: a fresh plugin manager per test, so tests don't
    contaminate each other through the singleton.
  * **Repository / service bundles**: ``Bunch``-style namespaces so tests
    can write ``repos.files.insert(...)`` and ``services.scan.scan(...)``.
  * **Filesystem fixtures**: ``tmp_tree`` (a SIBLING dir to db_path inside
    pytest's tmp_path) plus ``make_file`` for creating files there.

Conventions:
  * Tests use temp paths only — no per-user data leaks.
  * Each test gets its own DB; no cross-test contamination.
  * The plugin manager singleton is reset at the start of every test
    (some tests register custom plugins).
  * ``tmp_tree`` and ``db_path`` are SIBLINGS, never the same directory.
    This matters because tests scan ``tmp_tree`` and would otherwise
    pick up the SQLite DB + WAL/SHM as "files in the tree".
"""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pluggy
import pytest
from typer.testing import CliRunner

from curator.plugins import get_plugin_manager, reset_plugin_manager
from curator.services import (
    AuditService,
    BundleService,
    ClassificationService,
    HashPipeline,
    LineageService,
    ScanService,
    TrashService,
)
from curator.storage import CuratorDB
from curator.storage.repositories import (
    AuditRepository,
    BundleRepository,
    FileRepository,
    HashCacheRepository,
    LineageRepository,
    MigrationJobRepository,
    ScanJobRepository,
    SourceRepository,
    TrashRepository,
)


# ---------------------------------------------------------------------------
# Bundles (typed namespaces) — keep test code uncluttered
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Repos:
    """Bundle of all 9 repositories so tests can pass one fixture around."""

    files: FileRepository
    bundles: BundleRepository
    lineage: LineageRepository
    trash: TrashRepository
    audit: AuditRepository
    sources: SourceRepository
    jobs: ScanJobRepository
    cache: HashCacheRepository
    migration_jobs: MigrationJobRepository


@dataclasses.dataclass
class Services:
    """Bundle of all 7 services + plugin manager."""

    pm: pluggy.PluginManager
    audit: AuditService
    classification: ClassificationService
    hash_pipeline: HashPipeline
    lineage: LineageService
    bundle: BundleService
    trash: TrashService
    scan: ScanService


# ---------------------------------------------------------------------------
# Filesystem fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_tree(tmp_path: Path) -> Path:
    """Per-test directory for files we'll scan/hash/trash.

    Lives at ``<tmp_path>/tree`` (sibling of ``db_path``) so scans that
    walk this directory don't pick up the SQLite DB.
    """
    p = tmp_path / "tree"
    p.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def make_file(tmp_tree: Path):
    """Factory: ``make_file('a.py', 'print("hi")')`` returns a Path.

    Files are placed inside ``tmp_tree`` (which is per-test) so tests
    don't see each other's files. Subdirectories in the path are
    auto-created.
    """
    def _make(rel_path: str, content: str | bytes = b"", mtime: datetime | None = None) -> Path:
        p = tmp_tree / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            p.write_text(content, encoding="utf-8")
        else:
            p.write_bytes(content)
        if mtime is not None:
            ts = mtime.timestamp()
            import os as _os
            _os.utime(str(p), (ts, ts))
        return p
    return _make


# ---------------------------------------------------------------------------
# DB fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Per-test SQLite DB path.

    Lives at ``<tmp_path>/db/curator_test.db`` (sibling of tmp_tree).
    """
    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "curator_test.db"


@pytest.fixture
def db(db_path: Path) -> Iterator[CuratorDB]:
    """Per-test :class:`CuratorDB` with migrations applied."""
    database = CuratorDB(db_path)
    database.init()
    try:
        yield database
    finally:
        database.close_thread_connection()


@pytest.fixture
def repos(db: CuratorDB) -> Repos:
    """All 9 repositories wired to the test DB."""
    return Repos(
        files=FileRepository(db),
        bundles=BundleRepository(db),
        lineage=LineageRepository(db),
        trash=TrashRepository(db),
        audit=AuditRepository(db),
        sources=SourceRepository(db),
        jobs=ScanJobRepository(db),
        cache=HashCacheRepository(db),
        migration_jobs=MigrationJobRepository(db),
    )


# ---------------------------------------------------------------------------
# Plugin fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def plugin_manager() -> Iterator[pluggy.PluginManager]:
    """Fresh plugin manager per test.

    Resets the singleton before AND after the test so:
      - tests can register custom plugins without affecting each other,
      - the singleton state doesn't bleed back into production code paths.
    """
    reset_plugin_manager()
    pm = get_plugin_manager()
    try:
        yield pm
    finally:
        reset_plugin_manager()


@pytest.fixture
def services(db: CuratorDB, repos: Repos, plugin_manager: pluggy.PluginManager) -> Services:
    """All 7 services wired together."""
    audit = AuditService(repos.audit)
    classification = ClassificationService(plugin_manager)
    hash_pipeline = HashPipeline(plugin_manager, repos.cache)
    lineage = LineageService(plugin_manager, repos.files, repos.lineage)
    bundle = BundleService(plugin_manager, repos.bundles, repos.files)
    trash = TrashService(
        plugin_manager, repos.files, repos.trash, repos.bundles, repos.audit,
    )
    scan = ScanService(
        plugin_manager, repos.files, repos.sources, repos.jobs,
        hash_pipeline, classification, lineage, audit,
    )
    return Services(
        pm=plugin_manager,
        audit=audit,
        classification=classification,
        hash_pipeline=hash_pipeline,
        lineage=lineage,
        bundle=bundle,
        trash=trash,
        scan=scan,
    )


# ---------------------------------------------------------------------------
# Convenience: registered "local" source bootstrap
# ---------------------------------------------------------------------------

@pytest.fixture
def local_source(repos: Repos):
    """Insert a 'local' SourceConfig and return it.

    Tests that exercise FileEntity insertion directly (without going
    through ScanService) need this for the FK constraint to be satisfied.
    """
    from curator.models import SourceConfig
    src = SourceConfig(
        source_id="local",
        source_type="local",
        display_name="Local FS (test)",
    )
    repos.sources.insert(src)
    return src


# ---------------------------------------------------------------------------
# CLI-test fixtures (shared by every tests/integration/test_cli_*.py file)
# ---------------------------------------------------------------------------

@pytest.fixture
def runner() -> CliRunner:
    """A Typer CliRunner. Click 8.2+ separates stdout/stderr automatically."""
    return CliRunner()


@pytest.fixture
def cli_db(tmp_path: Path) -> Path:
    """Per-test DB path for CLI invocations.

    Lives in a sibling dir of any ``tmp_tree`` use so scans don't pick
    up the SQLite DB itself. (Same convention as the ``db_path`` fixture
    used by non-CLI tests.)
    """
    db_dir = tmp_path / "cli_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "cli_test.db"


# v1.7.68: ANSI escape stripping helper.
#
# Rich/Typer emits ANSI color codes in help output by default, and on
# POSIX CI those codes can split substring matches across escape sequences
# (e.g. ``--apply`` becomes ``--\x1b[36mapply\x1b[0m`` and a naive
# ``"--apply" in output`` assertion misses it). NO_COLOR=1 helps but
# doesn't disable all colorization paths -- some Rich tables still emit
# ANSI for table-wrapping decoration even with colors off.
#
# v1.7.62 inlined the regex in 3 test files; v1.7.68 hoists it here as
# a shared pytest fixture. Test usage:
#
#     def test_help_lists_options(self, runner, strip_ansi):
#         result = runner.invoke(app, ["--help"])
#         output = strip_ansi(result.output)
#         assert "--apply" in output
#
# The fixture returns a callable so tests can apply it to multiple
# strings (e.g. result.stdout AND result.stderr) without re-importing
# the pattern. Compiled once per test session via the closure.

_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def strip_ansi():
    """Return a callable that strips ANSI color/escape codes from text.

    Use in CLI tests where Rich/Typer help output may contain ANSI
    escapes that break substring matching across platforms.

    Example:
        def test_help(self, runner, strip_ansi):
            result = runner.invoke(app, ["--help"])
            assert "--apply" in strip_ansi(result.output)
    """
    def _strip(text: str) -> str:
        return _ANSI_ESCAPE_PATTERN.sub("", text)
    return _strip


# ---------------------------------------------------------------------------
# The guard. Curator reads nothing until the hold is off and the private guard
# files load, so every test gets a real, made-up pair that guards nothing it
# uses. Commands run in a test get pytest's own folder as the approved one;
# code called directly may use any path, because many tests use made-up ones.
# Tests of the hold, the guard or the approved folders replace these.
# ---------------------------------------------------------------------------

GUARD_HEADER = "# guard-format: 1\n# list-version: test\nrule_id\tkind\tvalue\tapplies_to\tnote\n"


@pytest.fixture(scope="session")
def guard_folder(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("guard")
    kept_away = tmp_path_factory.mktemp("kept_away")
    (folder / "guard_names.tsv").write_text(
        GUARD_HEADER + "t001\tsubstr\tzzquokkaguardzz\tany\tmade up\n", encoding="utf-8")
    (folder / "protected_folders.txt").write_text(f"{kept_away}\n", encoding="utf-8")
    (folder / "approved.txt").write_text(f"{tmp_path_factory.getbasetemp()}\n", encoding="utf-8")
    return folder


@pytest.fixture(autouse=True)
def files_may_be_read(monkeypatch, guard_folder):
    from curator.services import guard

    monkeypatch.setattr("curator.build_policy.HOLD", False)
    monkeypatch.setenv(guard.ENV_VAR, str(guard_folder))
    monkeypatch.setenv(guard.ROOTS_ENV, str(guard_folder / "approved.txt"))
    monkeypatch.setenv(guard.HASH_ROOTS_ENV, str(guard_folder / "approved.txt"))
    monkeypatch.setattr(guard, "_current", guard._current)  # put back afterwards
    guard.set_up(pdf_allowed=True)
    anywhere = SimpleNamespace(covers=lambda _path: True)
    guard._current.roots = guard._current.hash_roots = anywhere


# ---------------------------------------------------------------------------
# Opt-in switches for tests of features this build ships turned off, and for
# tests that need the removal door to work. Ask for them by name, or with
# ``pytestmark = pytest.mark.usefixtures(...)``; nothing here is automatic.
# ---------------------------------------------------------------------------


@pytest.fixture
def network_on(monkeypatch):
    monkeypatch.setattr("curator.build_policy.NETWORK_FEATURES", True)


@pytest.fixture
def shared_destinations_on(monkeypatch):
    monkeypatch.setattr("curator.build_policy.SHARED_DESTINATIONS", True)


@pytest.fixture
def claude_connection_on(monkeypatch):
    monkeypatch.setattr("curator.build_policy.CLAUDE_CONNECTION", True)


@pytest.fixture
def working_door(monkeypatch, tmp_path_factory):
    """Every RetireService really moves the item to a holding folder.

    Returns the list of ``(path, why)`` it was asked for. The checks inside
    RetireService are covered by tests/acceptance, not here.
    """
    import os
    import shutil

    from curator.services.retire import RetireError, RetireService

    root = tmp_path_factory.mktemp("holding")
    asked: list[tuple[str, str]] = []

    def retire(self, path, *, why, cost):
        if not os.path.lexists(path):
            raise RetireError(f"{path} does not exist.")
        asked.append((str(path), why))
        shutil.move(str(path), str(root / f"{len(asked)}"))

    monkeypatch.setattr(RetireService, "retire", retire)
    return asked
