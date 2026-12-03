import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from sj_switchsave.nxsync import inspect_archive, publish_archive


class NxsyncArchiveTests(unittest.TestCase):
    def test_official_archive_restores_with_different_index_display_metadata(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            cloud = root / "NXSync"
            identity = {
                "title_id": "0100770008DD8000",
                "device_id": "SWITCH-OLED",
                "profile_uid": "FFEEDDCCBBAA99887766554433221100",
                "profile_name": "Player",
                "revision_id": "a" * 64,
                "parent_revision_id": None,
                "parent_revision_ids": [],
                "created_utc": "2024-12-02T030000Z",
                "file_count": 2,
                "uncompressed_bytes": 6,
                "payload_sha256": "54c0d639d621a7459ab859de3afb20ea4866e8942fc3683353c1ec8faef557ca",
            }
            manifest = {
                **identity, "schema": "nxsync-backup", "format_version": 2,
                "payload_hash_algorithm": "sha256-tree-v1",
                "title_name": "Title 0100770008DD8000", "game_version": "",
            }
            archive_path = root / "original.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("save/", b"")
                archive.writestr("save/system", b"123")
                archive.writestr("save/system_backup", b"456")
                archive.writestr("nxsync-metadata.json", json.dumps(manifest))
            archive_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            archive_size = archive_path.stat().st_size
            relative = (
                f"SWITCH-OLED/profile-{identity['profile_uid']}/{identity['title_id']}/"
                f"2024-12-02T030000Z_{archive_sha256[:12]}.zip"
            )
            target = cloud / relative
            target.parent.mkdir(parents=True)
            archive_path.rename(target)
            index = {
                **identity, "schema": "nxsync-cloud-head", "index_version": 1,
                "title_name": "MONSTER HUNTER GENERATIONS ULTIMATE", "game_version": "1.4.0",
                "archive_sha256": archive_sha256, "archive_size": archive_size,
                "archive_remote_path": f"/NXSync/{relative}",
            }
            destination = root / "readback"
            restored = inspect_archive(cloud, index, destination)
            self.assertEqual(restored, manifest)
            self.assertEqual((destination / "system").read_bytes(), b"123")
            self.assertEqual((destination / "system_backup").read_bytes(), b"456")
            for changes in (
                {"title_id": "0100770008DD8001"},
                {"profile_uid": "0" * 32},
                {"revision_id": "b" * 64},
                {"parent_revision_id": "b" * 64, "parent_revision_ids": ["b" * 64]},
                {"payload_sha256": "b" * 64},
                {"archive_sha256": "b" * 64},
                {"file_count": 1},
            ):
                with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "NXSync"):
                    inspect_archive(cloud, {**index, **changes}, root / "rejected")

    def test_published_revision_uses_nxsync_tree_hash_and_can_be_read(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / "common"
            source.mkdir()
            (source / "system").write_bytes(b"first valid save")
            parent = "a" * 64
            identity = {
                "title_id": "0100123412341234",
                "title_name": "Example game",
                "game_version": "1.0.0",
                "profile_name": "Player",
                "profile_uid": "FFEEDDCCBBAA99887766554433221100",
                "save_data_id": "0000000000000001",
            }
            head = publish_archive(root / "NXSync", source, identity, parent,
                                   "2024-12-02T03:00:00Z", "common-id")
            self.assertEqual(head["parent_revision_ids"], [parent])
            self.assertEqual(head["created_utc"], "2024-12-02T030000Z")
            cloud = root / "NXSync"
            index = next((cloud / "_index/titles").rglob("*.json"))
            self.assertIn('\n  "schema": "nxsync-cloud-head"', index.read_text())
            with zipfile.ZipFile(root / head["archive_remote_path"].lstrip("/")) as archive:
                self.assertIn(b'\n  "schema": "nxsync-backup"', archive.read("nxsync-metadata.json"))
            self.assertEqual(head["payload_sha256"],
                             "fca8633f5faac89c769941741e362d84256bdfe900b99343558b303914a68440")
            destination = root / "received"
            destination.mkdir()
            inspect_archive(root / "NXSync", head, destination)
            self.assertEqual((destination / "system").read_bytes(), b"first valid save")
            rejected = root / "rejected"
            rejected.mkdir()
            with self.assertRaisesRegex(ValueError, "identity"):
                inspect_archive(root / "NXSync", {**head, "profile_name": "Other player"}, rejected)
            with self.assertRaisesRegex(ValueError, "checksum"):
                inspect_archive(root / "NXSync", {**head, "archive_sha256": "b" * 64}, rejected)


class NxsyncReconciliationTests(unittest.TestCase):
    def test_reconciles_updates_but_preserves_parallel_edits(self):
        from unittest.mock import patch

        from sj_switchsave.app import Config
        from sj_switchsave.nxsync import CONSOLE
        from sj_switchsave.store import _connect, select_head
        from sj_switchsave.sync import _head_revision, _import_payload_directory, run_sync

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            mounts = {name: root / name for name in ("common_switch", "jksv", "emulator", "state", "nxsync")}
            for path in mounts.values():
                path.mkdir()
            config = Config(mounts, None, None, "missing", "admin", None, "missing", min_free_bytes=0)
            title, uid = "0100123412341234", "FFEEDDCCBBAA99887766554433221100"
            profile = "switch-default"
            connection = _connect(config)
            try:
                with connection:
                    connection.execute(
                        "INSERT INTO profile_bindings VALUES ('switch',?,'jksv',?)",
                        (profile, bytes.fromhex(uid)[::-1].hex()),
                    )
            finally:
                connection.close()
            cloud = mounts["nxsync"] / "NXSync"
            source = mounts["state"] / "fixture"
            source.mkdir()
            identity = {"title_id": title, "title_name": "Example game", "game_version": "1.0.0",
                        "profile_name": "Player", "profile_uid": uid, "save_data_id": "0000000000000001"}

            def console(data, parent, name):
                (source / "system").write_bytes(data)
                with patch("sj_switchsave.nxsync.BRIDGE", CONSOLE):
                    return publish_archive(cloud, source, identity, parent, "2024-12-02T02:00:00Z", name)

            first = console(b"first console save", "a" * 64, "console-1")
            self.assertEqual(run_sync(config)["revisions_ingested"], 1)
            common = _head_revision(config, title, profile)
            self.assertEqual(common["source_kind"], "nxsync")
            (source / "system").write_bytes(b"later NAS save")
            edited = _import_payload_directory(config, source, title, profile, source_kind="fixture",
                                               source_mount_id="state", source_time=None)
            select_head(config, title, profile, edited["revision_id"])
            self.assertEqual(run_sync(config)["failures"], 0)
            bridge = cloud / "_index/titles" / title / f"GAMEVAULTOPS_{uid}.json"
            import json

            update = json.loads(bridge.read_text())
            self.assertEqual(update["parent_revision_id"], first["revision_id"])
            console(b"parallel console edit", first["revision_id"], "console-2")
            self.assertEqual(run_sync(config)["conflicts"], 1)
            self.assertEqual(_head_revision(config, title, profile)["revision_id"], edited["revision_id"])
            console(b"console played after restore", update["revision_id"], "console-3")
            self.assertEqual(run_sync(config)["conflicts"], 0)
            verified = _head_revision(config, title, profile)
            self.assertEqual(verified["source_kind"], "nxsync")
            self.assertEqual(
                (mounts["common_switch"] / verified["common_relative_path"] / "data/system").read_bytes(),
                b"console played after restore",
            )
            # A valid but older immutable archive can be replayed as the mutable device head.
            device_head = cloud / "_index/titles" / title / f"{CONSOLE}_{uid}.json"
            device_head.write_text(json.dumps(first))
            self.assertEqual(run_sync(config)["conflicts"], 1)
            self.assertEqual(_head_revision(config, title, profile)["revision_id"], verified["revision_id"])

class ConfigurableNxsyncDeviceTests(unittest.TestCase):
    def test_configured_console_device_is_ingested(self):
        from unittest.mock import patch
        from sj_switchsave.app import Config
        from sj_switchsave.store import _connect
        from sj_switchsave.sync import run_sync, _head_revision
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            mounts = {name: root / name for name in ('common_switch', 'jksv', 'emulator', 'state', 'nxsync')}
            for path in mounts.values():
                path.mkdir()
            with patch.dict('os.environ', {'SJ_SWITCHSAVE_NXSYNC_DEVICE_IDS': 'SECOND-SWITCH'}, clear=True):
                config = Config.from_env()
            import dataclasses
            config = dataclasses.replace(config, mounts=mounts, min_free_bytes=0)
            uid = 'FFEEDDCCBBAA99887766554433221100'
            connection = _connect(config)
            with connection:
                connection.execute("INSERT INTO profile_bindings VALUES ('switch','switch-default','jksv',?)", (bytes.fromhex(uid)[::-1].hex(),))
            connection.close()
            source = root / 'source'
            source.mkdir()
            (source / 'save').write_bytes(b'console save')
            identity = {'title_id': '0100123412341234', 'title_name': 'Game', 'game_version': '', 'profile_name': 'Player', 'profile_uid': uid, 'save_data_id': '1'}
            with patch('sj_switchsave.nxsync.BRIDGE', 'SECOND-SWITCH'):
                publish_archive(mounts['nxsync'] / 'NXSync', source, identity, 'a' * 64, '2024-12-02T02:00:00Z', 'revision')
            result = run_sync(config)
            self.assertEqual(result['revisions_ingested'], 1)
            self.assertIsNotNone(_head_revision(config, identity['title_id'], 'switch-default'))
