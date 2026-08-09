from __future__ import annotations

import dataclasses
import json
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sj_switchsave.app import Config
from sj_switchsave.store import SAVE_META, SAVE_META_MAGIC, SAVE_META_REVISION, list_games
from sj_switchsave.sync import (
    _discover_jksv,
    _extract_romm_zip,
    _promote_if_newer,
    _romm_slot,
    _sync_aerofoil,
    get_settings,
    promote_jksv_golden,
    resolve_jksv_profile,
    sync_status,
    update_settings,
)


class AeroFoilHandler(BaseHTTPRequestHandler):
    archive = b""
    uploads: list[bytes] = []

    def do_GET(self):
        if self.path == "/api/saves/list":
            payload = json.dumps(
                {
                    "saves": [
                        {
                            "title_id": "0100123412341234",
                            "save_id": "remote-v1",
                            "created_at": "2026-08-09T08:00:00Z",
                            "created_ts": 1786262400,
                        }
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        elif self.path == "/api/saves/download/0100123412341234/remote-v1.zip":
            payload = self.archive
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
        else:
            self.send_error(404)
            return
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path != "/api/saves/upload/0100123412341234":
            self.send_error(404)
            return
        length = int(self.headers["Content-Length"])
        self.uploads.append(self.rfile.read(length))
        payload = json.dumps(
            {
                "success": True,
                "save_id": "bridge-v2",
                "created_at": "2026-08-10T08:00:00Z",
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.mounts = {
            name: root / name
            for name in ("common_switch", "jksv", "emulator", "state")
        }
        for path in self.mounts.values():
            path.mkdir()
        self.config = Config(
            mounts=self.mounts,
            romm_url=None,
            romm_token=None,
            romm_token_reference="missing",
            web_username="admin",
            web_password=None,
            web_password_reference="missing",
            min_free_bytes=0,
            romm_platform_ids=(2,),
        )

    def tearDown(self):
        self.temp.cleanup()

    def _romm_zip(self, name: str, payload: bytes) -> Path:
        target = self.mounts["state"] / name
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("0100123412341234/save.dat", payload)
        return target

    def _jksv_zip(
        self,
        folder: str,
        name: str,
        payload: bytes,
        *,
        account_uid: bytes = bytes.fromhex("00112233445566778899aabbccddeeff"),
        save_type: int = 1,
        timestamp: int = 1_700_000_000,
    ) -> Path:
        target = self.mounts["jksv"] / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        metadata = SAVE_META.pack(
            SAVE_META_MAGIC,
            SAVE_META_REVISION,
            int("0100123412341234", 16),
            account_uid,
            0,
            save_type,
            0,
            0,
            123,
            timestamp,
            0,
            32 * 1024 * 1024,
            16 * 1024 * 1024,
            42,
            1,
        )
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr(".nx_save_meta.bin", metadata)
            archive.writestr("save.dat", payload)
        return target

    def test_settings_are_persisted_and_interval_is_bounded(self):
        self.assertEqual(get_settings(self.config)["file_interval_seconds"], 60)
        changed = update_settings(
            self.config, sync_enabled=False, file_interval_seconds=1
        )
        self.assertFalse(changed["sync_enabled"])
        self.assertEqual(changed["file_interval_seconds"], 15)
        self.assertIsNone(sync_status(self.config)["last_run"])
        self.assertEqual(_romm_slot("switch-default"), "autosave")
        self.assertEqual(_romm_slot("switch-device"), "autosave-switch-device")

    def test_romm_zip_becomes_common_head_and_deduplicates(self):
        archive = self._romm_zip("save.zip", b"one")
        first = _extract_romm_zip(
            self.config,
            archive,
            "0100123412341234",
            "switch-default",
            "2026-08-09T08:00:00+00:00",
        )
        self.assertEqual(_promote_if_newer(self.config, first), "head")
        second = _extract_romm_zip(
            self.config,
            archive,
            "0100123412341234",
            "switch-default",
            "2026-08-09T08:00:00+00:00",
        )
        self.assertTrue(second["deduplicated"])
        self.assertEqual(_promote_if_newer(self.config, second), "head")
        data = (
            self.mounts["common_switch"]
            / first["title_id"]
            / first["profile_id"]
            / "revisions"
            / first["revision_id"]
            / "data"
            / "save.dat"
        )
        self.assertEqual(data.read_bytes(), b"one")

    def test_aerofoil_api_imports_and_publishes_common_heads(self):
        archive_path = self._romm_zip("aerofoil-source.zip", b"from-switch")
        AeroFoilHandler.archive = archive_path.read_bytes()
        AeroFoilHandler.uploads.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), AeroFoilHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = dataclasses.replace(
            self.config,
            aerofoil_url=f"http://127.0.0.1:{server.server_port}",
            aerofoil_username="switch-user",
            aerofoil_password="secret",
            aerofoil_password_reference="environment",
            aerofoil_profile_id="switch-default",
        )
        counts = {
            key: 0
            for key in (
                "files_seen",
                "revisions_ingested",
                "downloads",
                "uploads",
                "no_ops",
                "conflicts",
                "failures",
            )
        }
        try:
            _sync_aerofoil(config, counts)
            self.assertEqual(counts["downloads"], 1)
            self.assertEqual(counts["uploads"], 0)

            newer = _extract_romm_zip(
                config,
                self._romm_zip("newer-romm.zip", b"from-romm"),
                "0100123412341234",
                "switch-default",
                "2026-08-10T08:00:00+00:00",
            )
            self.assertEqual(_promote_if_newer(config, newer), "head")
            _sync_aerofoil(config, counts)
            self.assertEqual(counts["uploads"], 1)
            self.assertTrue(AeroFoilHandler.uploads)
            self.assertIn(b"save.dat", AeroFoilHandler.uploads[0])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_generated_jksv_exports_are_not_reingested(self):
        source = self._jksv_zip("游戏名", "backup.zip", b"one")
        generated = self._jksv_zip(
            "游戏名", "SJ-SwitchSave-latest-revision.zip", b"two"
        )
        discovered = _discover_jksv(self.mounts["jksv"])
        self.assertIn(source, discovered)
        self.assertNotIn(generated, discovered)

    def test_jksv_profiles_follow_real_account_and_device_identity(self):
        default = self._jksv_zip("游戏名", "ShinJi.zip", b"one")
        self.assertEqual(resolve_jksv_profile(self.config, default), "switch-default")
        promote_jksv_golden(self.config, [default])

        other = self._jksv_zip(
            "游戏名",
            "Mo.zip",
            b"two",
            account_uid=bytes.fromhex("ffeeddccbbaa99887766554433221100"),
        )
        device = self._jksv_zip(
            "游戏名", "Device.zip", b"three", account_uid=bytes(16), save_type=3
        )
        self.assertEqual(resolve_jksv_profile(self.config, other), "switch-ffeeddccbbaa")
        self.assertEqual(resolve_jksv_profile(self.config, device), "switch-device")
        result = promote_jksv_golden(self.config, [other, device])
        self.assertEqual(len(result["selected"]), 2)
        self.assertEqual(
            {game["profile_id"] for game in list_games(self.config)},
            {"switch-default", "switch-ffeeddccbbaa", "switch-device"},
        )

    def test_golden_override_is_one_time_then_newest_wins_again(self):
        later = _extract_romm_zip(
            self.config,
            self._romm_zip("later.zip", b"test-version"),
            "0100123412341234",
            "switch-default",
            "2026-08-09T08:00:00+00:00",
        )
        _promote_if_newer(self.config, later)
        golden = self._jksv_zip("游戏名", "Golden.zip", b"golden")
        result = promote_jksv_golden(self.config, [golden])
        selected = result["selected"][0]
        current = next(game for game in list_games(self.config) if game["profile_id"] == "switch-default")
        self.assertEqual(current["head_revision_id"], selected["revision_id"])
        self.assertTrue(
            (self.mounts["jksv"] / "游戏名" / f"SJ-SwitchSave-latest-{selected['revision_id']}.zip").is_file()
        )

        newest = _extract_romm_zip(
            self.config,
            self._romm_zip("newest.zip", b"real-new-version"),
            "0100123412341234",
            "switch-default",
            "2026-08-10T08:00:00+00:00",
        )
        self.assertEqual(_promote_if_newer(self.config, newest), "head")


if __name__ == "__main__":
    unittest.main()
