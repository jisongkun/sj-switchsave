from __future__ import annotations

import dataclasses
import hashlib
import shutil
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from sj_switchsave.app import Config, utc_now
from sj_switchsave.store import _connect
from sj_switchsave.sync import (
    _extract_romm_zip, _head_revision, _import_payload_directory,
    _promote_if_newer, _romm_content_hash, ensure_sync_schema, run_sync,
)


TITLE = "0100770008DD8000"
OTHER = "0100123412341234"
DEFAULT = "switch-default"
SECONDARY = "switch-secondary"
STAMP = "2026-01-02T03:04:05Z"


def content_hash(title, data):
    entry_hash = hashlib.md5(data).hexdigest()
    return hashlib.md5(f"{title}/system:{entry_hash}".encode()).hexdigest()


class RomMInteropTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        mounts = {name: Path(directory.name) / name for name in ("common_switch", "state", "jksv", "emulator")}
        for mount in mounts.values():
            mount.mkdir()
        self.config = Config(
            mounts=mounts, romm_url="http://romm.invalid", romm_token="test",
            romm_token_reference="test", web_username="admin", web_password=None,
            web_password_reference="missing", min_free_bytes=0, romm_platform_ids=(2,),
        )
        self.inventory = []
        self.archives = {}
        self.downloads = []
        self.server_content_hashes = {}
        self.server_times = {}
        self.upload_error = None
        self.force_download = False
        self.roms = [{"id": 20, "title_id": TITLE}, {"id": 10, "title_id": OTHER}, {"id": 5}]

    def archive(self, name, title, data):
        path = self.config.mounts["state"] / name
        with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(f"{title}/", "")
            archive.writestr(f"{title}/system", data)
        return path

    def api(self, _config, _method, path, *, payload=None):
        if path.startswith("/api/roms?"):
            return {"items": self.roms}
        if path == "/api/devices":
            return {"device_id": "gamevault"}
        if path == "/api/sync/negotiate":
            self.inventory.append(payload)
            matching_id = 10 + len(self.inventory)
            operations = [
                {"rom_id": rom_id, "slot": slot, "action": "download", "save_id": save_id,
                 "emulator": "eden_duo", "server_updated_at": self.server_times.get(save_id, STAMP)}
                for save_id, (rom_id, slot, _) in self.archives.items()
            ]
            for operation in operations:
                operation["server_content_hash"] = self.server_content_hashes.get(operation["save_id"])
            if payload["saves"] and not self.force_download:
                local_keys = {(save["rom_id"], save["slot"]) for save in payload["saves"]}
                operations = [op for op in operations if (op["rom_id"], op["slot"]) not in local_keys]
                for save in payload["saves"]:
                    expected = self.expected_server_hash
                    action = "no_op" if save["content_hash"] == expected else "upload"
                    operations.append({"rom_id": save["rom_id"], "slot": save["slot"], "action": action})
            return {"session_id": matching_id, "operations": operations}
        if path.startswith("/api/sync/sessions/"):
            return {}
        self.fail(f"Unexpected API call: {path}")

    def download(self, _config, path, target):
        save_id = int(path.split("/")[3])
        self.downloads.append(save_id)
        shutil.copyfile(self.archives[save_id][2], target)

    def run_sync(self, expected_failures=0):
        with (
            patch("sj_switchsave.sync._api", side_effect=self.api),
            patch("sj_switchsave.sync._download", side_effect=self.download),
            patch("sj_switchsave.sync._multipart_upload", return_value={"id": 99}, side_effect=self.upload_error) as upload,
        ):
            result = run_sync(self.config)
        self.assertEqual(result["failures"], expected_failures)
        return result, upload

    def test_empty_store_imports_only_the_default_slot_for_a_mapped_title(self):
        self.archives = {
            1: (20, "autosave", self.archive("eden.zip", TITLE, b"Eden progress")),
            2: (20, "autosave-switch-secondary", self.archive("secondary.zip", TITLE, b"secondary")),
            3: (20, "speedrun", self.archive("manual.zip", TITLE, b"manual")),
            4: (999, "autosave", self.archive("unmapped.zip", OTHER, b"unmapped")),
            5: (20, None, self.archive("unfiled.zip", TITLE, b"unfiled")),
        }
        result, _ = self.run_sync()
        self.assertEqual(self.inventory[0]["rom_ids"], [10, 20])
        self.assertEqual(self.inventory[0]["saves"], [])
        self.assertNotIn("emulators", self.inventory[0])
        self.assertTrue(self.inventory[0]["restore_unlisted"])
        self.assertEqual(self.downloads, [1])
        self.assertEqual(result["revisions_ingested"], 1)
        head = _head_revision(self.config, TITLE, DEFAULT)
        self.assertIsNotNone(head)
        self.assertIsNone(_head_revision(self.config, TITLE, SECONDARY))

        # The server omitted its content hash on download. Use its canonical
        # ZIP hash for the next negotiation, rather than the container bytes.
        self.expected_server_hash = content_hash(TITLE, b"Eden progress")
        _, upload = self.run_sync()
        self.assertEqual(self.inventory[-1]["saves"][0]["content_hash"], self.expected_server_hash)
        self.assertEqual(_head_revision(self.config, TITLE, DEFAULT)["revision_id"], head["revision_id"])
        upload.assert_not_called()

    def test_rom_scope_is_batched_at_romm_limit(self):
        self.roms = [{"id": index, "title_id": f"0100{index:012X}"} for index in range(1, 503)]
        self.run_sync()
        scopes = [payload["rom_ids"] for payload in self.inventory]
        self.assertEqual(scopes, [list(range(1, 501)), [501, 502]])

    def test_migrated_profile_keeps_original_slot_and_registered_rom(self):
        ensure_sync_schema(self.config)
        connection = _connect(self.config)
        try:
            with connection:
                connection.execute("INSERT INTO service_state VALUES ('content_tree_hash_domain','gamevaultops-tree-v1',?)", (utc_now(),))
                connection.execute("UPDATE settings SET value=? WHERE key='default_profile_id'", (SECONDARY,))
        finally:
            connection.close()
        self.archives = {1: (20, "autosave-" + SECONDARY, self.archive("legacy.zip", TITLE, b"legacy"))}
        self.run_sync()
        self.assertEqual(self.downloads, [1])
        self.roms.insert(0, {"id": 25, "title_id": TITLE})
        self.expected_server_hash = content_hash(TITLE, b"legacy")
        self.run_sync()
        saves = [item for call in self.inventory for item in call["saves"]]
        self.assertEqual([(save["rom_id"], save["slot"], save["emulator"]) for save in saves],
                         [(20, "autosave-" + SECONDARY, f"GameVaultOps ({SECONDARY})")])

    def test_new_local_revision_negotiates_the_same_zip_hash_as_romm(self):
        source = self.archive("local.zip", TITLE, b"same save")
        result = _extract_romm_zip(self.config, source, TITLE, DEFAULT, STAMP)
        _promote_if_newer(self.config, result)
        self.expected_server_hash = content_hash(TITLE, b"same save")
        for _ in range(2):
            _, upload = self.run_sync()
            self.assertEqual(self.inventory[-1]["saves"][0]["content_hash"], self.expected_server_hash)
            upload.assert_not_called()

    def test_uses_existing_server_hash_when_download_layout_differs(self):
        # Import an older unwrapped ZIP. The next generated ZIP adds the
        # Title ID wrapper, so its digest differs despite the same payload.
        path = self.config.mounts["state"] / "unwrapped.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("system", b"old archive layout")
        entry_hash = hashlib.md5(b"old archive layout").hexdigest()
        self.expected_server_hash = hashlib.md5(f"system:{entry_hash}".encode()).hexdigest()
        self.archives[1] = (20, "autosave", path)
        self.server_content_hashes[1] = self.expected_server_hash
        self.run_sync()

        _, upload = self.run_sync()
        self.assertEqual(self.inventory[-1]["saves"][0]["content_hash"], self.expected_server_hash)
        upload.assert_not_called()

    def test_hash_uses_sorted_zip_members_and_raw_bytes_for_a_plain_file(self):
        target = self.config.mounts["state"] / "unordered.zip"
        with ZipFile(target, "w") as archive:
            archive.writestr("z", b"second")
            archive.writestr("directory/", b"")
            archive.writestr("directory/a", b"first")
        first = hashlib.md5(b"first").hexdigest()
        second = hashlib.md5(b"second").hexdigest()
        expected = hashlib.md5(f"directory/a:{first}\nz:{second}".encode()).hexdigest()
        self.assertEqual(_romm_content_hash(target), expected)
        target.write_bytes(b"plain save")
        self.assertEqual(_romm_content_hash(target), hashlib.md5(b"plain save").hexdigest())

    def test_restored_romm_bytes_use_observed_time_without_changing_history(self):
        old_zip = self.archive("old.zip", TITLE, b"old save")
        updated_zip = self.archive("updated.zip", TITLE, b"updated save")
        old = _extract_romm_zip(self.config, old_zip, TITLE, DEFAULT, STAMP)
        _promote_if_newer(self.config, old)
        updated = _extract_romm_zip(self.config, updated_zip, TITLE, DEFAULT, "2026-01-03T00:00:00Z")
        _promote_if_newer(self.config, updated)
        historical = self.config.mounts["common_switch"] / TITLE / DEFAULT / "revisions" / old["revision_id"] / "manifest.json"
        original_manifest = historical.read_bytes()
        self.force_download = True
        self.archives = {1: (20, "autosave", old_zip)}

        self.server_times[1] = "2026-01-03T00:01:00Z"
        result, _ = self.run_sync()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(_head_revision(self.config, TITLE, DEFAULT)["revision_id"], updated["revision_id"])

        self.server_times[1] = "2026-01-04T00:00:00Z"
        result, _ = self.run_sync()
        self.assertEqual(result["revisions_ingested"], 0)
        self.assertEqual(_head_revision(self.config, TITLE, DEFAULT)["revision_id"], old["revision_id"])
        self.assertEqual(historical.read_bytes(), original_manifest)

        # An out-of-order observation cannot overwrite the restored Common head.
        self.archives = {2: (20, "autosave", updated_zip)}
        self.server_times[2] = "2026-01-03T23:00:00Z"
        self.run_sync()
        self.assertEqual(_head_revision(self.config, TITLE, DEFAULT)["revision_id"], old["revision_id"])

    def test_first_negotiation_discovers_configured_peanuts_profile(self):
        self.config = dataclasses.replace(self.config, peanuts_native_bindings=((TITLE, SECONDARY),))
        self.archives = {1: (20, "autosave-switch-secondary", self.archive("peanuts.zip", TITLE, b"profile save"))}
        self.run_sync()
        self.assertIsNotNone(_head_revision(self.config, TITLE, SECONDARY))
        self.assertIsNone(_head_revision(self.config, TITLE, DEFAULT))

    def test_peanuts_upload_conflict_preserves_local_revision_and_does_not_force(self):
        source = self.config.mounts["state"] / "peanuts"
        source.mkdir()
        (source / "system").write_bytes(b"unsynced progress")
        local = _import_payload_directory(
            self.config, source, TITLE, DEFAULT, source_kind="peanuts_native",
            source_mount_id="state", source_time=STAMP,
        )
        _promote_if_newer(self.config, local)
        self.expected_server_hash = "other hash"
        self.upload_error = urllib.error.HTTPError("http://romm.invalid", 409, "Slot moved", {}, None)
        result, upload = self.run_sync()
        query = upload.call_args.args[1]
        self.assertIn("overwrite=false", query)
        self.assertIn("autocleanup=false", query)
        self.assertIn("content_hash=", query)
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(result["uploads"], 0)
        self.assertEqual(_head_revision(self.config, TITLE, DEFAULT)["revision_id"], local["revision_id"])

    def test_known_secondary_profile_cannot_import_default_or_named_slots(self):
        source = self.archive("local-other-title.zip", OTHER, b"keep local")
        result = _extract_romm_zip(self.config, source, OTHER, SECONDARY, STAMP)
        _promote_if_newer(self.config, result)
        self.expected_server_hash = content_hash(OTHER, b"keep local")
        self.archives = {
            1: (20, "autosave", self.archive("default.zip", TITLE, b"default account")),
            2: (20, "autosave-switch-secondary", self.archive("secondary.zip", TITLE, b"secondary account")),
            3: (20, "manual", self.archive("manual.zip", TITLE, b"manual")),
        }
        result, upload = self.run_sync()
        self.assertEqual(self.downloads, [1, 2])
        self.assertEqual(result["revisions_ingested"], 2)
        for profile, expected in ((DEFAULT, b"default account"), (SECONDARY, b"secondary account")):
            head = _head_revision(self.config, TITLE, profile)
            path = self.config.mounts["common_switch"] / head["common_relative_path"] / "data" / "system"
            self.assertEqual(path.read_bytes(), expected)
        upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
