"""SHA-256 is stored for every hashed file and is the only proof of a duplicate."""
from __future__ import annotations

import os
import sqlite3
from types import SimpleNamespace

import xxhash
from tests.acceptance.conftest import sha

from curator.models.lineage import LineageKind
from curator.services.cleanup import CleanupService
from curator.storage import CuratorDB
from curator.storage.migrations import MIGRATIONS, apply_migrations


def scan(services, folder):
    return services.scan.scan(source_id="local", root=str(folder))


def test_every_hashed_file_has_its_sha256(box, services, repos, local_source):  # H-01
    for i in range(6):
        (box / f"{i}.bin").write_bytes(os.urandom(200_000 if i % 2 else 50))
    (box / "empty.txt").write_bytes(b"")
    scan(services, box)
    for p in box.iterdir():
        assert repos.files.find_by_path("local", str(p)).sha256 == sha(p)


def test_equal_fast_hashes_are_not_duplicates(  # H-02
        box, services, repos, local_source, monkeypatch):
    (box / "a.bin").write_bytes(b"A" * 100)
    (box / "b.bin").write_bytes(b"B" * 100)
    monkeypatch.setattr(xxhash, "xxh3_128", lambda *_a: SimpleNamespace(
        update=lambda _c: None, hexdigest=lambda: "same"))
    scan(services, box)
    rows = [repos.files.find_by_path("local", str(p)) for p in box.iterdir()]
    assert {r.xxhash3_128 for r in rows} == {"same"}
    assert repos.lineage.list_by_kind(LineageKind.DUPLICATE) == []
    assert CleanupService(None, file_repo=repos.files).find_duplicates().findings == []


def test_real_duplicates_are_found(box, services, repos, local_source):
    for n in ("a.bin", "b.bin"):
        (box / n).write_bytes(b"same")
    scan(services, box)
    assert len(repos.lineage.list_by_kind(LineageKind.DUPLICATE)) == 1
    assert CleanupService(None, file_repo=repos.files).find_duplicates().count == 1


def test_an_older_index_claims_nothing_until_rescanned(tmp_path):
    """Opening an old index adds the column; its rows have no proof yet."""
    db_file = tmp_path / "old.db"
    conn = sqlite3.connect(db_file)
    kept = MIGRATIONS[:]
    del MIGRATIONS[4:]
    try:
        apply_migrations(conn)
    finally:
        MIGRATIONS[:] = kept
    conn.execute("INSERT INTO sources(source_id, source_type, display_name, config_json) "
                 "VALUES ('local', 'local', 'l', '{}')")
    for n in ("a", "b"):
        conn.execute(
            "INSERT INTO files(curator_id, source_id, source_path, size, mtime, xxhash3_128,"
            " seen_at, last_scanned_at) VALUES (?, 'local', ?, 4, '2026-01-01 00:00:00', 'x',"
            " '2026-01-01 00:00:00', '2026-01-01 00:00:00')", (f"{n * 8}-0000-0000-0000-000000000000", n))
    conn.commit()
    conn.close()
    from curator.storage.queries import FileQuery
    from curator.storage.repositories import FileRepository
    db = CuratorDB(db_file)
    db.init()
    files = FileRepository(db)
    assert files.count() == 2
    assert files.query(FileQuery(has_sha256=True)) == []
    assert files.query(FileQuery(sha256="x")) == []
    assert CleanupService(None, file_repo=files).find_duplicates().findings == []


def test_a_cached_hash_without_sha256_is_redone(box, services, repos, db, local_source):
    f = box / "a.bin"; f.write_bytes(b"x")
    scan(services, box)
    with db.conn() as c:
        c.execute("UPDATE hash_cache SET sha256 = NULL")
        c.execute("UPDATE files SET sha256 = NULL")
    scan(services, box)
    assert repos.files.find_by_path("local", str(f)).sha256 == sha(f)


def test_same_file_number_on_two_drives(box, services, repos, local_source, monkeypatch):
    """Drives reuse file numbers. Different files must not share a hash."""
    from curator.services.scan import ScanService
    real = ScanService._upsert_from_info
    def same_number(self, sid, info, report):
        info.extras["inode"] = 7
        return real(self, sid, info, report)
    monkeypatch.setattr(ScanService, "_upsert_from_info", same_number)
    (box / "a.bin").write_bytes(b"A" * 10)
    (box / "b.bin").write_bytes(b"B" * 10)
    scan(services, box)
    for p in box.iterdir():
        assert repos.files.find_by_path("local", str(p)).sha256 == sha(p)


def test_a_hard_link_is_hashed_once(box, services, repos, local_source):
    (box / "a.bin").write_bytes(b"A" * 10)
    os.link(box / "a.bin", box / "b.bin")
    report = scan(services, box)
    assert report.files_hashed == 1
    assert {repos.files.find_by_path("local", str(p)).sha256 for p in box.iterdir()} == {
        sha(box / "a.bin")}


def test_group_ignores_a_pair_that_has_changed(box, cli_db):
    from typer.testing import CliRunner

    from curator.cli.main import app
    from curator.cli.runtime import build_runtime
    for n in ("a.bin", "b.bin"):
        (box / n).write_bytes(b"same")
    run = lambda *a: CliRunner().invoke(app, ["--db", str(cli_db), *a])
    run("scan", "local", str(box))
    assert "1 duplicate file(s) would be" in run("group").output
    rt = build_runtime(db_path_override=cli_db)
    f = rt.file_repo.find_by_path("local", str(box / "b.bin"))
    f.sha256 = "0" * 64
    rt.file_repo.update(f)
    assert "No duplicate groups" in run("group").output


def test_details_show_the_fingerprint(box, cli_db):
    from typer.testing import CliRunner

    from curator.cli.main import app
    f = box / "a.bin"; f.write_bytes(b"x")
    run = lambda *a: CliRunner().invoke(app, ["--db", str(cli_db), *a])
    run("scan", "local", str(box))
    assert sha(f) in run("inspect", str(f)).output
