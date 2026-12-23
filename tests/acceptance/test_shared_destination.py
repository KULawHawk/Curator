"""Nothing is moved into a source other people can see.

Cleaning a file makes a second one, so the uncleaned file would stay there.
"""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from curator.cli.main import app


@pytest.fixture
def shared(tmp_path, box, working_door):
    """One indexed file, and a second source whose sharing the test chooses."""
    (box / "a.txt").write_text("a")
    new = tmp_path / "new"
    new.mkdir()

    def run(*args):
        r = CliRunner().invoke(app, ["--db", str(tmp_path / "c.db"), *map(str, args)])
        r.all = r.output + (r.stderr or "")
        return r

    def start(visibility):
        assert run("scan", "local", box).exit_code == 0
        assert run("sources", "add", "local:out", "--type", "local").exit_code == 0
        r = run("sources", "config", "local:out", "--share-visibility", visibility)
        assert r.exit_code == 0, r.all
        return lambda *flags: run(
            "migrate", "local", box, new, "--dst-source-id", "local:out", "--apply", *flags)
    start.source, start.new = box / "a.txt", new
    return start


@pytest.mark.parametrize("flags", [(), ("--workers", "2"), ("--no-autostrip",), ("--keep-source",)])
@pytest.mark.parametrize("visibility", ["public", "team"])
def test_a_shared_destination_is_refused(visibility, flags, shared):
    r = shared(visibility)(*flags)
    assert r.exit_code == 1 and "FAIL" in r.all, r.all
    assert "export-clean" in r.all
    assert shared.source.exists() and list(shared.new.iterdir()) == []


def test_a_private_destination_still_works(shared):
    r = shared("private")()
    assert r.exit_code == 0, r.all
    assert (shared.new / "a.txt").exists()


def test_a_job_made_earlier_is_refused_too():
    """``--resume`` runs a saved job; sharing may have been turned on since."""
    from uuid import uuid4

    from curator.models.source import SourceConfig
    from curator.services.problems import StepFailed
    from tests.unit.test_migration_plan_apply import StubSourceRepository, make_service

    class Jobs:
        def get_job(self, _id):
            from types import SimpleNamespace
            return SimpleNamespace(status="partial", dst_source_id="out", options={})
    out = SourceConfig(source_id="out", source_type="local", display_name="o",
                       share_visibility="public")
    service = make_service(source_repo=StubSourceRepository(sources={"out": out}))
    service.migration_jobs = Jobs()
    with pytest.raises(StepFailed, match="shared"):
        service.run_job(uuid4())


@pytest.mark.parametrize("enabled", [True, False])
def test_no_job_is_saved_for_a_shared_destination(enabled):
    from curator.models.source import SourceConfig
    from curator.services.migration import MigrationPlan
    from curator.services.problems import StepFailed
    from tests.unit.test_migration_plan_apply import StubSourceRepository, make_service
    out = SourceConfig(source_id="out", source_type="local", display_name="o",
                       share_visibility="team", enabled=enabled)
    service = make_service(source_repo=StubSourceRepository(sources={"out": out}))
    service.migration_jobs = object()  # any use of it would fail
    plan = MigrationPlan(src_source_id="in", src_root="/a", dst_source_id="out", dst_root="/b")
    with pytest.raises(StepFailed, match="shared"):
        service.create_job(plan)
    with pytest.raises(StepFailed, match="shared"):
        service.apply(plan)


def test_a_destination_the_index_does_not_know_is_refused(shared, monkeypatch):
    """Nobody can say whether it is shared."""
    from curator.storage.repositories import SourceRepository
    go = shared("private")
    real = SourceRepository.get
    monkeypatch.setattr(SourceRepository, "get", lambda self, sid: (
        None if sid == "local:out" else real(self, sid)))
    r = go()
    assert r.exit_code == 1 and "not a known source" in r.all
    assert shared.source.exists() and list(shared.new.iterdir()) == []
