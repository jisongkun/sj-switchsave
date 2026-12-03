import base64
import http.client
import io
import json
import re
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

from sj_switchsave.app import Config, InventoryServer
from sj_switchsave.files import SAVE_ZIP_IDENTITY
from test_store import ACCOUNT_UID, TITLE_ID, metadata_bytes


class UploadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        mounts = {name: Path(directory.name) / name for name in ("common_switch", "state", "jksv")}
        for path in mounts.values():
            path.mkdir()
        self.state = mounts["state"]
        config = Config(
            mounts, None, None, "missing", "admin", "testing", "inline",
            min_free_bytes=0, web_upload_max_bytes=4096,
        )
        self.server = InventoryServer(("127.0.0.1", 0), config)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.server.shutdown)
        self.authorization = "Basic " + base64.b64encode(b"admin:testing").decode()

    def request(self, method, path, body=None, headers=None, *, auth=True):
        headers = dict(headers or {})
        if auth:
            headers["Authorization"] = self.authorization
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(method, path, body, headers)
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    def upload(self, data, *, filename="save.zip", token=None, auth=True, content_type="application/zip"):
        token = self.server.csrf_token if token is None else token
        status, body = self.request(
            "POST", "/api/save-upload", data,
            {"X-CSRF-Token": token, "Content-Type": content_type, "X-Save-Filename": quote(filename)}, auth=auth,
        )
        return status, json.loads(body) if auth else body

    @staticmethod
    def make_zip(entries, comment=b""):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.comment = comment
            for path, contents in entries.items():
                archive.writestr(path, contents)
        return output.getvalue()

    @staticmethod
    def make_folder(entries):
        index = json.dumps([[name, len(payload)] for name, payload in entries.items()]).encode()
        return len(index).to_bytes(4, "big") + index + b"".join(entries.values())

    def test_upload_form_round_trip_without_game_or_profile_selection(self):
        self.assertEqual(self.request("GET", "/saves/upload", auth=False)[0], 401)
        status, page = self.request("GET", "/saves/upload")
        self.assertEqual(status, 200)
        self.assertEqual(re.search(rb'name="csrf_token" value="([^"]+)"', page)[1].decode(), self.server.csrf_token)
        self.assertNotIn(b'name="title_id"', page)
        self.assertNotIn(b'name="profile_id"', page)
        one = self.make_zip({TITLE_ID + "/slot/save.dat": b"first save"})
        two = self.make_zip({"slot/save.dat": b"second save"})
        status, response = self.upload(one)
        self.assertEqual(status, 201)
        first, = response["items"]
        self.assertTrue(first["current"])
        status, response = self.upload(two, filename=f"{TITLE_ID}.zip")
        self.assertEqual(status, 201)
        next_version, = response["items"]
        self.assertFalse(next_version["current"])
        status, downloaded = self.request("GET", f'{next_version["history_url"]}/head.zip')
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(downloaded)) as archive:
            self.assertEqual(archive.read("slot/save.dat"), b"first save")
        status, repeated = self.upload(downloaded, filename="renamed.zip")
        self.assertEqual(status, 200)
        self.assertEqual(repeated["items"][0]["revision_id"], first["revision_id"])
        self.assertTrue(repeated["items"][0]["deduplicated"])
        with sqlite3.connect(self.state / "sj-switchsave.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replicas").fetchone()[0], 0)

    def test_jksv_import_uses_real_title_and_account_without_tracking_a_jksv_replica(self):
        data = self.make_zip({"JKSV/Game/Backup/.nx_save_meta.bin": metadata_bytes(),
                              "JKSV/Game/Backup/save.dat": b"valid"})
        status, response = self.upload(data)
        self.assertEqual(status, 201)
        imported, = response["items"]
        self.assertEqual(imported["title_id"], TITLE_ID)
        self.assertEqual(imported["profile_id"], "switch-default")
        other = self.make_zip({".nx_save_meta.bin": metadata_bytes(bytes.fromhex("ab" * 16)), "save.dat": b"another"})
        status, response = self.upload(other)
        self.assertEqual(status, 201)
        self.assertNotEqual(response["items"][0]["profile_id"], "switch-default")
        with sqlite3.connect(self.state / "sj-switchsave.sqlite3") as db:
            bound = db.execute("SELECT endpoint_user_id FROM profile_bindings").fetchall()
            self.assertEqual(set(bound), {(ACCOUNT_UID.hex(),), ("ab" * 16,)})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replicas").fetchone()[0], 0)

    def test_uploaded_sd_folder_discovers_multiple_games_and_strips_emulator_layout(self):
        other_title = "0100999988887777"
        entries = {
            f"sdcard/user/save/account/real-account/{TITLE_ID}/0/slot/save.dat": b"first",
            f"sdcard/user/save/account/real-account/{TITLE_ID}/0/.DS_Store": b"Finder metadata",
            f"sdcard/user/save/account/other-account/{other_title}/0/save.dat": b"second",
        }
        status, response = self.upload(self.make_folder(entries), content_type="application/vnd.sj-switchsave.folder")
        self.assertEqual(status, 201)
        saves = {item["title_id"]: item for item in response["items"]}
        self.assertEqual(set(saves), {TITLE_ID, other_title})
        self.assertNotEqual(saves[TITLE_ID]["profile_id"], saves[other_title]["profile_id"])
        status, data = self.request("GET", saves[TITLE_ID]["history_url"] + "/head.zip")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), ["slot/save.dat"])
            self.assertEqual(archive.read("slot/save.dat"), b"first")
        self.assertEqual(self.upload(self.make_zip(entries))[0], 200)

    def test_dashboard_jksv_zip_reestablishes_its_profile_and_recognizes_a_portable_title_folder(self):
        identity = SAVE_ZIP_IDENTITY + json.dumps({"title_id": TITLE_ID, "profile_id": "player-two"}).encode()
        downloaded = self.make_zip({".nx_save_meta.bin": metadata_bytes(), "save.dat": b"valid"}, identity)
        status, response = self.upload(downloaded, filename="renamed.zip")
        self.assertEqual(status, 201)
        self.assertEqual(response["items"][0]["profile_id"], "player-two")
        folder = self.make_folder({f"{TITLE_ID}/player-two/save.dat": b"another snapshot"})
        status, response = self.upload(folder, content_type="application/vnd.sj-switchsave.folder")
        self.assertEqual(status, 201)
        imported, = response["items"]
        self.assertEqual(imported["profile_id"], "player-two")
        self.assertFalse(imported["current"])
        status, data = self.request("GET", f'{imported["history_url"]}/{imported["revision_id"]}.zip')
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), ["save.dat"])

    def test_rejects_invalid_or_oversized_archives_and_paused_writes(self):
        data = self.make_zip({"save.dat": b"valid"})
        self.assertEqual(self.upload(data, auth=False)[0], 401)
        self.assertEqual(self.upload(data, token="wrong")[0], 403)
        self.assertEqual(self.upload(data, content_type="text/plain")[0], 415)
        status, response = self.upload(data)
        self.assertEqual(status, 400)
        self.assertIn("identify", response["error"])
        self.assertEqual(self.upload(self.make_zip({"recognized/.nx_save_meta.bin": b"invalid", "recognized/test": b"data"}))[0], 400)
        self.assertEqual(self.upload(b"not a zip")[0], 400)
        self.assertEqual(self.upload(self.make_zip({"../save.dat": b"bad"}))[0], 400)
        self.assertEqual(self.upload(b"x" * 4097)[0], 413)
        self.assertEqual(self.upload(self.make_zip({"save.dat": b"x" * 4097}))[0], 413)
        with self.server.sync_lock:
            self.assertEqual(self.upload(data, filename=f"{TITLE_ID}.zip")[0], 409)
        self.server.config = replace(self.server.config, sync_paused=True)
        self.assertEqual(self.upload(data)[0], 409)
        self.assertEqual(list(self.state.glob(".sj-switchsave-upload-*")), [])
