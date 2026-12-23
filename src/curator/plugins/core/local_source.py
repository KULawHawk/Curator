"""Local filesystem source plugin.

DESIGN.md §6.3.

This is Curator's first source plugin. It implements the source contract
(:mod:`curator.plugins.hookspecs`, "source plugin contract" section) for
``source_id`` values that start with ``"local"``.

Conventions:
    * ``file_id`` is the absolute filesystem path as a string.
    * ``inode`` is captured in :class:`FileInfo.extras` for hardlink
      detection by the hash pipeline.
    * ``ignore`` patterns in the source config use glob syntax matched
      against any path component (e.g. ``"node_modules"`` matches a
      directory named ``node_modules`` anywhere in the path).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any, Iterator

from loguru import logger

from curator.models.types import (
    ChangeEvent,
    ChangeKind,
    FileInfo,
    FileStat,
    SourcePluginInfo,
)
from curator.plugins.hookspecs import hookimpl
from curator.services import guard, problems
from curator.services.retire import RetireError, RetireService
from curator.services.scratch import NewFile, rename_no_clobber

if TYPE_CHECKING:
    from curator.storage.repositories.source_repo import SourceRepository


SOURCE_TYPE = "local"


def _matches_ignore(path: Path, patterns: list[str]) -> bool:
    """Return True if any path component matches any pattern.

    Patterns use glob syntax (Path.match). We test against the basename
    of every parent up to (and including) ``path`` itself, so a pattern
    like ``"__pycache__"`` matches at any depth.
    """
    for pattern in patterns:
        # Match against the file's basename
        if path.name == pattern or path.match(pattern):
            return True
        # Match against any ancestor's basename
        for parent in path.parents:
            if parent.name == pattern or parent.match(pattern):
                return True
    return False


def _stat_to_file_stat(file_id: str, stat_result: os.stat_result) -> FileStat:
    return FileStat(
        file_id=file_id,
        size=stat_result.st_size,
        mtime=datetime.fromtimestamp(stat_result.st_mtime),
        ctime=datetime.fromtimestamp(stat_result.st_ctime),
        inode=stat_result.st_ino,
    )


class Plugin:
    """LocalFSSource plugin.

    All hook methods short-circuit (return ``None``) when the
    ``source_id`` doesn't belong to this plugin, so other source plugins
    registered for ``"gdrive"``, ``"onedrive"``, etc. won't conflict.

    Source ownership (v1.6.4+):
    The plugin claims a ``source_id`` if EITHER:
      1. The source_id matches the legacy convention ("local" or
         "local:<name>"), OR
      2. The source_id is registered in Curator's sources table with
         ``source_type='local'`` (looked up via the injected
         :attr:`_source_repo`).

    Rule 2 was added in v1.6.4 to fix a longstanding limitation: users
    creating sources via ``curator sources add my_custom_id --type local``
    could register the source but no plugin would dispatch scans to it.
    The injection follows the same pattern established for gdrive in
    v1.5.1 (:meth:`set_source_repo`).
    """

    SOURCE_TYPE = SOURCE_TYPE

    def __init__(self) -> None:
        # v1.6.4: source_repo is injected during build_runtime() so we
        # can look up source_type for arbitrary source_ids. Pre-injection
        # we fall back to legacy prefix-matching.
        self._source_repo: "SourceRepository | None" = None
        # Until build_runtime() injects a configured one, deletes are refused.
        self._retire = RetireService()

    def set_retire(self, retire: RetireService) -> None:
        """Inject the removal door. Called by ``build_runtime``."""
        self._retire = retire

    def set_source_repo(self, source_repo: "SourceRepository") -> None:
        """Inject the source_repo for source_type lookup (v1.6.4).

        Called by ``build_runtime`` once the source_repo is constructed.
        Mirrors the v1.5.1 injection added for gdrive_source.

        Without injection: ``_owns()`` only recognizes source_ids that
        match the conventional ``"local"`` or ``"local:<name>"`` prefix.
        Custom source_ids registered via ``sources add my_id --type local``
        would be rejected with 'No source plugin registered'.

        With injection: ``_owns()`` additionally queries the sources
        table for source_type='local', so any source registered with
        ``--type local`` is scannable regardless of its source_id.
        """
        self._source_repo = source_repo

    # ---- registration ----

    @hookimpl
    def curator_source_register(self) -> SourcePluginInfo:
        return SourcePluginInfo(
            source_type=SOURCE_TYPE,
            display_name="Local Filesystem",
            requires_auth=False,
            supports_watch=True,  # via watchfiles, Phase Beta
            supports_write=True,  # v0.40 — atomic via tempfile + os.replace
            config_schema={
                "type": "object",
                "properties": {
                    "roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Absolute paths to scan",
                    },
                    "ignore": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Glob patterns for paths to skip",
                    },
                },
                "required": ["roots"],
            },
        )

    # ---- enumeration ----

    @hookimpl
    def curator_source_enumerate(
        self,
        source_id: str,
        root: str,
        options: dict[str, Any],
    ) -> Iterator[FileInfo] | None:
        if not self._owns(source_id):
            return None
        return self._iter(source_id, root, options)

    def _iter(self, source_id: str, root: str, options: dict[str, Any]) -> Iterator[FileInfo]:
        ignore_patterns: list[str] = list(options.get("ignore", []))
        root_path = Path(root)
        if not root_path.exists():
            return
        for path in guard.current().files(root_path):
            try:
                if _matches_ignore(path, ignore_patterns):
                    continue
                stat = path.stat()
            except FileNotFoundError:
                continue  # gone since it was listed, or a link to nothing
            except OSError as e:
                problems.note("a file's details could not be read", where=path, error=e)
                continue
            if not S_ISREG(stat.st_mode):
                continue

            yield FileInfo(
                file_id=str(path),
                path=str(path),
                size=stat.st_size,
                mtime=datetime.fromtimestamp(stat.st_mtime),
                ctime=datetime.fromtimestamp(stat.st_ctime),
                is_directory=False,
                extras={"inode": stat.st_ino},
            )

    # ---- read / stat ----

    @hookimpl
    def curator_source_read_bytes(
        self,
        source_id: str,
        file_id: str,
        offset: int,
        length: int,
    ) -> bytes | None:
        if not self._owns(source_id):
            return None
        try:
            guard.current().require(file_id)
            with open(file_id, "rb") as f:
                f.seek(offset)
                return f.read(length)
        except OSError:
            return None

    @hookimpl
    def curator_source_stat(self, source_id: str, file_id: str) -> FileStat | None:
        if not self._owns(source_id):
            return None
        path = Path(file_id)
        try:
            guard.current().refuse(path)
            return _stat_to_file_stat(file_id, path.stat())
        except OSError:
            return None

    # ---- mutations ----

    @hookimpl
    def curator_source_move(
        self,
        source_id: str,
        file_id: str,
        new_path: str,
    ) -> FileInfo | None:
        if not self._owns(source_id):
            return None
        old_path = Path(file_id)
        new_path_obj = Path(new_path)
        guard.current().refuse(old_path)
        guard.current().refuse(new_path_obj)
        new_path_obj.parent.mkdir(parents=True, exist_ok=True)
        rename_no_clobber(old_path, new_path_obj)
        # Return updated FileInfo for the new location
        stat = new_path_obj.stat()
        return FileInfo(
            file_id=str(new_path_obj),
            path=str(new_path_obj),
            size=stat.st_size,
            mtime=datetime.fromtimestamp(stat.st_mtime),
            ctime=datetime.fromtimestamp(stat.st_ctime),
            is_directory=False,
            extras={"inode": stat.st_ino},
        )

    @hookimpl
    def curator_source_rename(
        self,
        source_id: str,
        file_id: str,
        new_name: str,
        *,
        overwrite: bool = False,
    ) -> FileInfo | None:
        """Rename a local file within its current parent (v1.4.0+).

        Raises ``FileExistsError`` if a sibling with ``new_name`` exists.
        ``overwrite=True`` does not change that: Curator never replaces a file.
        """
        if not self._owns(source_id):
            return None
        old_path = Path(file_id)
        new_path = old_path.parent / new_name
        guard.current().refuse(old_path)
        guard.current().refuse(new_path)
        rename_no_clobber(old_path, new_path)
        stat = new_path.stat()
        return FileInfo(
            file_id=str(new_path),
            path=str(new_path),
            size=stat.st_size,
            mtime=datetime.fromtimestamp(stat.st_mtime),
            ctime=datetime.fromtimestamp(stat.st_ctime),
            is_directory=False,
            extras={"inode": stat.st_ino},
        )

    @hookimpl
    def curator_source_delete(
        self,
        source_id: str,
        file_id: str,
        to_trash: bool,
    ) -> bool | None:
        if not self._owns(source_id):
            return None
        if not to_trash:
            logger.error("permanent delete is not available: {p} left alone", p=file_id)
            return False
        try:
            self._retire.retire(
                file_id, why="moved or replaced by Curator", cost="copy checked by the caller",
            )
        except (RetireError, OSError) as e:
            logger.error("not confirmed held: {p}: {e}", p=file_id, e=e)
            return False
        return True

    @hookimpl
    def curator_source_write(
        self,
        source_id: str,
        parent_id: str,
        name: str,
        data: bytes,
        *,
        mtime: datetime | None = None,
        overwrite: bool = False,
    ) -> FileInfo | None:
        """Create a new file at ``parent_id / name`` atomically.

        The file is built privately, then published under its name, so a
        partial write never shows. Raises ``FileExistsError`` if the name is
        taken; ``overwrite=True`` does not change that.
        """
        if not self._owns(source_id):
            return None

        parent_path = Path(parent_id)
        guard.current().refuse(parent_path / name, is_dir=False)
        if not parent_path.exists():
            parent_path.mkdir(parents=True, exist_ok=True)
        elif not parent_path.is_dir():
            raise OSError(
                f"local source write: parent_id {parent_id!r} is not a directory"
            )

        target = parent_path / name
        if target.exists():  # quick answer; publish() checks again
            raise FileExistsError(f"local source write: {target} already exists")

        with NewFile(target) as new:
            new.path.write_bytes(data)
            if mtime is not None:
                ts = mtime.timestamp()
                os.utime(new.path, (ts, ts))
            new.publish()

        # Return the FileInfo for the newly-written file.
        stat = target.stat()
        return FileInfo(
            file_id=str(target),
            path=str(target),
            size=stat.st_size,
            mtime=datetime.fromtimestamp(stat.st_mtime),
            ctime=datetime.fromtimestamp(stat.st_ctime),
            is_directory=False,
            extras={"inode": stat.st_ino},
        )

    # ---- helpers ----

    def _owns(self, source_id: str) -> bool:
        """Return True if this plugin owns the given source_id.

        Two checks (in order):
        1. Legacy convention: source_id is ``"local"`` or starts with
           ``"local:"`` (multi-root setups).
        2. Database lookup (v1.6.4+): source_id is registered in the
           sources table with ``source_type='local'``. Only runs if
           :attr:`_source_repo` has been injected (it always is during
           normal CLI / GUI / MCP operation).

        Test contexts that construct the plugin directly without going
        through build_runtime will see only check #1 active, matching
        pre-v1.6.4 behavior.
        """
        if source_id == SOURCE_TYPE or source_id.startswith(f"{SOURCE_TYPE}:"):
            return True
        if self._source_repo is not None:
            try:
                source = self._source_repo.get(source_id)
                if source is not None and source.source_type == SOURCE_TYPE:
                    return True
            except Exception:  # noqa: BLE001 -- defensive boundary
                # Don't let a transient DB issue make scans fail with
                # 'No source plugin registered' when prefix matching
                # alone might still work. Caller will get a normal
                # error from the underlying hookimpl if we return False.
                pass
        return False
