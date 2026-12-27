"""Helpers for the removal/overwrite acceptance tests. Made-up files only.

``build`` passes ``retire=`` only when the class under test accepts it, so the
same tests can be run against an older checkout to prove they catch the old
behavior (each one must FAIL there).
"""
from __future__ import annotations

import hashlib
import inspect
import os
import textwrap
from pathlib import Path

import pytest

FAKE_TOOL = textwrap.dedent('''
    """Stand-in for safe_retire.py: same command line, same exit codes."""
    import argparse, datetime, hashlib, os, pathlib, sys
    p = argparse.ArgumentParser()
    p.add_argument("path"); p.add_argument("--who"); p.add_argument("--why")
    p.add_argument("--cost"); p.add_argument("--holding-root"); p.add_argument("--base")
    a = p.parse_args()
    root = pathlib.Path(a.holding_root)
    code_file = root / "EXIT_CODE"
    if code_file.exists():
        print("FAKE: forced exit"); sys.exit(int(code_file.read_text()))
    src = pathlib.Path(a.path)
    dst = root / "held" / src.relative_to(a.base)
    n = 1
    while os.path.lexists(dst):
        n += 1; dst = dst.with_name(src.name + f".{n}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dst)
    sha = hashlib.sha256(dst.read_bytes()).hexdigest() if dst.is_file() else "-"
    with open(root / "LEDGER.md", "a", encoding="utf-8") as f:
        f.write(f"- {src} | {sha} | {a.who} | {a.why} | {a.cost} | review: PENDING\\n")
    print(f"HELD {dst}")
''').strip() + "\n"


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def snapshot(root: Path) -> dict[str, str]:
    """Every entry under root, with a content hash for files."""
    out = {}
    for p in sorted(root.rglob("*")):
        out[p.relative_to(root).as_posix()] = (
            "link" if p.is_symlink() else "dir" if p.is_dir() else sha(p)
        )
    return out


def build(cls, *args, retire=None, **kw):
    if "retire" in inspect.signature(cls.__init__).parameters:
        kw["retire"] = retire
    return cls(*args, **kw)


@pytest.fixture(autouse=True)
def private_trash(tmp_path, monkeypatch):
    """If anything still uses the OS trash on Linux, it lands here."""
    d = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(d))
    return d / "Trash"


@pytest.fixture(autouse=True)
def temp_is_an_ordinary_folder(monkeypatch):
    """Windows keeps its temp folder inside AppData, which Curator only moves
    files out of with ``--include-caution``."""
    monkeypatch.setattr("curator.services.safety.get_default_app_data_paths", lambda: [])


@pytest.fixture
def box(tmp_path):
    d = tmp_path / "box"
    d.mkdir()
    return d


@pytest.fixture
def holding(tmp_path):
    d = tmp_path / "holding"
    d.mkdir()
    return d


@pytest.fixture
def door(tmp_path, holding):
    """A configured removal door.

    Uses the stand-in tool, or the real safe_retire when
    ``CURATOR_TEST_SAFE_RETIRE`` gives its path. The real one is private and
    is never added to this repository.
    """
    try:
        from curator.services.retire import RetireService
    except ImportError:
        return None  # older checkout
    tool = tmp_path / "safe_retire.py"
    real = os.environ.get("CURATOR_TEST_SAFE_RETIRE")
    tool.write_text(
        Path(real).read_text(encoding="utf-8") if real else FAKE_TOOL,
        encoding="utf-8", newline="",
    )
    return RetireService(
        tool_path=tool, holding_root=holding, base=tmp_path, who="acceptance",
        expected_sha256=sha(tool),
    )


def use_stand_in(door) -> None:
    if door is not None:
        door.tool_path.write_text(FAKE_TOOL, encoding="utf-8")
        door.expected_sha256 = sha(door.tool_path)


@pytest.fixture
def broken_door(door, holding):
    """The tool runs but always reports 'ledger failed' (exit 4)."""
    use_stand_in(door)
    (holding / "EXIT_CODE").write_text("4")
    return door


def ledger(holding: Path) -> list[str]:
    f = holding / "LEDGER.md"
    lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    return [ln for ln in lines if ln.startswith("- ")]


def held(holding: Path, tail: str) -> Path:
    """Where the tool filed the item whose old path ended in ``tail``."""
    (found,) = [p for p in holding.rglob("*") if p.as_posix().endswith("/" + tail)]
    return found
