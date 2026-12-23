"""The card that lets the owner shorten the 72-hour wait for one batch."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from curator.cli.main import app
from curator.services import override as ov
from curator.services.cleanup import CleanupService
from curator.services.override import OverrideError
from curator.services.safety import SafetyService
from tests.acceptance.conftest import held, ledger, sha, snapshot

NAME = "Pat Example"


@pytest.fixture
def world(tmp_path, monkeypatch, door, holding, services, repos, local_source):
    """Folder ``c`` stands for drive C: and ``d`` for another drive."""
    c, d = tmp_path / "c", tmp_path / "d"
    for f in (c / "keep", c / "spare", c / "never", d, tmp_path / "batches"):
        f.mkdir(parents=True)
    real = ov._drive
    monkeypatch.setattr(ov, "_drive", lambda p: (
        "D:" if str(d) in str(p) else "C:" if str(tmp_path) in str(p) else real(p)))

    class World:
        free = 5.0
        cleanup = CleanupService(SafetyService(), file_repo=repos.files, retire=door)
        settings = {
            "batches": str(tmp_path / "batches"), "approver": NAME, "floor_gb": 10,
            "never": [str(c / "never")], "rebuildable": [str(c)],
        }

        def pair(self, name, text=None, folder="spare", keep="keep"):
            for f in (keep, folder):
                p = c / f / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text or f"contents of {name}")
            return c / folder / name

        def scan(self):
            services.scan.scan(source_id="local", root=str(tmp_path))

        def service(self, **changes):
            return ov.OverrideService(
                self.cleanup, door, self.settings | changes, free_gb=lambda _p: self.free)

        def report(self):
            return self.cleanup.find_duplicates(keep_under=str(c / "keep"))

        def propose(self, job="Copy of the library", **changes):
            self.scan()
            return self.service(**changes).propose(self.report(), job)

        def review(self, batch, verdict="PASS", who="second agent", **changes):
            file = tmp_path / "batches" / f"{batch.id}.json"
            record = {"batch_sha256": sha(file), "verdict": verdict, "who": who,
                      "time": datetime.now(timezone.utc).isoformat()} | changes
            (tmp_path / "batches" / f"{batch.id}.review.json").write_text(json.dumps(record))

        def ready(self, *names, **changes):
            for n in names or ("a.txt",):
                self.pair(n)
            batch = self.propose(**changes)
            self.review(batch)
            return batch
    w = World()
    w.c, w.d, w.holding, w.batches = c, d, holding, tmp_path / "batches"
    return w


def test_exact_card_and_full_list(world):  # O-06
    names = [f"f{i}.txt" for i in range(7)]
    card = world.service().card(world.ready(*names).id)
    lines = card.text.splitlines()
    gb = sum((world.c / "spare" / n).stat().st_size for n in names) / 1e9
    when = r"\d{4}-\d\d-\d\d \d{1,2}:\d\d [AP]M CT"
    assert re.fullmatch(
        r"Override the 72-hour wait for THIS batch only\. 7 exact duplicates on C:, "
        rf"total {gb:.2f} GB\. Every file is listed below with its master\. "
        rf"Two fresh SHA-256 matches passed at {when}\. "
        rf"A second agent marked PASS at {when}\. "
        r"Type your name to approve this batch only: ____", lines[0])
    assert lines[1:] == [
        f"{p} | {p.stat().st_size} bytes | {sha(p)} | {world.c / 'keep' / p.name}"
        for p in (world.c / "spare" / n for n in names)]


@pytest.mark.parametrize("typed", ["", " ", "pat example", "Pat", "yes", "Pat Example 2", None])
def test_only_the_exact_name_approves(typed, world):  # O-07
    batch = world.ready()
    before = snapshot(world.c)
    with pytest.raises(OverrideError, match="not approved"):
        world.service().approve(world.service().card(batch.id), typed)
    assert snapshot(world.c) == before and ledger(world.holding) == []
    assert world.service().approve(world.service().card(batch.id), NAME).deleted_count == 1


def test_approved_files_go_to_holding_with_a_full_ledger_line(world):  # O-10, O-11
    batch = world.ready("a.txt", "b.txt")
    digest = {n: sha(world.c / "spare" / n) for n in ("a.txt", "b.txt")}
    assert world.service().approve(world.service().card(batch.id), NAME).deleted_count == 2
    lines = ledger(world.holding)
    assert len(lines) == 2
    for n, h in digest.items():
        assert sha(held(world.holding, f"spare/{n}")) == h  # moved, not gone
        assert (world.c / "keep" / n).exists()
        (line,) = [x for x in lines if f"spare{os.sep}{n}" in x]
        for part in (f"batch {batch.id}", f"approved by typed name {NAME}", " CT", "override yes",
                     f"sha256 of the file {h}", f"sha256 of the master {h}",
                     "second agent PASS by second agent at", "72 h override, this batch only"):
            assert part in line, part


def test_an_approval_is_never_standing(world):  # O-08
    first = world.ready("a.txt")
    card = world.service().card(first.id)
    world.service().approve(card, NAME)
    with pytest.raises(OverrideError, match="already used"):
        world.service().card(first.id)
    with pytest.raises(OverrideError, match="already used"):
        world.service().approve(card, NAME)
    second = world.ready("b.txt")
    assert second.id != first.id
    with pytest.raises(OverrideError, match="not approved"):
        world.service().approve(world.service().card(second.id), "")
    assert (world.c / "spare" / "b.txt").exists()


@pytest.mark.parametrize("side", ["spare", "keep"])
def test_a_changed_file_drops_out(side, world):  # O-02, O-09
    from curator.services import problems
    batch = world.ready("a.txt", "b.txt")
    card = world.service().card(batch.id)
    (world.c / side / "a.txt").write_text("contents of b.txt"[:-1] + "!")
    problems.reset()
    result = world.service().approve(card, NAME)
    assert (result.deleted_count, result.failed_count) == (1, 1)
    assert (world.c / "spare" / "a.txt").exists() and not (world.c / "spare" / "b.txt").exists()
    assert problems.found()


def test_both_changed_the_same_way_still_drops_out(world):  # O-09: "at the listed hashes"
    batch = world.ready("a.txt")
    card = world.service().card(batch.id)
    for side in ("spare", "keep"):
        (world.c / side / "a.txt").write_text("new text")
    assert world.service().approve(card, NAME).failed_count == 1
    assert (world.c / "spare" / "a.txt").exists()


def test_a_file_changed_before_the_card_is_not_on_it(world):  # O-02
    batch = world.ready("a.txt", "b.txt")
    (world.c / "spare" / "a.txt").write_text("changed")
    card = world.service().card(batch.id)
    assert "1 exact duplicates" in card.text and "a.txt" not in card.text


def test_silent_without_real_pressure(world):  # O-05
    world.pair("a.txt")
    world.free = 10.5
    assert world.propose() is None
    world.free = 9.5
    assert world.propose(job="") is None and world.propose(job="  ") is None
    batch = world.propose()
    assert batch.blocked_job == "Copy of the library"
    assert len(list(world.batches.iterdir())) == 1
    world.review(batch)
    world.free = 10.5  # room again before the card is shown
    with pytest.raises(OverrideError, match="enough free space"):
        world.service().card(batch.id)


def test_other_drives_are_not_offered(world):  # O-03
    (world.c / "keep" / "x.txt").write_text("x marks")
    (world.d / "x.txt").write_text("x marks")
    assert world.propose() is None  # spare on D:, master on C:
    world.scan()
    flipped = world.cleanup.find_duplicates(keep_under=str(world.d))
    assert world.service().propose(flipped, "job") is None  # spare on C:, master on D:


@pytest.mark.parametrize("folder", ["never", "OneDrive - Somewhere/x", "deep/onedrive"])
@pytest.mark.parametrize("which", ["spare", "master"])
def test_places_that_are_never_offered(folder, which, world):  # 5.7
    if which == "spare":
        world.pair("a.txt", folder=folder)
    else:
        world.pair("a.txt", keep=folder)
    world.scan()
    keep = world.c / ("keep" if which == "spare" else folder)
    report = world.cleanup.find_duplicates(keep_under=str(keep))
    assert report.count == 1
    assert world.service().propose(report, "job") is None


def test_guarded_files_are_not_offered(world, monkeypatch):  # O-04
    from curator.services import guard
    world.pair("a.txt")
    world.scan()
    report = world.report()
    real = guard.Guard.open_rule
    monkeypatch.setattr(guard.Guard, "open_rule", lambda self, p: (
        "n001" if Path(p).parent.name == "keep" else real(self, p)))
    assert world.service().propose(report, "job") is None


def test_irreplaceable_needs_a_copy_on_another_drive(world):  # O-04, O-13
    world.pair("a.txt")
    assert world.propose(rebuildable=[]) is None
    # A record that says "copied and verified elsewhere" is not a copy.
    copy = world.d / "a.txt"
    copy.write_text("contents of a.txt")
    world.scan()
    report = world.report()
    report.findings = [f for f in report.findings if "spare" in f.path]
    copy.unlink()
    assert world.service(rebuildable=[]).propose(report, "job") is None
    copy.write_text("contents of a.txT")
    assert world.service(rebuildable=[]).propose(report, "job") is None
    copy.write_text("contents of a.txt")
    assert len(world.service(rebuildable=[]).propose(report, "job").items) == 1


def test_a_master_in_holding_blocks_the_offer(world):  # O-12
    world.pair("a.txt")
    world.scan()
    report = world.report()
    inside = world.holding / "a.txt"
    inside.write_text("contents of a.txt")
    report.findings[0].details["kept_path"] = str(inside)
    assert world.service().propose(report, "job") is None


def test_a_master_that_is_itself_in_the_batch_blocks_it(world):
    world.pair("a.txt")
    world.scan()
    report = world.report()
    spare, keep = report.findings[0], world.c / "keep" / "a.txt"
    from dataclasses import replace
    report.findings.append(replace(spare, path=str(keep), details={"kept_path": spare.path}))
    batch = world.service().propose(report, "job")
    assert [i.path for i in batch.items] == [spare.path]


def test_near_matches_are_not_offered(world):
    world.pair("a.txt")
    world.scan()
    report = world.report()
    (world.c / "spare" / "a.txt").write_text("nearly the same")
    assert world.service().propose(report, "job") is None


@pytest.mark.parametrize("change, why", [
    ({"verdict": "HOLD"}, "HOLD"),
    ({"verdict": "pass?"}, "neither PASS nor HOLD"),
    ({"who": ""}, "does not say who"),
    ({"who": "Acceptance"}, "same agent"),
    ({"batch_sha256": "0" * 64}, "a different version"),
    ({"time": "yesterday"}, "time"),
    ({"time": "2026-01-01T00:00:00"}, "time"),
    ({"time": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()}, "time"),
    ({"time": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}, "time"),
])
def test_no_card_without_a_second_agents_pass(change, why, world):
    world.pair("a.txt")
    batch = world.propose()
    with pytest.raises(OverrideError, match="waiting for"):
        world.service().card(batch.id)
    world.review(batch, **change)
    with pytest.raises(OverrideError, match=why):
        world.service().card(batch.id)


def test_an_edited_batch_or_broken_review_is_refused(world):
    batch = world.ready()
    file = world.batches / f"{batch.id}.json"
    file.write_text(file.read_text().replace("a.txt", "b.txt"))
    with pytest.raises(OverrideError, match="a different version"):
        world.service().card(batch.id)
    (world.batches / f"{batch.id}.review.json").write_text("[1]")
    with pytest.raises(OverrideError, match="could not be read"):
        world.service().card(batch.id)
    for bad in ("nope", "../x", "..\\x", "", "20260101-000000-00000000"):
        with pytest.raises(OverrideError, match="no batch"):
            world.service().card(bad)


def test_a_pair_edited_alike_before_the_card_is_not_on_it(world):
    """The second agent passed the old contents, not these."""
    batch = world.ready("a.txt", "b.txt")
    for side in ("spare", "keep"):
        (world.c / side / "a.txt").write_text("both changed the same way")
    assert "a.txt" not in world.service().card(batch.id).text


def test_system_files_are_not_offered(world):
    world.pair("a.txt")
    world.scan()
    report = world.report()
    world.cleanup.safety.os_managed = [world.c / "spare"]
    assert world.service().propose(report, "job") is None


def test_one_letter_can_hide_two_drives(world, monkeypatch):
    """A drive can be mounted in a folder, so the letter alone proves nothing."""
    world.pair("a.txt")
    world.scan()
    report = world.report()
    real = os.lstat

    def lstat(path, **kw):
        found = real(path, **kw)
        if "keep" in str(path):
            return os.stat_result([*found[:2], found.st_dev + 1, *found[3:10]])
        return found
    monkeypatch.setattr(ov.os, "lstat", lstat)
    assert world.service().propose(report, "job") is None


def test_nothing_left_to_offer(world):
    batch = world.ready()
    (world.c / "spare" / "a.txt").write_text("changed")
    with pytest.raises(OverrideError, match="no file"):
        world.service().card(batch.id)


@pytest.mark.parametrize("setting, value", [
    ("batches", None), ("batches", "/no/such/folder"), ("approver", " "), ("approver", None),
    ("floor_gb", None), ("floor_gb", 0), ("floor_gb", "ten"), ("floor_gb", True), ("never", None),
    ("never", "x"), ("rebuildable", "x"),
])
def test_everything_must_be_set_up_first(setting, value, world):
    world.pair("a.txt")
    with pytest.raises(OverrideError, match=f"override.{setting}"):
        world.propose(**{setting: value})


# ---- through the real command ----

@pytest.fixture
def command(world, tmp_path, monkeypatch, door):
    from curator.services.retire import RetireService
    monkeypatch.setattr(RetireService, "from_config", classmethod(lambda cls, c: door))
    monkeypatch.setattr(ov, "_free_gb", lambda _p: world.free)
    cfg = tmp_path / "curator.toml"
    cfg.write_text("[override]\n" + "\n".join(
        f"{k} = {json.dumps(v)}" for k, v in world.settings.items()))

    def run(*args, typed=None):
        r = CliRunner().invoke(app, ["--config", str(cfg), "--db", str(tmp_path / "cli.db"),
                                     *map(str, args)], input=typed)
        r.all = r.output + (r.stderr or "")
        return r
    world.pair("a.txt")
    assert run("scan", "local", world.c).exit_code == 0
    return run


def offer(command, world):
    r = command("cleanup", "duplicates", "--keep-under", world.c / "keep", "--blocked-job", "Big copy")
    assert r.exit_code == 0, r.all
    return r


def test_command_from_offer_to_holding(command, world):
    r = offer(command, world)
    (file,) = world.batches.glob("*.json")
    assert file.stem in r.all and "Big copy" in r.all
    assert "frees no space" in r.all
    waiting = command("cleanup", "duplicates", "--batch", file.stem, typed=f"{NAME}\n")
    assert waiting.exit_code == 1 and "waiting for" in waiting.all
    world.review(ov.Batch.load(file))
    for typed in ("\n", "someone else\n", None):
        no = command("cleanup", "duplicates", "--batch", file.stem, typed=typed)
        assert no.exit_code == 1 and "not approved" in no.all
    assert (world.c / "spare" / "a.txt").exists()
    yes = command("cleanup", "duplicates", "--batch", file.stem, typed=f"{NAME}\n")
    assert yes.exit_code == 0, yes.all
    assert "select all" not in yes.all.lower() and "future" not in yes.all.lower()
    assert held(world.holding, "spare/a.txt").exists()
    again = command("cleanup", "duplicates", "--batch", file.stem, typed=f"{NAME}\n")
    assert again.exit_code == 1 and "already used" in again.all


def test_command_is_silent_when_there_is_room(command, world):
    world.free = 500.0
    r = offer(command, world)
    assert "72" not in r.all and "override" not in r.all.lower() and "atch" not in r.all
    assert list(world.batches.iterdir()) == []


@pytest.mark.parametrize("args", [
    ("--batch", "x", "--apply"), ("--batch", "x", "--blocked-job", "j"),
    ("--blocked-job", "j", "--apply"), ("--blocked-job", "j", "--match-kind", "fuzzy"),
])
def test_command_options_that_do_not_go_together(args, command):
    assert command("cleanup", "duplicates", *args).exit_code == 2


def test_the_card_needs_a_person(command):
    assert command("--json", "cleanup", "duplicates", "--batch", "x").exit_code == 2


def test_command_says_what_is_not_set_up(command, world, tmp_path):
    (tmp_path / "curator.toml").write_text("")
    r = command("cleanup", "duplicates", "--blocked-job", "j")
    assert r.exit_code == 1 and "override.batches is not set up" in r.all


def test_drive_and_free_space_are_read_from_the_system(tmp_path):
    assert ov._free_gb(str(tmp_path)) > 0
    letter = ov._drive(str(tmp_path))
    assert re.fullmatch(r"[A-Z]:" if os.name == "nt" else "", letter)
    if os.name == "nt":
        assert ov._drive("\\\\?\\c:\\x") == ov._drive("c:/x") == "C:"
