from __future__ import annotations

import dataclasses
import base64
import hashlib
import http.client
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from sj_switchsave.app import (
    Config,
    InventoryServer,
    build_inventory,
    inspect_romm,
    load_latest_inventory,
    render_page,
    save_inventory,
)


def tree_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(str(path.stat().st_mtime_ns).encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


class RomMHandler(BaseHTTPRequestHandler):
    methods: list[str] = []
    paths: list[str] = []

    def do_GET(self):
        self.methods.append("GET")
        self.paths.append(self.path)
        payload = json.dumps({"items": [{"id": 1, "name": "中文游戏名", "fs_name": "Game [0100123412341234].xci"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.mounts = {name: self.root / name for name in ("common_switch", "jksv", "emulator", "state")}
        for path in self.mounts.values():
            path.mkdir()
        app_dir = self.mounts["jksv"] / "0100123412341234"
        app_dir.mkdir()
        with zipfile.ZipFile(app_dir / "backup.zip", "w") as archive:
            archive.writestr(".nx_save_meta.bin", b"metadata")
            archive.writestr("save.dat", b"payload")
        profile = "12345678-1234-1234-1234-123456789abc"
        (self.mounts["emulator"] / "user" / "save" / "account" / profile / "0100123412341234" / "0").mkdir(parents=True)
        self.config = Config(
            mounts=self.mounts,
            romm_url=None,
            romm_token="never-persist-this-secret",
            romm_token_reference="environment",
            web_username="admin",
            web_password="another-secret",
            web_password_reference="environment",
            min_free_bytes=0,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_inventory_does_not_mutate_source_mounts(self):
        before = {name: tree_fingerprint(path) for name, path in self.mounts.items() if name != "state"}
        inventory = build_inventory(self.config)
        save_inventory(self.config, inventory)
        after = {name: tree_fingerprint(path) for name, path in self.mounts.items() if name != "state"}
        self.assertEqual(before, after)
        jksv = next(item for item in inventory["endpoints"] if item["endpoint"] == "jksv")
        self.assertEqual(jksv["application_id_layout"], "observed")
        self.assertEqual(jksv["stable_metadata_sample_count"], 1)

    def test_snapshot_uses_logical_refs_and_contains_no_secrets(self):
        inventory = build_inventory(self.config)
        save_inventory(self.config, inventory)
        encoded = json.dumps(load_latest_inventory(self.config), ensure_ascii=False)
        self.assertNotIn(self.config.romm_token, encoded)
        self.assertNotIn(self.config.web_password, encoded)
        jksv = next(item for item in inventory["endpoints"] if item["endpoint"] == "jksv")
        app_ref = jksv["application_id_directories"][0]
        self.assertEqual(app_ref, {"mount_id": "jksv", "relative_path": "0100123412341234"})
        connection = sqlite3.connect(self.mounts["state"] / "sj-switchsave.sqlite3")
        try:
            db_text = " ".join(str(value) for row in connection.iterdump() for value in [row])
        finally:
            connection.close()
        self.assertNotIn(self.config.romm_token, db_text)
        self.assertNotIn(self.config.web_password, db_text)

    def test_overlap_disables_future_writes(self):
        nested = self.mounts["common_switch"] / "nested"
        nested.mkdir()
        config = dataclasses.replace(self.config, mounts={**self.mounts, "jksv": nested})
        inventory = build_inventory(config)
        conflicts = {item["mount_id"]: item for item in inventory["mounts"]}
        self.assertEqual(conflicts["common_switch"]["status"], "path_conflict")
        self.assertEqual(conflicts["jksv"]["future_write"], "disabled")

    def test_romm_inventory_uses_get_only(self):
        RomMHandler.methods.clear()
        RomMHandler.paths.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), RomMHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = dataclasses.replace(
                self.config,
                romm_url=f"http://127.0.0.1:{server.server_port}",
                romm_platform_ids=(2,),
            )
            result = inspect_romm(config)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(RomMHandler.methods, ["GET"])
        self.assertIn("platform_ids=2", RomMHandler.paths[0])
        self.assertTrue(result["api_readable"])
        self.assertEqual(result["title_id_mapping_count"], 1)
        self.assertEqual(result["title_ids"], ["0100123412341234"])
        self.assertEqual(result["title_names"], {"0100123412341234": "中文游戏名"})

    def test_web_page_requires_auth_and_rescan_only_writes_state(self):
        before = {name: tree_fingerprint(path) for name, path in self.mounts.items() if name != "state"}
        server = InventoryServer(("127.0.0.1", 0), self.config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        auth = base64.b64encode(b"admin:another-secret").decode()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/")
            self.assertEqual(connection.getresponse().status, 401)
            connection.close()

            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/", headers={"Authorization": f"Basic {auth}"})
            response = connection.getresponse()
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn("Run inventory", page)
            self.assertIn("Service monitor", page)
            self.assertIn("SQLite", page)
            self.assertIn("Sync now", page)
            self.assertIn("Automatic sync enabled", page)
            self.assertIn("Sync interval (seconds)", page)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
            connection.close()

            body = f"csrf_token={csrf}"
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request(
                "POST",
                "/api/rescan",
                body=body,
                headers={
                    "Authorization": f"Basic {auth}",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Content-Length": str(len(body)),
                },
            )
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 303)
            connection.close()

            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/api/status", headers={"Authorization": f"Basic {auth}"})
            response = connection.getresponse()
            status = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(status["service"]["status"], "running")
            self.assertEqual(status["database"]["status"], "healthy")
            self.assertEqual(status["scan"]["status"], "partial")
            self.assertEqual(status["counts"]["pending"], 0)
            self.assertEqual(status["worker"]["settings"]["file_interval_seconds"], 60)
            self.assertNotIn(self.config.web_password, json.dumps(status))
            connection.close()

            server.scan_lock.acquire()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
                connection.request(
                    "POST",
                    "/api/rescan",
                    body=body,
                    headers={
                        "Authorization": f"Basic {auth}",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Content-Length": str(len(body)),
                    },
                )
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 409)
                connection.close()
            finally:
                server.scan_lock.release()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        after = {name: tree_fingerprint(path) for name, path in self.mounts.items() if name != "state"}
        self.assertEqual(before, after)
        self.assertIsNotNone(load_latest_inventory(self.config))

    def test_web_page_allows_anonymous_access_without_configured_password(self):
        config = dataclasses.replace(
            self.config,
            web_password=None,
            web_password_reference="missing",
        )
        server = InventoryServer(("127.0.0.1", 0), config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/")
            response = connection.getresponse()
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn("SJ SwitchSave", page)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_web_page_always_refreshes_to_show_current_status(self):
        monitor = {
            "service": {"status": "running", "version": "0.1.01", "started_at": None, "uptime_seconds": 1},
            "database": {"status": "not_created", "logical_path": {"mount_id": "state", "relative_path": "sj-switchsave.sqlite3"}, "size_bytes": None},
            "scan": {"status": "idle", "started_at": None, "completed_at": None, "result": "never_run"},
            "worker": {"status": "running", "description": "Synchronization in progress", "settings": {"sync_enabled": True, "file_interval_seconds": 60}, "last_run": None},
            "romm_buffer": {"status": "available", "items": []},
            "counts": {"games": 0, "revisions": 0, "pending": 0, "failed": 0, "conflicts": 0, "quarantine": 0, "paused": 0},
        }
        running_page = render_page(None, "csrf", monitor=monitor).decode()
        self.assertIn('<meta http-equiv="refresh" content="5">', running_page)
        self.assertIn("This page refreshes every 5 seconds", running_page)

        monitor["worker"]["status"] = "enabled"
        idle_page = render_page(None, "csrf", monitor=monitor).decode()
        self.assertIn('<meta http-equiv="refresh" content="5">', idle_page)

    def test_web_page_renders_games_as_a_compact_list(self):
        game = {
            "title_id": "0100123412341234",
            "profile_id": "switch-default",
            "head_revision_id": "revision-1",
            "content_hash": "a" * 64,
            "source_time": "2026-08-09T10:00:00+00:00",
            "source_time_kind": "jksv_save_timestamp",
            "common": {"relative_path": "0100123412341234/switch-default/revision-1"},
            "jksv": {"relative_path": "0100123412341234/backup.zip"},
        }
        monitor = {
            "service": {"status": "running", "version": "0.1.01", "started_at": None, "uptime_seconds": 1},
            "database": {"status": "not_created", "logical_path": {"mount_id": "state", "relative_path": "sj-switchsave.sqlite3"}, "size_bytes": None},
            "scan": {"status": "idle", "started_at": None, "completed_at": None, "result": "never_run"},
            "worker": {"status": "enabled", "description": "Synchronization enabled", "settings": {"sync_enabled": True, "file_interval_seconds": 60}, "last_run": None},
            "romm_buffer": {"status": "available", "items": []},
            "romm_titles": {"0100123412341234": "中文游戏名"},
            "counts": {"games": 1, "revisions": 1, "pending": 0, "failed": 0, "conflicts": 0, "quarantine": 0, "paused": 0},
        }
        page = render_page(None, "csrf", games=[game], monitor=monitor).decode()
        self.assertIn("<table>", page)
        self.assertIn("Game / profile", page)
        self.assertIn("0100123412341234", page)
        self.assertIn("Title 0100123412341234", page)
        self.assertNotIn("中文游戏名", page)
        zelda = {**game, "title_id": "01007EF00011E000"}
        monitor["romm_titles"][zelda["title_id"]] = "塞尔达传说"
        page = render_page(None, "csrf", games=[zelda], monitor=monitor).decode()
        self.assertIn("Breath of the Wild", page)
        self.assertNotIn("塞尔达传说", page)
        aliases = self.mounts["state"] / "names.json"
        aliases.write_text(json.dumps({game["title_id"]: "English Regional Release"}))
        with patch.dict("os.environ", {"SJ_SWITCHSAVE_ENGLISH_TITLES_FILE": str(aliases)}):
            page = render_page(None, "csrf", games=[game], monitor=monitor).decode()
        self.assertIn("English Regional Release", page)
        self.assertNotIn('<section class="grid endpoints"><article class="card"><h3>0100123412341234', page)


if __name__ == "__main__":
    unittest.main()
