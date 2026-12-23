"""CLI runtime container.

DESIGN.md §11.

Wires together DB + plugin manager + all repositories + all services.
The CLI's ``@app.callback()`` builds one of these (via
:func:`build_runtime`) and stashes it in ``ctx.obj`` so commands can
pull anything they need from one place.

This is the same wiring the future REST API and GUI will need; we keep
it CLI-adjacent for Phase Alpha because that's the only consumer.
Phase Gamma will likely promote this to ``curator.runtime``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pluggy
from loguru import logger

from curator.config import Config
from curator.plugins import get_plugin_manager
from curator.services import (
    AuditService,
    BundleService,
    ClassificationService,
    CleanupService,
    DocumentService,
    HashPipeline,
    LineageService,
    MigrationService,
    MusicService,
    OrganizeService,
    PhotoService,
    SafetyService,
    ScanService,
    TrashService,
)
from curator.services.forecast import ForecastService
from curator.services.pii_scanner import PIIScanner
from curator.services.metadata_stripper import MetadataStripper
from curator.services import guard
from curator.services.override import OverrideService
from curator.services.retire import RetireService
from curator.services.tier import TierService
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

if TYPE_CHECKING:  # pragma: no cover
    from curator.services.fuzzy_index import FuzzyIndex


@dataclass
class CuratorRuntime:
    """Everything a CLI command might need, in one place.

    Use the factory :func:`build_runtime` rather than constructing
    directly — the wiring order matters (DB.init() must run before any
    repository is used; plugin manager must be ready before services
    that depend on hooks).
    """

    config: Config
    db: CuratorDB
    pm: pluggy.PluginManager

    # Repositories
    file_repo: FileRepository
    bundle_repo: BundleRepository
    lineage_repo: LineageRepository
    trash_repo: TrashRepository
    audit_repo: AuditRepository
    source_repo: SourceRepository
    job_repo: ScanJobRepository
    cache_repo: HashCacheRepository
    migration_job_repo: MigrationJobRepository

    # Services
    audit: AuditService
    classification: ClassificationService
    hash_pipeline: HashPipeline
    lineage: LineageService
    bundle: BundleService
    trash: TrashService
    scan: ScanService
    safety: SafetyService
    organize: OrganizeService
    music: MusicService
    photo: PhotoService
    document: DocumentService
    cleanup: CleanupService
    override: OverrideService
    migration: MigrationService
    forecast: ForecastService
    pii_scanner: PIIScanner
    metadata_stripper: MetadataStripper
    tier: TierService

    # Output controls (set by CLI flags)
    json_output: bool = False
    no_color: bool = False
    verbosity: int = 0  # -v / --verbose count


def build_runtime(
    config: Config | None = None,
    *,
    db_path_override: str | Path | None = None,
    json_output: bool = False,
    no_color: bool = False,
    verbosity: int = 0,
    guard_dir: str | Path | None = None,
    hash_pdf: bool = False,
    roots_file: str | Path | None = None,
    hash_roots_file: str | Path | None = None,
) -> CuratorRuntime:
    """Construct a fully-wired :class:`CuratorRuntime`.

    Args:
        config: pre-loaded Config. If None, calls ``Config.load()`` with
                no explicit path (uses the standard search order).
        db_path_override: forces a specific DB path (CLI ``--db`` flag).
        json_output: machine-readable command output mode.
        no_color: disable Rich color codes.
        verbosity: 0 = INFO, 1+ = DEBUG, -1 (quiet) = WARNING.
        guard_dir: folder with the two private guard files. If None, the
                CURATOR_GUARD_DIR environment variable. No other default.
        hash_pdf: allow PDFs to be opened in this run.
        roots_file: list of folders and files that may be listed. If None,
                CURATOR_ROOTS_FILE.
        hash_roots_file: list of those that may also be opened. If None,
                CURATOR_HASH_ROOTS_FILE.
    """
    if config is None:
        config = Config.load()

    _configure_logging(config, verbosity=verbosity)
    guard.set_up(
        guard_dir, pdf_allowed=hash_pdf,
        roots_file=roots_file, hash_roots_file=hash_roots_file,
    )

    db_path = Path(db_path_override) if db_path_override else config.db_path
    db = CuratorDB(db_path)
    db.init()

    pm = get_plugin_manager()

    # Repositories
    file_repo = FileRepository(db)
    bundle_repo = BundleRepository(db)
    lineage_repo = LineageRepository(db)
    trash_repo = TrashRepository(db)
    audit_repo = AuditRepository(db)
    source_repo = SourceRepository(db)
    job_repo = ScanJobRepository(db)
    cache_repo = HashCacheRepository(db)
    migration_job_repo = MigrationJobRepository(db)

    # v1.1.3: inject audit_repo into the AuditWriterPlugin core plugin.
    # AuditWriterPlugin is registered before us (in register_core_plugins)
    # with audit_repo=None as a placeholder; we inject the real repo here
    # so subsequent curator_audit_event firings persist correctly. Events
    # fired before this injection (e.g., from a plugin's curator_plugin_init
    # hookimpl) are logged-and-dropped per DM-4 best-effort semantics.
    # See docs/CURATOR_AUDIT_EVENT_HOOKSPEC_DESIGN.md v0.2 §4.
    audit_writer = pm.get_plugin("curator.core.audit_writer")
    if audit_writer is not None:
        audit_writer.set_audit_repo(audit_repo)

    # v1.5.1: inject source_repo into the gdrive_source plugin so its
    # write/read_bytes/stat/delete/rename hooks can resolve SourceConfig
    # by source_id at hook-call time. Mirrors the audit_writer injection
    # above. Without this, those hooks would have no way to retrieve the
    # OAuth credentials path or the configured root_folder_id (the
    # hookspecs don't carry options through their signatures, and the
    # plugin previously hardcoded options={} when calling _get_or_build_client).
    # See plugins/core/gdrive_source.py Plugin.set_source_repo() docstring.
    gdrive_plugin = pm.get_plugin("curator.core.gdrive_source")
    if gdrive_plugin is not None and hasattr(gdrive_plugin, "set_source_repo"):
        gdrive_plugin.set_source_repo(source_repo)

    # v1.6.4: same injection for the local_source plugin so its _owns()
    # can claim ANY source_id whose source_type='local' in the DB, not
    # just ones matching the legacy "local" / "local:<name>" prefix.
    # Closes the v1.6.x plugin-SDK limitation where users could register
    # custom source_ids via `sources add my_id --type local` but the
    # plugin would refuse to dispatch scans to them. See
    # plugins/core/local_source.py Plugin.set_source_repo() docstring.
    local_plugin = pm.get_plugin("curator.core.local_source")
    if local_plugin is not None and hasattr(local_plugin, "set_source_repo"):
        local_plugin.set_source_repo(source_repo)
    retire = RetireService.from_config(config)
    if local_plugin is not None and hasattr(local_plugin, "set_retire"):
        local_plugin.set_retire(retire)

    # Services
    audit = AuditService(audit_repo)
    classification = ClassificationService(pm)
    hash_pipeline = HashPipeline(pm, cache_repo)

    # Phase Beta v0.14: build an in-memory MinHash-LSH index for fuzzy
    # candidate selection if datasketch is installed (it lives in the
    # ``[beta]`` extras, not core). When unavailable, LineageService
    # transparently falls back to the O(n) scan path.
    fuzzy_index = _build_fuzzy_index_if_available(file_repo)

    lineage = LineageService(pm, file_repo, lineage_repo, fuzzy_index=fuzzy_index)
    bundle = BundleService(pm, bundle_repo, file_repo)
    trash = TrashService(
        pm, file_repo, trash_repo, bundle_repo, audit_repo, retire=retire,
    )
    scan = ScanService(
        pm, file_repo, source_repo, job_repo,
        hash_pipeline, classification, lineage, audit,
    )
    safety = SafetyService()  # platform-aware defaults; user-extensible later
    music = MusicService()
    photo = PhotoService()
    document = DocumentService()
    from curator.services.code_project import CodeProjectService
    code = CodeProjectService()
    organize = OrganizeService(
        file_repo, safety,
        music=music, photo=photo, document=document, code=code,
        audit=audit_repo,
    )
    cleanup = CleanupService(
        safety, audit=audit_repo, file_repo=file_repo, retire=retire,
    )
    override = OverrideService(cleanup, retire, config.get("override") or {})
    # v1.1.0a1: Migration tool (Tracer Phase 1).
    # v1.1.0a2: Phase 2 Session A -- pass migration_job_repo for create_job/run_job.
    # v1.1.0a3: Phase 2 Session B -- pass pm for cross-source via curator_source_write hook.
    # v1.7.29: build metadata_stripper BEFORE MigrationService so we can
    # wire it in for T-B07 auto-strip on public destinations.
    metadata_stripper = MetadataStripper()
    migration = MigrationService(
        file_repo=file_repo, safety=safety, audit=audit_repo,
        migration_jobs=migration_job_repo,
        pm=pm,
        # v1.7.29: T-B07 v1.8 completion -- wire source_repo +
        # metadata_stripper so apply() can auto-strip when dst source
        # has share_visibility='public'.
        source_repo=source_repo,
        metadata_stripper=metadata_stripper,
        retire=retire,
    )
    forecast = ForecastService(db)
    pii_scanner = PIIScanner()
    tier = TierService(file_repo)

    return CuratorRuntime(
        config=config,
        db=db,
        pm=pm,
        file_repo=file_repo,
        bundle_repo=bundle_repo,
        lineage_repo=lineage_repo,
        trash_repo=trash_repo,
        audit_repo=audit_repo,
        source_repo=source_repo,
        job_repo=job_repo,
        cache_repo=cache_repo,
        migration_job_repo=migration_job_repo,
        audit=audit,
        classification=classification,
        hash_pipeline=hash_pipeline,
        lineage=lineage,
        bundle=bundle,
        trash=trash,
        scan=scan,
        safety=safety,
        organize=organize,
        music=music,
        photo=photo,
        document=document,
        cleanup=cleanup,
        override=override,
        migration=migration,
        forecast=forecast,
        pii_scanner=pii_scanner,
        metadata_stripper=metadata_stripper,
        tier=tier,
        json_output=json_output,
        no_color=no_color,
        verbosity=verbosity,
    )


def _build_fuzzy_index_if_available(
    file_repo: FileRepository,
) -> "FuzzyIndex | None":
    """Try to build a populated :class:`FuzzyIndex`. Return None if
    ``datasketch`` isn't installed (Phase Beta optional dep).

    Pre-population sweep: read every file-with-fuzzy-hash from the DB
    and add to the index. Cost is O(n) once at runtime build, then all
    subsequent ``LineageService.compute_for_file`` calls hit the
    O(1)-average LSH path.
    """
    try:
        from curator.services.fuzzy_index import (
            FuzzyIndex,
            FuzzyIndexUnavailableError,
        )
    except ImportError:
        return None
    try:
        idx = FuzzyIndex()
    except FuzzyIndexUnavailableError:
        # datasketch not installed — silently skip; the O(n) fallback
        # in LineageService still works.
        return None

    populated = 0
    skipped = 0
    for f in file_repo.find_with_fuzzy_hash():
        if f.fuzzy_hash:
            try:
                idx.add(f.curator_id, f.fuzzy_hash)
                populated += 1
            except ValueError:
                # Malformed hash in DB — skip silently. The O(n) fallback
                # would have skipped it too (compare() would short-circuit).
                skipped += 1
    if populated:
        logger.debug(
            "FuzzyIndex pre-populated with {n} entries ({s} skipped malformed)",
            n=populated, s=skipped,
        )
    return idx


def _configure_logging(config: Config, *, verbosity: int) -> None:
    """Set up Loguru sinks per config + verbosity flags."""
    # Map verbosity to a log level (-q=WARNING, default=INFO, -v=DEBUG, -vv=TRACE).
    level_map = {
        -1: "WARNING",
        0: config.log_level,
        1: "DEBUG",
        2: "TRACE",
    }
    level = level_map.get(min(2, max(-1, verbosity)), config.log_level)

    logger.remove()  # drop the default stderr sink
    # Stderr sink: human-readable.
    logger.add(
        sys.stderr,
        level=level,
        format=(
            "<green>{time:HH:mm:ss}</green> "
            "<level>{level: <7}</level> "
            "<cyan>{name}</cyan> | <level>{message}</level>"
        ),
        colorize=True,
    )
    # File sink: full detail, append-only.
    log_path = config.log_path
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logger.add(
            str(log_path),
            level="DEBUG",
            rotation="10 MB",
            retention="14 days",
            enqueue=True,  # safe across threads
            backtrace=True,
            diagnose=False,  # no local-var dumps in production logs
        )
    except (OSError, PermissionError):  # pragma: no cover — defensive
        # Filesystem write failure is non-fatal; we still have stderr.
        logger.warning("Could not open log file at {}; using stderr only", log_path)
