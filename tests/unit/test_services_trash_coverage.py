"""Coverage closure for ``curator.services.trash`` (v1.7.145).

The final Tier 4 ship. Closes 90 uncovered lines — essentially the
entire TrashService surface (currently 24.69% — only __init__ + class
defs + exception classes were touched by prior tests).
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from curator._compat.datetime import utcnow_naive
from curator.models import (
    BundleEntity, BundleMembership, FileEntity, TrashRecord,
)
from curator.models.results import ConfirmationResult
from curator.services.trash import (
    FileNotFoundError as TrashFileNotFoundError,
    NotInTrashError,
    RestoreImpossibleError,
    RestoreVetoed,
    TrashError,
    TrashService,
    TrashVetoed,
)

pytestmark = pytest.mark.usefixtures("working_door")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def file_in_index(repos, local_source):
    f = FileEntity(
        source_id="local",
        source_path="/a.txt",
        size=1,
        mtime=utcnow_naive(),
        xxhash3_128="hash_a",
    )
    repos.files.insert(f)
    return f


def _trash_service(repos, plugin_manager):
    return TrashService(
        plugin_manager=plugin_manager,
        file_repo=repos.files,
        trash_repo=repos.trash,
        bundle_repo=repos.bundles,
        audit_repo=repos.audit,
    )


# ---------------------------------------------------------------------------
# send_to_trash failure modes
# ---------------------------------------------------------------------------


class TestSendToTrashFailures:

    def test_file_not_in_index_raises(self, repos, local_source, plugin_manager, monkeypatch):
        """Line 161-162: when file_repo.get returns None, raises FileNotFoundError."""
        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(TrashFileNotFoundError):
            svc.send_to_trash(uuid4(), reason="test")

    def test_plugin_veto_raises_trash_vetoed(
        self, repos, local_source, plugin_manager, file_in_index, monkeypatch,
    ):
        """Lines 165-169: pre-trash hook veto raises TrashVetoed."""
        # Replace pm.hook.curator_pre_trash to return a veto
        veto = ConfirmationResult(allow=False, plugin="test_plugin", reason="nope")
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[veto])

        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(TrashVetoed, match="test_plugin"):
            svc.send_to_trash(file_in_index.curator_id, reason="test")

    def test_refused_removal_raises_trash_error(
        self, repos, local_source, plugin_manager, file_in_index, monkeypatch,
    ):
        """The door refuses (no such file) -> TrashError + nothing persisted."""
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[])

        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(TrashError, match="did not complete"):
            svc.send_to_trash(file_in_index.curator_id, reason="test")
        # File still in index, no TrashRecord
        assert repos.files.get(file_in_index.curator_id) is not None
        assert repos.trash.get(file_in_index.curator_id) is None


class TestSendToTrashHappyPath:
    def test_full_trash_flow(
        self, repos, local_source, plugin_manager, file_in_index, tmp_path,
        working_door,
    ):
        """Held, recorded, and marked deleted in the index."""
        real = tmp_path / "a.txt"
        real.write_text("x")
        file_in_index.source_path = str(real)
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[])
        plugin_manager.hook.curator_post_trash = MagicMock(return_value=[])

        # Attach a bundle membership to test snapshot
        b = BundleEntity(bundle_type="manual", name="b")
        repos.bundles.insert(b)
        repos.bundles.add_membership(BundleMembership(
            bundle_id=b.bundle_id, curator_id=file_in_index.curator_id,
        ))
        # Attach flex
        file_in_index.set_flex("note", "important")
        repos.files.update(file_in_index)

        svc = _trash_service(repos, plugin_manager)
        record = svc.send_to_trash(
            file_in_index.curator_id, reason="testing",
        )
        assert record.curator_id == file_in_index.curator_id
        assert record.reason == "testing"
        assert working_door == [(str(real), "testing")]
        # Bundle snapshot includes the membership
        assert len(record.bundle_memberships_snapshot) == 1
        # Flex snapshot includes the attr
        assert record.file_attrs_snapshot.get("note") == "important"
        # File row soft-deleted
        f_after = repos.files.get(file_in_index.curator_id)
        assert f_after is not None
        assert f_after.deleted_at is not None
        # post_trash hook fired
        plugin_manager.hook.curator_post_trash.assert_called_once()


# ---------------------------------------------------------------------------
# Restore failure modes
# ---------------------------------------------------------------------------


class TestRestoreFailures:
    def test_no_trash_record_raises_not_in_trash(self, repos, local_source, plugin_manager):
        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(NotInTrashError):
            svc.restore(uuid4())

    def test_plugin_veto_raises_restore_vetoed(
        self, repos, local_source, plugin_manager, file_in_index, monkeypatch,
    ):
        """Lines 270-274: pre_restore veto."""
        record = TrashRecord(
            curator_id=file_in_index.curator_id,
            original_source_id="local",
            original_path="/a.txt",
            trashed_by="user",
            reason="test",
        )
        repos.trash.insert(record)
        repos.files.mark_deleted(file_in_index.curator_id)

        veto = ConfirmationResult(allow=False, plugin="veto_plugin", reason="no")
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[veto])

        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(RestoreVetoed, match="veto_plugin"):
            svc.restore(file_in_index.curator_id)

    def test_no_os_trash_location_raises_impossible(
        self, repos, local_source, plugin_manager, file_in_index,
    ):
        """Lines 279-285: no os_trash_location -> RestoreImpossibleError."""
        record = TrashRecord(
            curator_id=file_in_index.curator_id,
            original_source_id="local",
            original_path="/a.txt",
            trashed_by="user",
            reason="test",
            os_trash_location=None,
        )
        repos.trash.insert(record)
        repos.files.mark_deleted(file_in_index.curator_id)

        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[])

        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(RestoreImpossibleError, match="holding folder"):
            svc.restore(file_in_index.curator_id)

    def test_restore_from_os_trash_failure_wraps_in_impossible(
        self, repos, local_source, plugin_manager, file_in_index, monkeypatch,
    ):
        """Lines 287-292: _restore_from_os_trash raises -> wrapped."""
        record = TrashRecord(
            curator_id=file_in_index.curator_id,
            original_source_id="local",
            original_path="/a.txt",
            trashed_by="user",
            reason="test",
            os_trash_location="/bogus/path",
        )
        repos.trash.insert(record)
        repos.files.mark_deleted(file_in_index.curator_id)

        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[])

        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(RestoreImpossibleError):
            svc.restore(file_in_index.curator_id)


class TestRestoreHappyPath:
    def test_full_restore_flow(
        self, repos, local_source, plugin_manager, tmp_path, monkeypatch,
    ):
        """Lines 287-343: happy path restore."""
        # Build a real trashed file scenario
        trash_loc = tmp_path / "trash" / "trashed.txt"
        trash_loc.parent.mkdir()
        trash_loc.write_text("restored content")

        restore_target = tmp_path / "restored.txt"

        f = FileEntity(
            source_id="local", source_path=str(restore_target),
            size=16, mtime=utcnow_naive(),
        )
        repos.files.insert(f)

        # Insert TrashRecord pointing to the trash_loc
        b = BundleEntity(bundle_type="manual", name="bundle1")
        repos.bundles.insert(b)
        record = TrashRecord(
            curator_id=f.curator_id,
            original_source_id="local",
            original_path=str(restore_target),
            trashed_by="user",
            reason="test",
            os_trash_location=str(trash_loc),
            bundle_memberships_snapshot=[
                {"bundle_id": str(b.bundle_id), "role": "member", "confidence": 1.0},
            ],
            file_attrs_snapshot={"attr": "value"},
        )
        repos.trash.insert(record)
        repos.files.mark_deleted(f.curator_id)

        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[])
        plugin_manager.hook.curator_post_restore = MagicMock(return_value=[])

        svc = _trash_service(repos, plugin_manager)
        restored = svc.restore(f.curator_id)

        assert restored.deleted_at is None
        assert restore_target.exists()
        # Trash record removed
        assert repos.trash.get(f.curator_id) is None
        # Bundle membership restored
        memberships = repos.bundles.get_memberships(b.bundle_id)
        assert any(m.curator_id == f.curator_id for m in memberships)
        # post_restore hook called
        plugin_manager.hook.curator_post_restore.assert_called_once()


# ---------------------------------------------------------------------------
# Reads (lines 356, 359)
# ---------------------------------------------------------------------------


class TestReads:
    def test_list_trashed_delegates_to_repo(self, repos, local_source, plugin_manager):
        svc = _trash_service(repos, plugin_manager)
        # No trash records -> empty list
        assert svc.list_trashed() == []
        assert svc.list_trashed(since=datetime(2026, 1, 1)) == []

    def test_is_in_trash_returns_bool(self, repos, local_source, plugin_manager, file_in_index):
        svc = _trash_service(repos, plugin_manager)
        assert svc.is_in_trash(file_in_index.curator_id) is False

        record = TrashRecord(
            curator_id=file_in_index.curator_id,
            original_source_id="local",
            original_path="/a",
            trashed_by="x",
            reason="r",
        )
        repos.trash.insert(record)
        assert svc.is_in_trash(file_in_index.curator_id) is True


# ---------------------------------------------------------------------------
# _check_pre_trash_veto + _check_pre_restore_veto (lines 371-379, 386-396)
# ---------------------------------------------------------------------------


class TestPreVetoHelpers:
    def test_pre_trash_no_results_returns_none(self, repos, local_source, plugin_manager):
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[])
        svc = _trash_service(repos, plugin_manager)
        f = FileEntity(source_id="local", source_path="/x", size=1, mtime=utcnow_naive())
        assert svc._check_pre_trash_veto(f, "reason") is None

    def test_pre_trash_with_allow_results_returns_none(self, repos, local_source, plugin_manager):
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[
            ConfirmationResult(allow=True, plugin="ok", reason=None),
            None,
        ])
        svc = _trash_service(repos, plugin_manager)
        f = FileEntity(source_id="local", source_path="/x", size=1, mtime=utcnow_naive())
        assert svc._check_pre_trash_veto(f, "reason") is None

    def test_pre_trash_first_veto_returned(self, repos, local_source, plugin_manager):
        veto = ConfirmationResult(allow=False, plugin="p1", reason="nope")
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_trash = MagicMock(return_value=[None, veto])
        svc = _trash_service(repos, plugin_manager)
        f = FileEntity(source_id="local", source_path="/x", size=1, mtime=utcnow_naive())
        result = svc._check_pre_trash_veto(f, "reason")
        assert result is veto

    def test_pre_restore_returns_first_veto(self, repos, local_source, plugin_manager):
        veto = ConfirmationResult(allow=False, plugin="p1", reason="no")
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[veto])
        svc = _trash_service(repos, plugin_manager)
        record = TrashRecord(
            curator_id=uuid4(), original_source_id="local",
            original_path="/a", trashed_by="u", reason="r",
        )
        result = svc._check_pre_restore_veto(record, "/target")
        assert result is veto

    def test_pre_restore_no_veto_returns_none(self, repos, local_source, plugin_manager):
        plugin_manager.hook = MagicMock()
        plugin_manager.hook.curator_pre_restore = MagicMock(return_value=[None])
        svc = _trash_service(repos, plugin_manager)
        record = TrashRecord(
            curator_id=uuid4(), original_source_id="local",
            original_path="/a", trashed_by="u", reason="r",
        )
        assert svc._check_pre_restore_veto(record, "/target") is None


# ---------------------------------------------------------------------------
# _restore_from_os_trash (lines 451-467)
# ---------------------------------------------------------------------------


class TestRestoreFromOsTrash:
    def test_missing_os_location_raises(self, repos, local_source, plugin_manager, tmp_path):
        svc = _trash_service(repos, plugin_manager)
        with pytest.raises(RestoreImpossibleError, match="doesn't exist"):
            svc._restore_from_os_trash(
                str(tmp_path / "doesnt_exist"),
                str(tmp_path / "target"),
            )

    def test_basic_restore_moves_file(self, repos, local_source, plugin_manager, tmp_path):
        """Lines 455-456: makedirs + os.replace move the file."""
        trash_file = tmp_path / "trash" / "$R123.txt"
        trash_file.parent.mkdir()
        trash_file.write_text("data")

        target = tmp_path / "restored" / "f.txt"

        svc = _trash_service(repos, plugin_manager)
        svc._restore_from_os_trash(str(trash_file), str(target))
        assert target.read_text() == "data"
        assert not trash_file.exists()
