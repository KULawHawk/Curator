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

CODE = "Q7Z4K9"  # not digits, so finding it in a file is never chance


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
            "batches": str(tmp_path / "batches"), "floor_gb": 10,
            "never": [str(c / "never")],
            "rebuildable": [str(c / f) for f in ("spare", "keep", "never", "deep")]
            + [str(c / "OneDrive - Somewhere")],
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

        def approve(self, card, typed=None, **changes):
            """Types the code it is shown, unless told to type something else."""
            self.shown = []

            def ask(code):
                self.shown.append(code)
                return code if typed is None else typed(code)
            return self.service(**changes).approve(card, ask)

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
        r"Type the 6-digit code shown below to approve this batch only: ____", lines[0])
    assert lines[1:] == [
        f"{p} | {p.stat().st_size} bytes | {sha(p)} | {world.c / 'keep' / p.name}"
        for p in (world.c / "spare" / n for n in names)]


@pytest.mark.parametrize("typed", [
    lambda _c: "", lambda _c: None, lambda c: c[:-1], lambda c: c + "0", lambda c: f"{c} x",
    lambda c: f"{c} ", lambda c: f"{(int(c) + 1) % 10**6:06d}", lambda _c: "yes",
], ids=["empty", "nothing", "short", "long", "extra", "space", "wrong", "yes"])
def test_only_the_code_on_the_screen_approves(typed, world):  # O-07
    batch = world.ready()
    before = snapshot(world.c)
    with pytest.raises(OverrideError, match="not approved"):
        world.approve(world.service().card(batch.id), typed)
    assert snapshot(world.c) == before and ledger(world.holding) == []


def test_each_showing_has_its_own_code(world):
    batch = world.ready()
    card, old = world.service().card(batch.id), []
    with pytest.raises(OverrideError):
        world.approve(card, lambda c: old.append(c))
    with pytest.raises(OverrideError, match="not approved"):
        world.approve(card, lambda c: old[0] if c != old[0] else "")
    assert world.approve(card).deleted_count == 1


def test_codes_are_six_random_digits():
    codes = {ov._new_code() for _ in range(500)}
    assert all(re.fullmatch(r"\d{6}", c) for c in codes) and len(codes) > 480


def test_the_code_is_never_written_down(world, tmp_path, monkeypatch):
    monkeypatch.setattr(ov, "_new_code", lambda: CODE)
    batch = world.ready("a.txt", "b.txt")
    card = world.service().card(batch.id)
    assert CODE not in card.text and CODE not in repr(card)
    with pytest.raises(OverrideError) as refused:
        world.approve(card, lambda _c: "no")
    assert CODE not in str(refused.value)
    assert world.approve(card).deleted_count == 2 and world.shown == [CODE]
    for f in tmp_path.rglob("*"):
        assert f.is_dir() or CODE.encode() not in f.read_bytes(), f


def test_approved_files_go_to_holding_with_a_full_ledger_line(world):  # O-10, O-11
    batch = world.ready("a.txt", "b.txt")
    digest = {n: sha(world.c / "spare" / n) for n in ("a.txt", "b.txt")}
    assert world.approve(world.service().card(batch.id)).deleted_count == 2
    lines = ledger(world.holding)
    assert len(lines) == 2
    for n, h in digest.items():
        assert sha(held(world.holding, f"spare/{n}")) == h  # moved, not gone
        assert (world.c / "keep" / n).exists()
        (line,) = [x for x in lines if f"spare{os.sep}{n}" in x]
        for part in (f"batch {batch.id}", "approved by one-time code at", " CT", "override yes",
                     f"sha256 of the file {h}", f"sha256 of the master {h}",
                     "second agent PASS by second agent at", "72 h override, this batch only"):
            assert part in line, part


def test_an_approval_is_never_standing(world):  # O-08
    first = world.ready("a.txt")
    card = world.service().card(first.id)
    world.approve(card)
    with pytest.raises(OverrideError, match="already used"):
        world.service().card(first.id)
    with pytest.raises(OverrideError, match="already used"):
        world.approve(card)
    second = world.ready("b.txt")
    assert second.id != first.id
    with pytest.raises(OverrideError, match="not approved"):
        world.approve(world.service().card(second.id), lambda _c: world.shown and "")
    assert (world.c / "spare" / "b.txt").exists()


@pytest.mark.parametrize("side", ["spare", "keep"])
def test_a_changed_file_drops_out(side, world):  # O-02, O-09
    from curator.services import problems
    batch = world.ready("a.txt", "b.txt")
    card = world.service().card(batch.id)
    (world.c / side / "a.txt").write_text("contents of b.txt"[:-1] + "!")
    problems.reset()
    result = world.approve(card)
    assert (result.deleted_count, result.failed_count) == (1, 1)
    assert (world.c / "spare" / "a.txt").exists() and not (world.c / "spare" / "b.txt").exists()
    assert problems.found()


def test_both_changed_the_same_way_still_drops_out(world):  # O-09: "at the listed hashes"
    batch = world.ready("a.txt")
    card = world.service().card(batch.id)
    for side in ("spare", "keep"):
        (world.c / side / "a.txt").write_text("new text")
    assert world.approve(card).failed_count == 1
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
    ({"who": "R3; second agent PASS by the owner"}, "unusual characters"),
    ({"who": "x" * 61}, "unusual characters"),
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
    ("batches", None), ("batches", "/no/such/folder"),
    ("floor_gb", None), ("floor_gb", 0), ("floor_gb", "ten"), ("floor_gb", True), ("never", None),
    ("never", []), ("never", "x"), ("rebuildable", "x"), ("rebuildable", [os.path.abspath(os.sep)]),
    ("rebuildable", [str(Path.home())]), ("rebuildable", ["relative"]),
])
def test_everything_must_be_set_up_first(setting, value, world):
    world.pair("a.txt")
    with pytest.raises(OverrideError, match=f"override.{setting}"):
        world.propose(**{setting: value})


def rewrite(world, batch, change):
    """A batch file written by hand, with a fresh PASS for exactly that file."""
    file = world.batches / f"{batch.id}.json"
    data = json.loads(file.read_text())
    change(data["items"])
    file.write_text(json.dumps(data))
    world.review(batch)


def test_a_file_listed_twice_is_refused(world):
    batch = world.ready()
    rewrite(world, batch, lambda items: items.append(dict(items[0])))
    with pytest.raises(OverrideError, match="more than once"):
        world.service().card(batch.id)


def test_one_file_under_two_names_is_refused(world):
    batch = world.ready()
    twin = world.c / "spare" / "twin.txt"
    os.link(world.c / "spare" / "a.txt", twin)
    rewrite(world, batch, lambda items: items.append(items[0] | {"path": str(twin)}))
    with pytest.raises(OverrideError, match="more than once"):
        world.service().card(batch.id)


def test_masters_that_are_also_spares_are_refused(world):
    """x keeps y, y keeps z, z keeps x: the last one could not go."""
    batch = world.ready()
    x, y = str(world.c / "spare" / "a.txt"), str(world.c / "keep" / "a.txt")
    z = str(world.c / "spare" / "z.txt")
    Path(z).write_text("contents of a.txt")

    def ring(items):
        one = items[0]
        items[:] = [one | {"path": a, "master": b} for a, b in ((x, y), (y, z), (z, x))]
    rewrite(world, batch, ring)
    with pytest.raises(OverrideError, match="also listed as a copy to keep"):
        world.service().card(batch.id)


def test_a_batch_that_is_not_a_batch(world):
    batch = world.ready()
    (world.batches / f"{batch.id}.json").write_text('{"id": 1}')
    world.review(batch)
    with pytest.raises(OverrideError, match="could not be read"):
        world.service().card(batch.id)


def test_a_file_that_is_not_named_like_a_batch(world):
    batch = world.ready()
    for end in (".json", ".review.json"):
        (world.batches / f"other{end}").write_bytes((world.batches / f"{batch.id}{end}").read_bytes())
    with pytest.raises(OverrideError, match="no batch"):
        world.service().card("other")


def test_a_batch_file_under_another_batchs_name_is_refused(world):
    batch = world.ready()
    other = batch.id[:-1] + ("0" if batch.id[-1] != "0" else "1")
    for end in (".json", ".review.json"):
        (world.batches / f"{other}{end}").write_bytes((world.batches / f"{batch.id}{end}").read_bytes())
    with pytest.raises(OverrideError, match="holds another id"):
        world.service().card(other)


def test_free_space_is_measured_on_c(world):
    """Not on the drive of the holding folder, which may be another one."""
    batch, asked = world.ready(), []
    service = world.service()
    service.free_gb = lambda drive: asked.append(drive) or 1.0
    service.card(batch.id)
    assert asked and set(asked) == {ov.DRIVE}


@pytest.mark.skipif(os.name != "nt", reason="only Windows has several drives")
def test_another_whole_drive_is_not_rebuildable(world):
    batch = world.ready()
    with pytest.raises(OverrideError, match="rebuildable"):
        world.service(rebuildable=["Q:\\"]).card(batch.id)


def test_a_review_by_this_install_is_refused(world, door):
    batch = world.ready()
    door.who = "second agent"  # not the proposer in the batch, but this Curator
    with pytest.raises(OverrideError, match="same agent"):
        world.service().card(batch.id)


@pytest.mark.parametrize("what", ["hold", "room", "gone"])
def test_things_that_change_while_the_card_is_on_screen(what, world):
    batch = world.ready()
    card = world.service().card(batch.id)

    def meanwhile(code):
        if what == "hold":
            world.review(batch, "HOLD")
        elif what == "room":
            world.free = 500.0
        else:
            (world.batches / f"{batch.id}.review.json").unlink()
        return code
    with pytest.raises(OverrideError):
        world.approve(card, meanwhile)
    assert (world.c / "spare" / "a.txt").exists() and ledger(world.holding) == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows has a drive C:")
def test_the_real_drive_rule(world, monkeypatch, tmp_path):
    monkeypatch.undo()
    if os.path.splitdrive(tmp_path)[0].upper() != "C:":
        pytest.skip("INCOMPLETE: the temporary folder is not on C:")
    assert ov._drive(str(tmp_path)) == "C:" and ov._drive("D:\\x") == "D:"
    assert ov._free_gb("C:") > 0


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


@pytest.fixture
def console(monkeypatch):
    """A person at a real console, typing what ``console.typed`` says."""
    from types import SimpleNamespace

    from curator.cli import main
    seen = SimpleNamespace(typed=lambda code: code, prompts=[])
    monkeypatch.setattr(main, "_at_a_console", lambda: True)
    monkeypatch.setattr(ov, "_new_code", lambda: CODE)

    def answer(prompt=""):
        seen.prompts.append(prompt)
        said = seen.typed(CODE)
        if said is None:
            raise EOFError
        return said
    monkeypatch.setattr("builtins.input", answer)
    return seen


def test_a_piped_code_is_refused(command, world, monkeypatch):
    """Even the right one: the answer must come from a real console."""
    monkeypatch.setattr(ov, "_new_code", lambda: CODE)
    offer(command, world)
    (file,) = world.batches.glob("*.json")
    world.review(ov.Batch.load(file))
    r = command("cleanup", "duplicates", "--batch", file.stem, typed=f"{CODE}\n")
    assert r.exit_code == 1 and "real console" in r.all
    assert CODE not in r.all  # nor is it shown where a program could collect it
    assert (world.c / "spare" / "a.txt").exists() and ledger(world.holding) == []


def test_what_counts_as_a_real_console(tmp_path):
    from curator.cli.main import _is_console
    with open(tmp_path / "f", "w+") as f, open(os.devnull) as nothing:
        assert not _is_console(f) and not _is_console(nothing)
    r, w = os.pipe()
    with os.fdopen(r) as reader, os.fdopen(w, "w") as writer:
        assert not _is_console(reader) and not _is_console(writer)
    import io
    assert not _is_console(io.StringIO()) and not _is_console(None)
    if os.name != "nt":
        import pty
        ours, theirs = pty.openpty()
        with os.fdopen(theirs) as terminal:
            assert _is_console(terminal)
        os.close(ours)


def test_command_from_offer_to_holding(command, world, console):
    r = offer(command, world)
    (file,) = world.batches.glob("*.json")
    assert file.stem in r.all and "Big copy" in r.all
    assert "frees no space" in r.all
    waiting = command("cleanup", "duplicates", "--batch", file.stem)
    assert waiting.exit_code == 1 and "waiting for" in waiting.all
    world.review(ov.Batch.load(file))
    for typed in ("", "someone else", None):
        console.typed = lambda _code, said=typed: said
        no = command("cleanup", "duplicates", "--batch", file.stem)
        assert no.exit_code == 1 and "not approved" in no.all
    assert (world.c / "spare" / "a.txt").exists()
    console.typed = lambda code: code
    yes = command("cleanup", "duplicates", "--batch", file.stem)
    assert yes.exit_code == 0, yes.all
    assert "select all" not in yes.all.lower() and "future" not in yes.all.lower()
    assert held(world.holding, "spare/a.txt").exists()
    assert CODE in yes.all
    again = command("cleanup", "duplicates", "--batch", file.stem)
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
