"""E-02: every handler that carries on after an error either reports it or is
listed here, with how many there are and why that is safe.

A new silent handler fails this test until it is fixed or listed, also next to
a listed one of the same kind; so does a listed one that no longer exists.

Not scanned: the window (it shows recorded problems, and is being replaced),
and Google Drive, the music lookup and ``curator-mcp``, which are off.
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import curator

SRC = Path(curator.__file__).parent
NOT_SCANNED = (
    "_vendored/", "gui/", "mcp/", "cli/mcp_", "plugins/core/gdrive_source",
    "services/gdrive_auth", "services/musicbrainz",
)

MISSING = "an optional package is not installed"
NOT_THAT = "the text is not in that form, so the next one is tried"
TAGS = "damaged or missing tags; the file's name or date is used"
LINKS = "only a suggested link between similar files is lost"
ELSEWHERE = "not under that folder, so the answer is no"
DEFAULT = "a damaged option falls back to the default"

ACCEPTED: dict[str, tuple[int, str]] = {
    "cli/main._is_console: (AttributeError, OSError, ValueError)":
        (1, "not a real console, so the card is refused"),
    "cli/main._parse_set_value: (json.JSONDecodeError, ValueError)":
        (1, "the value is plain text, not JSON"),
    "cli/main._resolve_bundle: ValueError":
        (1, "not a full id, so it is looked up as the start of one"),
    "cli/main._resolve_file: (ValueError, AttributeError)":
        (1, "not an id, so it is looked up as a path"),
    "cli/main.ask: EOFError":
        (1, "no answer; the batch is not approved"),
    "cli/main.doctor: ImportError":
        (2, "doctor prints that the package is missing"),
    "cli/main.group: (TrashError, RetireError, OSError)":
        (1, "kept, printed, and the command exits 1"),
    "cli/main.invoke: typer.Exit":
        (1, "the exit code is kept and used"),
    "cli/main.tier_cmd: (KeyboardInterrupt, EOFError)":
        (1, "no answer counts as no"),
    "cli/main.watch: KeyboardInterrupt":
        (1, "Ctrl+C is how watching ends"),
    "cli/runtime._build_fuzzy_index_if_available: FuzzyIndexUnavailableError":
        (1, MISSING),
    "cli/runtime._build_fuzzy_index_if_available: ImportError":
        (1, MISSING),
    "cli/runtime._build_fuzzy_index_if_available: ValueError":
        (1, LINKS),
    "cli/runtime._configure_logging: (OSError, PermissionError)":
        (1, "the log goes to the screen instead, and says so"),
    "config/__init__._resolve_auto_paths: ImportError":
        (1, MISSING),
    "config/__init__._resolve_path: ImportError":
        (1, MISSING),
    "plugins/core/classify_filetype.curator_classify_file: Exception":
        (1, "the type stays unknown; an unreadable file is reported when hashed"),
    "plugins/core/classify_filetype.curator_classify_file: ImportError":
        (1, MISSING),
    "plugins/core/lineage_filename._version_sort_key: ValueError":
        (1, "sorted as text instead of numbers"),
    "plugins/core/lineage_fuzzy_dup.<module>: ImportError":
        (2, MISSING),
    "plugins/core/lineage_fuzzy_dup.curator_compute_lineage: Exception":
        (1, LINKS),
    "plugins/core/local_source._iter: FileNotFoundError":
        (1, "the file is gone, or the link points to nothing"),
    "plugins/core/local_source._owns: Exception":
        (1, "answers 'not mine'; the caller then reports that no source was found"),
    "plugins/core/local_source.curator_source_delete: (RetireError, OSError)":
        (1, "returns False, and all four callers report that"),
    "plugins/core/local_source.curator_source_stat: FileNotFoundError":
        (1, "returns None, which means gone; other errors are raised"),
    "services/cleanup.find_broken_symlinks: OSError":
        (1, "only the link's old target is unknown; the link is still listed"),
    "services/cleanup.find_junk_files: OSError":
        (1, "only the size is unknown; the file is still listed"),
    "services/code_project.find_project_containing: ValueError":
        (1, ELSEWHERE),
    "services/code_project.propose_destination: ValueError":
        (1, ELSEWHERE),
    "services/document._parse_filename_date: (TypeError, ValueError)":
        (1, NOT_THAT),
    "services/document._parse_pdf_datetime: (TypeError, ValueError)":
        (1, TAGS),
    "services/document._pypdf_available: ImportError":
        (1, MISSING),
    "services/document._read_ooxml: (zipfile.BadZipFile, ET.ParseError, OSError)":
        (1, TAGS),
    "services/document._read_ooxml: Exception":
        (1, TAGS),
    "services/document._read_ooxml: KeyError":
        (1, TAGS),
    "services/document._read_ooxml: ValueError":
        (1, TAGS),
    "services/document._read_pdf: (PdfReadError, OSError, ValueError)":
        (1, TAGS),
    "services/document._read_pdf: Exception":
        (2, TAGS),
    "services/forecast.compute_all_drives: Exception":
        (1, "a drive with nothing in it, such as a card reader, has no forecast"),
    "services/guard.set_up: GuardError":
        (1, "kept, and raised at the first question to the guard"),
    "services/hash_pipeline.<module>: ImportError":
        (2, MISSING),
    "services/hash_pipeline._same_file: OSError":
        (1, "answers 'different', so each file is hashed by itself"),
    "services/lineage._find_candidates: ValueError":
        (1, "falls back to comparing every file"),
    "services/lineage.compute_for_file: (ValueError, Exception)":
        (1, LINKS),
    "services/metadata_stripper.strip_directory: ValueError":
        (1, "uses the bare name; an existing name is refused later"),
    "services/migration._can_write_to_source: Exception":
        (1, "answers no, so the move is refused"),
    "services/migration._compute_dst_path: ValueError":
        (1, ELSEWHERE),
    "services/migration._copy_verified: FileExistsError":
        (1, "reported as a skipped collision"),
    "services/migration._cross_source_transfer: FileExistsError":
        (1, "reported as a skipped collision"),
    "services/migration._execute_one_persistent_cross_source: Exception":
        (1, "noted a few lines below"),
    "services/migration._hook_first_result: AttributeError":
        (1, "no such hook; callers treat None as refused"),
    "services/migration._hook_first_result: Exception":
        (1, "callers treat None as refused; read, write and guard errors are raised"),
    "services/migration._invoke_post_write_hook: AttributeError":
        (1, "the hook is optional"),
    "services/migration._resolve_collision_for_progress: RuntimeError":
        (1, "returned as this item's error"),
    "services/migration._worker_loop: Exception":
        (1, "only the progress display failed"),
    "services/migration.plan: ValueError":
        (1, ELSEWHERE),
    "services/migration.run_job: (AttributeError, TypeError)":
        (2, DEFAULT),
    "services/migration.run_job: (TypeError, ValueError)":
        (1, DEFAULT),
    "services/migration.run_job: ValueError":
        (1, "an unknown conflict mode falls back to skip"),
    "services/migration_retry._is_retryable: (AttributeError, KeyError)":
        (1, "answers 'do not retry'; the error is raised"),
    "services/migration_retry._is_retryable: (ValueError, TypeError)":
        (1, "only the suggested wait is unreadable"),
    "services/migration_retry._is_retryable: ImportError":
        (3, MISSING),
    "services/music._mutagen_available: ImportError":
        (1, MISSING),
    "services/music._parse_music_filename: ValueError":
        (1, NOT_THAT),
    "services/music._to_int: (TypeError, ValueError)":
        (1, NOT_THAT),
    "services/music.enrich_via_musicbrainz: Exception":
        (1, "adds song details; the lookup is off in this build"),
    "services/music.read_tags: Exception":
        (1, TAGS),
    "services/organize.plan: Exception":
        (1, "adds song details; the lookup is off in this build"),
    "services/photo._parse_exif_datetime: (TypeError, ValueError)":
        (1, TAGS),
    "services/photo._pillow_available: ImportError":
        (1, MISSING),
    "services/photo._read_exif: (UnidentifiedImageError, OSError, ValueError)":
        (1, TAGS),
    "services/photo._read_exif: Exception":
        (2, TAGS),
    "services/photo._read_exif: ImportError":
        (1, MISSING),
    "services/override._offerable: (RetireError, OSError)":
        (1, "the file is not offered, so nothing happens to it"),
    "services/override._still_allowed: (ValueError, TypeError)":
        (1, "an unclear time is refused a few lines below"),
    "services/override._replaceable: (RetireError, OSError)":
        (1, "not counted as a second copy, so the file is not offered"),
    "services/pii_scanner._parse_jwt: (OSError, ValueError, OverflowError)":
        (1, "only the token's expiry date is unreadable"),
    "services/pii_scanner._parse_jwt: (ValueError, TypeError, binascii.Error, json.JSONDecodeError)":
        (1, NOT_THAT),
    "services/pii_scanner.is_valid: Exception":
        (1, NOT_THAT),
    "services/safety._psutil_available: ImportError":
        (1, "the caller records that the check could not run"),
    "services/safety.find_handle_holders: (OSError, RuntimeError)":
        (1, "kept, and recorded at the end"),
    "services/safety.find_handle_holders: (psutil.NoSuchProcess, psutil.ZombieProcess)":
        (1, "the program has ended, so it holds nothing"),
    "services/safety.find_handle_holders: Exception":
        (1, "kept, and recorded at the end"),
    "services/watch._relative_to_source: ValueError":
        (1, ELSEWHERE),
    "services/watch._resolve_source_id: ValueError":
        (1, ELSEWHERE),
    "storage/repositories/source_repo._row_to_source: (IndexError, KeyError)":
        (1, "only an index made before sharing existed; opening it adds the column"),
}


def reports(handler: ast.ExceptHandler) -> bool:
    """It raises, records a problem, or marks the item failed or refused.
    Judged by the code itself, so a word in a message or comment is no pass."""
    for n in ast.walk(handler):
        if isinstance(n, ast.Raise):
            return True
        if isinstance(n, ast.Call) and ast.unparse(n.func) in (
            "problems.note", "problems.unless_gone", "report.fail",
        ):
            return True
        if isinstance(n, ast.AugAssign) and ast.unparse(n.target).endswith(".errors"):
            return True
        if isinstance(n, ast.Attribute) and (
            n.attr.startswith(("FAILED", "SKIPPED_REFUSE")) or ast.unparse(n) in (
                "SafetyLevel.REFUSE", "plan.refuse",
            )
        ):
            return True
        if isinstance(n, ast.keyword) and n.arg == "allow" and ast.unparse(n.value) == "False":
            return True
    return False


def silent_handlers() -> Counter[str]:
    out: Counter[str] = Counter()

    def visit(node, module, where):
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else where
            if isinstance(child, ast.ExceptHandler) and not reports(child):
                kind = ast.unparse(child.type) if child.type else "everything"
                out[f"{module}.{where}: {kind}"] += 1
            visit(child, module, here)

    for path in SRC.rglob("*.py"):
        name = path.relative_to(SRC).as_posix()
        if not name.startswith(NOT_SCANNED):
            visit(ast.parse(path.read_text(encoding="utf-8")), name[:-3], "<module>")
    return out


def test_every_silent_handler_is_listed():
    assert silent_handlers() == {k: n for k, (n, _why) in ACCEPTED.items()}


def test_nothing_catches_everything():
    assert not [k for k in silent_handlers() if k.endswith(": everything")]


def test_the_scan_is_not_fooled():
    tree = ast.parse('''
try: x()
except OSError: log("FAILED to note, problems.note(")
try: x()
except OSError as e: problems.note("x", error=e)
''')
    assert [reports(n) for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)] == [False, True]
