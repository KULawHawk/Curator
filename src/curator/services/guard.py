"""Which files Curator must never open, and the check every part of it asks.

Two private files say what is guarded: ``guard_names.tsv`` (rules about names)
and ``protected_folders.txt`` (whole folders). They live in a folder named by
``--guard-dir`` or ``CURATOR_GUARD_DIR``. There is no default folder and no
built-in list: if either file is missing or wrong, nothing is read.

While ``build_policy.HOLD`` is on, nothing is read either way.

The guard also keeps Curator inside the folders the owner approved
(:mod:`curator.services.approved`): one list for what may be listed, one for
what may also be opened.

Messages carry a rule's id, never the name it matched.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from curator import build_policy
from curator.services import problems
from curator.services.approved import Approved, canon, inside, real as resolved

NAMES_FILE = "guard_names.tsv"
FOLDERS_FILE = "protected_folders.txt"
ENV_VAR = "CURATOR_GUARD_DIR"
ROOTS_ENV = "CURATOR_ROOTS_FILE"
HASH_ROOTS_ENV = "CURATOR_HASH_ROOTS_FILE"

PROTECTED = "protected-folder"
PDF = "pdf-needs-permission"
NOT_APPROVED = "not in an approved folder"
NAMES_ONLY = "approved for names only"

_COLUMNS = ["rule_id", "kind", "value", "applies_to", "note"]
_FORMAT_LINE = "# guard-format: 1"
_VERSION_PREFIX = "# list-version:"


class GuardError(RuntimeError):
    """The guard cannot vouch for anything, so Curator must stop."""


class GuardedPathError(PermissionError):
    """One path is guarded. ``rule`` says why; the name is left out."""

    def __init__(self, rule: str) -> None:
        super().__init__(f"not allowed ({rule})")
        self.rule = rule


def normalise(name: str) -> str:
    return re.sub(r"[^0-9a-z]", "", unicodedata.normalize("NFKC", name).lower())


def tokens(name: str) -> set[str]:
    split = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", unicodedata.normalize("NFKC", name))
    return set(re.split(r"[^0-9a-z]+", split.lower())) - {""}


@dataclass(frozen=True)
class Rule:
    rule_id: str
    kind: str
    value: str
    applies_to: str

    def matches(self, name: str, is_dir: bool) -> bool:
        if self.applies_to != "any" and is_dir != (self.applies_to == "dir"):
            return False
        low = name.lower()
        if self.kind == "substr":
            return self.value in normalise(name)
        if self.kind == "token":
            return self.value == normalise(name) or self.value in tokens(name)
        if self.kind == "ext":
            return os.path.splitext(low)[1] == self.value
        if self.kind == "prefix":
            return low.startswith(self.value)
        if self.kind == "glob":
            return fnmatch.fnmatchcase(low, self.value)
        if self.kind in ("dir", "any"):  # a folder name, and everything under it
            return is_dir and normalise(name) == normalise(self.value)
        return low == self.value  # name_exact


# kind -> (where it may apply, what its value must look like)
_KINDS = {
    "substr": ({"any", "dir", "file"}, lambda v: v == normalise(v)),
    "token": ({"any", "dir", "file"}, lambda v: v == normalise(v)),
    "ext": ({"file"}, lambda v: len(v) > 1 and v[0] == "." and v == v.lower()),
    "prefix": ({"file"}, lambda v: v == v.lower()),
    "glob": ({"any", "dir", "file"}, lambda v: v == v.lower()),
    "dir": ({"any", "dir"}, lambda v: bool(normalise(v))),
    "any": ({"any", "dir"}, lambda v: bool(normalise(v))),
    "name_exact": ({"dir"}, lambda v: v == v.lower()),
}


def parse_rules(text: str) -> tuple[str, tuple[Rule, ...]]:
    """Return ``(list_version, rules)`` or raise :class:`GuardError`.

    Any problem rejects the whole file. The message gives the line number and
    the problem, never the value.
    """
    def bad(n: int, what: str) -> GuardError:
        return GuardError(f"{NAMES_FILE} line {n}: {what}")

    lines = [ln.removesuffix("\r") for ln in text.split("\n")]
    if lines[0] != _FORMAT_LINE:
        raise bad(1, f"must be {_FORMAT_LINE!r}")
    if len(lines) < 2 or not lines[1].startswith(_VERSION_PREFIX):
        raise bad(2, f"must start {_VERSION_PREFIX!r}")
    version = lines[1].removeprefix(_VERSION_PREFIX).strip()
    if not version:
        raise bad(2, "the list version is empty")
    rows = [
        (n, ln.split("\t")) for n, ln in enumerate(lines[2:], 3)
        if ln.strip() and not ln.startswith("#")
    ]
    if not rows or rows[0][1] != _COLUMNS:
        raise bad(rows[0][0] if rows else len(lines), "the column names are missing or wrong")
    rules: dict[str, Rule] = {}
    for n, row in rows[1:]:
        if len(row) != len(_COLUMNS):
            raise bad(n, "wrong number of columns")
        rule_id, kind, value, applies_to, _note = row
        if not re.fullmatch(r"[A-Za-z0-9_-]+", rule_id):
            raise bad(n, "bad rule_id")
        if rule_id in rules:
            raise bad(n, "rule_id used twice")
        if kind not in _KINDS:
            raise bad(n, "unknown kind")
        places, looks_right = _KINDS[kind]
        if applies_to not in places:
            raise bad(n, "bad applies_to for this kind")
        if not value or value != value.strip() or not looks_right(value):
            raise bad(n, "the value is not in the form this kind needs")
        rules[rule_id] = Rule(rule_id, kind, value, applies_to)
    if not rules:
        raise GuardError(f"{NAMES_FILE}: no rules")
    return version, tuple(rules.values())


@dataclass
class Guard:
    rules: tuple[Rule, ...]
    protected: tuple[str, ...]
    """Canonical folder paths."""
    version: str
    sha256: str
    pdf_allowed: bool = False
    roots: Approved = Approved()
    """What may be listed."""
    hash_roots: Approved = Approved()
    """What may also be opened."""
    skipped: Counter = field(default_factory=Counter)
    """How many paths each rule kept out, for the run's report."""

    # ---- loading ----

    @classmethod
    def load(
        cls,
        folder: str | os.PathLike[str],
        *,
        pdf_allowed: bool = False,
        roots_file: str | os.PathLike[str] | None = None,
        hash_roots_file: str | os.PathLike[str] | None = None,
    ) -> "Guard":
        folder = Path(folder)
        _check_location(folder)
        raw = _read(folder / NAMES_FILE)
        try:
            version, rules = parse_rules(raw.decode("utf-8"))
        except UnicodeDecodeError as e:
            raise GuardError(f"{NAMES_FILE} is not UTF-8") from e
        guard = cls(rules, (), version, hashlib.sha256(raw).hexdigest(), pdf_allowed)
        guard.protected = guard._parse_folders(_read(folder / FOLDERS_FILE))
        guard.roots = guard._approved(roots_file)
        guard.hash_roots = guard._approved(hash_roots_file)
        return guard

    def _approved(self, listing: str | os.PathLike[str] | None) -> Approved:
        if not listing:
            return Approved()
        try:
            return Approved.parse(_read(Path(listing)).decode("utf-8"), self.guarded)
        except UnicodeDecodeError as e:
            raise GuardError("A list of approved folders is not UTF-8") from e

    def _parse_folders(self, raw: bytes) -> tuple[str, ...]:
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as e:
            raise GuardError(f"{FOLDERS_FILE} is not UTF-8") from e
        out = []
        for n, line in enumerate(lines, 1):
            line = line.strip()
            if not line:
                continue
            optional = line.startswith("?")
            path = line[1:].strip() if optional else line
            if not os.path.isabs(path):
                raise GuardError(f"{FOLDERS_FILE} line {n}: not a full path")
            if optional:
                # Allowed only for a folder name the name rules guard anyway,
                # so the name itself never has to appear in this code.
                if self.name_rule(re.split(r"[\\/]", path.rstrip("\\/"))[-1], True) is None:
                    raise GuardError(f"{FOLDERS_FILE} line {n}: this folder cannot be optional")
            elif not os.path.isdir(path):
                raise GuardError(f"{FOLDERS_FILE} line {n}: not an existing folder")
            out.append(canon(path))
        if not out:
            raise GuardError(f"{FOLDERS_FILE}: no folders")
        return tuple(out)

    # ---- asking ----

    def name_rule(self, name: str, is_dir: bool) -> str | None:
        return next((r.rule_id for r in self.rules if r.matches(name, is_dir)), None)

    def blocks(self, path: str | os.PathLike[str], is_dir: bool | None = None) -> str | None:
        """Why Curator may not even list ``path``, or None if it may."""
        rule = self.guarded(path, is_dir)
        if rule is None and not self.roots.covers(canon(path)):
            return NOT_APPROVED
        return rule

    def guarded(self, path: str | os.PathLike[str], is_dir: bool | None = None) -> str | None:
        """The rule that guards ``path``, or None. Tests every part of it,
        both as written and with links resolved."""
        text = os.path.abspath(path)
        if is_dir is None:
            is_dir = os.path.isdir(text)
        real = resolved(text)
        for p in dict.fromkeys((os.fspath(path), text, real)):
            parts = [x for x in re.split(r"[\\/]", p) if x]
            for i, part in enumerate(parts):
                rule = self.name_rule(part, is_dir or i < len(parts) - 1)
                if rule:
                    return rule
        place = os.path.normcase(real)
        return PROTECTED if any(inside(place, f) for f in self.protected) else None

    def open_rule(self, path: str | os.PathLike[str]) -> str | None:
        """Why ``path`` may not be opened. Stricter than :meth:`blocks`: the
        owner must have approved reading, and PDFs need this run's permission."""
        rule = self.blocks(path, is_dir=False)
        if rule is None and not self.hash_roots.covers(canon(path)):
            return NAMES_ONLY
        if rule is None and not self.pdf_allowed and os.fspath(path).lower().endswith(".pdf"):
            return PDF
        return rule

    def require(self, path: str | os.PathLike[str]) -> None:
        """Raise :class:`GuardedPathError` unless the file may be opened."""
        rule = self.open_rule(path)
        if rule:
            self.skipped[rule] += 1
            raise GuardedPathError(rule)

    def refuse(self, path: str | os.PathLike[str], is_dir: bool | None = None) -> None:
        """Raise if ``path`` is guarded. For steps that do not read contents."""
        rule = self.blocks(path, is_dir)
        if rule:
            self.skipped[rule] += 1
            raise GuardedPathError(rule)

    def require_all(self, path: str | os.PathLike[str]) -> None:
        """:meth:`require` for a file, or for everything inside a folder."""
        if os.path.islink(path) or not os.path.isdir(path):
            self.require(path)
            return
        for folder, _dirs, files, hidden in self.walk(path):
            if hidden:
                raise GuardedPathError("something inside this folder is guarded")
            for name in files:
                self.require(os.path.join(folder, name))

    def children(self, folder: Path) -> list[Path]:
        """What is directly inside ``folder``, without the guarded parts."""
        out = []
        for child in folder.iterdir():
            rule = self.blocks(child)
            if rule:
                self.skipped[rule] += 1
            else:
                out.append(child)
        return out

    def files(self, root: Path, *, recursive: bool = True) -> Iterator[Path]:
        """Every allowed name that is not a folder, in or under ``root``.
        ``root`` may also be one approved file."""
        if root.is_file():
            self.refuse(root)
            yield root
            return
        for folder, _dirs, names, _hidden in self.walk(root):
            for name in names:
                yield Path(folder) / name
            if not recursive:
                return

    def walk(
        self, root: str | os.PathLike[str],
    ) -> Iterator[tuple[str, list[str], list[str], int]]:
        """``os.walk`` without the guarded parts.

        Yields ``(folder, subfolders, files, hidden)``. ``hidden`` counts what
        was left out of that folder, so nothing mistakes it for empty.
        """
        rule = self.blocks(root, is_dir=True)
        if rule:
            raise GuardedPathError(rule)

        def keep(folder: str, name: str, is_dir: bool) -> bool:
            path = os.path.join(folder, name)
            rule = self.name_rule(name, is_dir)
            if rule is None and (is_dir or os.path.islink(path)):
                rule = self.blocks(path, is_dir)
            if rule:
                self.skipped[rule] += 1
            return rule is None

        def unreadable(e: OSError) -> None:
            problems.unless_gone(problems.FOLDER, e.filename, e)

        for folder, dirs, files in os.walk(root, onerror=unreadable):
            total = len(dirs) + len(files)
            dirs[:] = [d for d in dirs if keep(folder, d, True)]
            files = [f for f in files if keep(folder, f, False)]
            yield folder, list(dirs), files, total - len(dirs) - len(files)


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as e:
        raise GuardError(f"{path.name} could not be read ({type(e).__name__})") from e


def _check_location(folder: Path) -> None:
    """The private lists must not sit where they could be published or synced."""
    if not folder.is_absolute() or not folder.is_dir():
        raise GuardError("The guard folder is not an existing folder with a full path.")
    here = Path(resolved(folder))
    for p in (here, *here.parents):
        if (p / ".git").exists():
            raise GuardError("The guard folder is inside a Git repository. Move it out.")
        if p.name.lower().startswith("onedrive"):
            raise GuardError("The guard folder is inside OneDrive. Move it out.")
    if Path(__file__).resolve().parents[1] in (here, *here.parents):
        raise GuardError("The guard folder is inside Curator's own folder. Move it out.")


# ---------------------------------------------------------------------------
# The one guard this process uses
# ---------------------------------------------------------------------------

_current: Guard | GuardError = GuardError("The guard has not been set up.")


def set_up(
    folder: str | os.PathLike[str] | None = None,
    *,
    pdf_allowed: bool = False,
    roots_file: str | os.PathLike[str] | None = None,
    hash_roots_file: str | os.PathLike[str] | None = None,
) -> None:
    """Load the guard for this process. Called by ``build_runtime``.

    A failure is kept, not raised, so ``curator doctor`` can still report it;
    anything that would touch a file gets it from :func:`current`.
    """
    global _current
    folder = folder or os.environ.get(ENV_VAR)
    try:
        if not folder:
            raise GuardError(f"No guard folder is set. Use --guard-dir or {ENV_VAR}.")
        _current = Guard.load(
            folder, pdf_allowed=pdf_allowed,
            roots_file=roots_file or os.environ.get(ROOTS_ENV),
            hash_roots_file=hash_roots_file or os.environ.get(HASH_ROOTS_ENV),
        )
    except GuardError as e:
        _current = e


def current() -> Guard:
    """The guard, or :class:`GuardError` if files may not be touched at all."""
    if build_policy.HOLD:
        raise GuardError(build_policy.HOLD_MESSAGE)
    if isinstance(_current, GuardError):
        raise GuardError(f"{_current} Nothing was read.")
    return _current


def status() -> str:
    """For ``curator doctor``. Counts and line numbers only, no paths."""
    if isinstance(_current, GuardError):
        return f"not ready: {_current}"
    g = _current
    return (
        f"list {g.version}, {len(g.rules)} rules, {len(g.protected)} protected "
        f"folders, sha256 {g.sha256}"
        + "".join(
            f"\n  {label} {len(a)} approved" + "".join(f"\n    refused {r}" for r in a.refused)
            for label, a in (("to list:  ", g.roots), ("to open:  ", g.hash_roots))
        )
    )
