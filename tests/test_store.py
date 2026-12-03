from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from sj_switchsave.app import Config, build_service_status, render_page
from sj_switchsave.store import (
    ACCOUNT_SAVE_TYPE,
    DEVICE_SAVE_TYPE,
    SAVE_META,
    SAVE_META_MAGIC,
    SAVE_META_REVISION,
    export_jksv_zip,
    import_jksv_backup,
    import_jksv_zip,
    inspect_jksv_directory,
    inspect_jksv_zip,
    list_games,
)


TITLE_ID = "0100123412341234"
ACCOUNT_UID = bytes.fromhex("00112233445566778899aabbccddeeff")


def metadata_bytes(
    account_uid: bytes = ACCOUNT_UID,
    application_id: str = TITLE_ID,
    save_data_type: int = ACCOUNT_SAVE_TYPE,
) -> bytes:
    return SAVE_META.pack(
        SAVE_META_MAGIC,
        SAVE_META_REVISION,
        int(application_id, 16),
        account_uid,
        0,
        save_data_type,
        0,
        0,
        123,
        1_700_000_000,
        0,
        32 * 1024 * 1024,
        16 * 1024 * 1024,
        42,
        1,
    )


def write_jksv_zip(path: Path, *, metadata: bytes | None = None, marker: str = "same") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(".nx_save_meta.bin", metadata or metadata_bytes())
        archive.writestr("slot/save.dat", marker.encode())
        archive.writestr("empty/", b"")


def write_jksv_directory(path: Path, *, metadata: bytes | None = None, marker: str = "same") -> None:
    (path / "slot").mkdir(parents=True)
    (path / "empty").mkdir()
    (path / ".nx_save_meta.bin").write_bytes(metadata or metadata_bytes())
    (path / "slot" / "save.dat").write_bytes(marker.encode())


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.mounts = {name: root / name for name in ("common_switch", "jksv", "emulator", "state")}
        for path in self.mounts.values():
            path.mkdir()
        self.config = Config(
            mounts=self.mounts,
            romm_url=None,
            romm_token=None,
            romm_token_reference="missing",
            web_username="admin",
            web_password="test-password",
            web_password_reference="environment",
            min_free_bytes=0,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_import_deduplicates_recompressed_payload_and_keeps_metadata_out_of_data(self):
        first = self.mounts["jksv"] / TITLE_ID / "first.zip"
        second = self.mounts["jksv"] / TITLE_ID / "renamed-and-recompressed.zip"
        write_jksv_zip(first)
        write_jksv_zip(second)
        one = import_jksv_zip(self.config, first, "main")
        two = import_jksv_zip(self.config, second, "main")
        self.assertFalse(one["deduplicated"])
        self.assertTrue(two["deduplicated"])
        self.assertEqual(one["revision_id"], two["revision_id"])
        revision = self.mounts["common_switch"] / one["common"]["relative_path"]
        manifest = json.loads((revision / "manifest.json").read_text())
        self.assertEqual(manifest["switch_save_metadata"]["account_uid"], ACCOUNT_UID.hex())
        self.assertEqual(manifest["source_time_kind"], "jksv_save_timestamp")
        self.assertFalse((revision / "data" / ".nx_save_meta.bin").exists())
        self.assertEqual((revision / "format" / ".nx_save_meta.bin").read_bytes(), metadata_bytes())

    def test_export_roundtrip_uses_real_template_and_never_overwrites(self):
        source = self.mounts["jksv"] / TITLE_ID / "seed.zip"
        write_jksv_zip(source)
        imported = import_jksv_zip(self.config, source, "main")
        exported = export_jksv_zip(self.config, TITLE_ID, "main", "restore.zip")
        target = self.mounts["jksv"] / exported["jksv"]["relative_path"]
        metadata, _, members = inspect_jksv_zip(target, TITLE_ID)
        self.assertEqual(metadata.account_uid, ACCOUNT_UID.hex())
        self.assertEqual(exported["revision_id"], imported["revision_id"])
        self.assertEqual([path.as_posix() for info, path in members if not info.is_dir()], ["slot/save.dat"])
        with self.assertRaisesRegex(ValueError, "never overwritten"):
            export_jksv_zip(self.config, TITLE_ID, "main", "restore.zip")

    def test_export_returns_to_observed_jksv_game_directory(self):
        source = self.mounts["jksv"] / "游戏显示名" / "seed.zip"
        write_jksv_zip(source)
        import_jksv_zip(self.config, source, "main")
        exported = export_jksv_zip(self.config, TITLE_ID, "main", "restore.zip")
        self.assertEqual(exported["jksv"]["relative_path"], "游戏显示名/restore.zip")
        self.assertFalse((self.mounts["jksv"] / TITLE_ID / "restore.zip").exists())

    def test_import_uses_metadata_title_id_for_named_folder(self):
        source = self.mounts["jksv"] / "中文游戏名" / "backup.zip"
        write_jksv_zip(source)
        imported = import_jksv_backup(self.config, source, "main")
        self.assertEqual(imported["title_id"], TITLE_ID)
        self.assertEqual(imported["source_format"], "zip")

    def test_directory_mode_uses_same_metadata_and_payload_rules(self):
        source = self.mounts["jksv"] / "中文游戏名" / "folder-backup"
        write_jksv_directory(source)
        metadata, _, members = inspect_jksv_directory(source)
        self.assertEqual(metadata.application_id, TITLE_ID)
        self.assertNotIn(Path(".nx_save_meta.bin"), members)
        imported = import_jksv_backup(self.config, source, "main")
        self.assertEqual(imported["title_id"], TITLE_ID)
        self.assertEqual(imported["source_format"], "directory")
        revision = self.mounts["common_switch"] / imported["common"]["relative_path"]
        self.assertFalse((revision / "data" / ".nx_save_meta.bin").exists())
        self.assertEqual((revision / "data" / "slot" / "save.dat").read_bytes(), b"same")

    def test_profile_binding_rejects_cross_user_import(self):
        first = self.mounts["jksv"] / TITLE_ID / "first.zip"
        second = self.mounts["jksv"] / TITLE_ID / "other-user.zip"
        write_jksv_zip(first)
        write_jksv_zip(second, metadata=metadata_bytes(bytes.fromhex("ffeeddccbbaa99887766554433221100")), marker="different")
        import_jksv_zip(self.config, first, "main")
        with self.assertRaisesRegex(ValueError, "different Switch AccountUid"):
            import_jksv_zip(self.config, second, "main")

    def test_invalid_archive_creates_no_revision(self):
        bad = self.mounts["jksv"] / TITLE_ID / "bad.zip"
        bad.parent.mkdir()
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr(".nx_save_meta.bin", metadata_bytes())
            archive.writestr("../escape", b"no")
        with self.assertRaisesRegex(ValueError, "unsafe ZIP path"):
            import_jksv_zip(self.config, bad, "main")
        self.assertFalse((self.mounts["common_switch"] / TITLE_ID).exists())

    def test_metadata_and_symlink_validation_fail_closed(self):
        wrong_title = self.mounts["jksv"] / TITLE_ID / "wrong-title.zip"
        write_jksv_zip(wrong_title, metadata=metadata_bytes(application_id="0100AAAAAAAAAAAA"))
        with self.assertRaisesRegex(ValueError, "Application ID"):
            import_jksv_zip(self.config, wrong_title, "main")

        device = self.mounts["jksv"] / TITLE_ID / "device-save.zip"
        write_jksv_zip(
            device,
            metadata=metadata_bytes(account_uid=bytes(16), save_data_type=DEVICE_SAVE_TYPE),
        )
        imported_device = import_jksv_zip(self.config, device, "device")
        manifest = json.loads(
            (
                self.mounts["common_switch"]
                / imported_device["common"]["relative_path"]
                / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["save_type"], "device")

        symlink_zip = self.mounts["jksv"] / TITLE_ID / "symlink.zip"
        with zipfile.ZipFile(symlink_zip, "w") as archive:
            archive.writestr(".nx_save_meta.bin", metadata_bytes())
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = 0o120777 << 16
            archive.writestr(link, "target")
        with self.assertRaisesRegex(ValueError, "symlink"):
            import_jksv_zip(self.config, symlink_zip, "main")

    def test_deleting_jksv_replica_does_not_delete_common_history(self):
        source = self.mounts["jksv"] / TITLE_ID / "seed.zip"
        write_jksv_zip(source)
        imported = import_jksv_zip(self.config, source, "main")
        source.unlink()
        revision = self.mounts["common_switch"] / imported["common"]["relative_path"]
        self.assertTrue((revision / "manifest.json").is_file())
        games = list_games(self.config)
        self.assertEqual(games[0]["head_revision_id"], imported["revision_id"])
        monitor = build_service_status(self.config, None, games)
        self.assertEqual(monitor["counts"]["revisions"], 1)
        self.assertEqual(monitor["counts"]["failed"], 0)
        page = render_page(None, "csrf", games, monitor).decode()
        self.assertIn(TITLE_ID, page)
        self.assertIn("Central head", page)
        self.assertIn("Not published", page)
        self.assertNotIn(ACCOUNT_UID.hex(), page)

    def test_save_waits_in_common_until_romm_has_matching_game(self):
        source = self.mounts["jksv"] / TITLE_ID / "not-yet-in-romm.zip"
        write_jksv_zip(source)
        imported = import_jksv_zip(self.config, source, "main")
        games = list_games(self.config)
        self.assertEqual(games[0]["head_revision_id"], imported["revision_id"])

        inventory = {
            "observed_at": "2026-08-09T00:00:00+00:00",
            "endpoints": [
                {"endpoint": "romm", "api_readable": True, "title_ids": []}
            ],
        }
        waiting = build_service_status(self.config, inventory, games)
        self.assertEqual(waiting["counts"]["pending"], 1)
        self.assertEqual(waiting["romm_buffer"]["waiting_count"], 1)
        self.assertEqual(waiting["romm_buffer"]["items"][0]["state"], "waiting_for_romm")
        self.assertIn("Waiting for this game to be added to RomM", render_page(None, "csrf", games, waiting).decode())

        inventory["endpoints"][0]["title_ids"] = [TITLE_ID]
        ready = build_service_status(self.config, inventory, games)
        self.assertEqual(ready["counts"]["pending"], 0)
        self.assertEqual(ready["romm_buffer"]["waiting_count"], 0)
        self.assertEqual(ready["romm_buffer"]["items"], [])
        self.assertIn("Matching RomM game found", render_page(None, "csrf", games, ready).decode())


if __name__ == "__main__":
    unittest.main()

class HashDomainMigrationTests(StoreTests):
    def test_migrated_domain_deduplicates_and_exports_without_rewriting_history(self):
        from sj_switchsave.store import _connect, content_tree_hash
        from sj_switchsave.sync import ensure_sync_schema
        ensure_sync_schema(self.config)
        connection = _connect(self.config)
        with connection:
            connection.execute("INSERT INTO service_state(key,value,updated_at) VALUES ('content_tree_hash_domain','gamevaultops-tree-v1','now')")
        connection.close()
        first = self.mounts['jksv'] / TITLE_ID / 'first.zip'
        second = self.mounts['jksv'] / TITLE_ID / 'second.zip'
        write_jksv_zip(first)
        write_jksv_zip(second)
        one = import_jksv_zip(self.config, first, 'main')
        revision = self.mounts['common_switch'] / one['common']['relative_path']
        manifest_before = (revision / 'manifest.json').read_bytes()
        expected = content_tree_hash(revision / 'data', domain='gamevaultops-tree-v1')[0]
        self.assertEqual(one['content_hash'], expected)
        self.assertEqual(import_jksv_zip(self.config, second, 'main')['revision_id'], one['revision_id'])
        export_jksv_zip(self.config, TITLE_ID, 'main', 'restore.zip')
        self.assertEqual((revision / 'manifest.json').read_bytes(), manifest_before)
