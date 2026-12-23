"""E-02: every handler near the guard, hashing, moves and the ledger that
carries on after an error either reports it or is listed here with a reason.

A handler counts as reporting if it raises, records a problem, or marks the
item failed or refused. A new silent handler fails this test until it is fixed
or listed; so does a listed one that no longer exists.
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import curator

SRC = Path(curator.__file__).parent
MODULES = {
    "approved", "cleanup", "guard", "hash_pipeline", "local_source",
    "metadata_stripper", "migration", "migration_retry", "organize", "problems",
    "retire", "safety", "scan", "scratch", "trash",
}
REPORTS = ("problems.note(", "report.fail(", "errors += 1", "FAILED", "SKIPPED_REFUSE",
           "plan.refuse", "SafetyLevel.REFUSE", "allow=False")

MISSING = "an optional package is not installed; doctor shows it"
ACCEPTED = {
    "cleanup.find_broken_symlinks: OSError": "only the link's old target is unknown; the link is still listed",
    "cleanup.find_junk_files: OSError": "only the size is unknown; the file is still listed",
    "guard.set_up: GuardError": "kept, and raised at the first question to the guard",
    "hash_pipeline.<module>: ImportError": MISSING,
    "hash_pipeline._same_file: OSError": "answers 'different', so each file is hashed by itself",
    "local_source._iter: FileNotFoundError": "the file is gone, or the link points to nothing",
    "local_source._owns: Exception": "answers 'not mine'; the caller then reports that no source was found",
    "local_source.curator_source_delete: (RetireError, OSError)": "returns False and every caller reports that",
    "local_source.curator_source_read_bytes: OSError": "returns None; both readers raise on it",
    "local_source.curator_source_stat: OSError": "returns None, meaning no details",
    "metadata_stripper.strip_directory: ValueError": "uses the bare name; an existing name is refused later",
    "migration._can_write_to_source: Exception": "answers no, so the move is refused",
    "migration._compute_dst_path: ValueError": "not under the chosen folder, so not part of this move",
    "migration._copy_verified: FileExistsError": "reported as a skipped collision",
    "migration._cross_source_transfer: FileExistsError": "reported as a skipped collision",
    "migration._execute_one_persistent_cross_source: Exception": "noted a few lines below",
    "migration._hook_first_result: AttributeError": "no such hook; callers treat None as refused",
    "migration._hook_first_result: Exception": "callers treat None as refused",
    "migration._invoke_post_write_hook: AttributeError": "the hook is optional",
    "migration._resolve_collision_for_progress: RuntimeError": "returned as this item's error",
    "migration._worker_loop: Exception": "only the progress display failed",
    "migration.plan: ValueError": "not under the chosen folder, so not part of this move",
    "migration.run_job: (AttributeError, TypeError)": "a damaged option falls back to the default",
    "migration.run_job: (TypeError, ValueError)": "a damaged option falls back to the default",
    "migration.run_job: ValueError": "an unknown conflict mode falls back to skip",
    "migration_retry._is_retryable: (AttributeError, KeyError)": "answers 'do not retry'; the error is raised",
    "migration_retry._is_retryable: (ValueError, TypeError)": "only the suggested wait is unreadable",
    "migration_retry._is_retryable: ImportError": MISSING,
    "organize._write_manifest: (OSError, json.JSONDecodeError)": "the old list is kept under a new name",
    "organize.plan: Exception": "a lookup that adds song details; it is off in this build",
    "safety._psutil_available: ImportError": MISSING,
    "safety.find_handle_holders: (OSError, RuntimeError)": "open-file check only; the copy is still verified",
    "safety.find_handle_holders: (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess)":
        "Windows hides other users' programs; the copy is still verified",
    "safety.find_handle_holders: Exception": "open-file check only; the copy is still verified",
}


def silent_handlers() -> Counter[str]:
    out: Counter[str] = Counter()

    def visit(node, module, where):
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, (ast.FunctionDef, ast.ClassDef)) else where
            if isinstance(child, ast.ExceptHandler):
                text = ast.unparse(child)
                if not (any(isinstance(n, ast.Raise) for n in ast.walk(child))
                        or any(r in text for r in REPORTS)):
                    kind = ast.unparse(child.type) if child.type else "everything"
                    out[f"{module}.{where}: {kind}"] += 1
            visit(child, module, here)

    seen = set()
    for path in SRC.rglob("*.py"):
        if path.stem in MODULES:
            seen.add(path.stem)
            visit(ast.parse(path.read_text(encoding="utf-8")), path.stem, "<module>")
    assert seen == MODULES
    return out


def test_every_silent_handler_has_a_reason():
    found = set(silent_handlers())
    assert found - set(ACCEPTED) == set(), "silent and not listed"
    assert set(ACCEPTED) - found == set(), "listed but gone"


def test_nothing_catches_everything():
    assert not [k for k in silent_handlers() if k.endswith(": everything")]
