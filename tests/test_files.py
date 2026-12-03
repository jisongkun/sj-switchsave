import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from sj_switchsave import files


TITLE = "0100123412341234"
PROFILE = "test-profile"
REVISION = "20261203T020304123456Z-1234567890"


class FileAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.common = self.root / "common"
        self.state = self.root / "state"
        self.state.mkdir()
        self.relative = f"{TITLE}/{PROFILE}/revisions/{REVISION}"
        self.revision = self.common / self.relative
        (self.revision / "data").mkdir(parents=True)
        (self.revision / "data" / "save.bin").write_bytes(b"save contents")
        (self.revision / "format").mkdir()
        (self.revision / "format" / ".nx_save_meta.bin").write_bytes(b"original metadata")
        (self.revision / "manifest.json").write_text(json.dumps({"revision_id": REVISION}))
        refs = self.common / TITLE / PROFILE / "refs"
        refs.mkdir()
        (refs / "head.json").write_text(json.dumps({"revision_id": REVISION}))
        with sqlite3.connect(self.state / "sj-switchsave.sqlite3") as db:
            db.execute(
                "CREATE TABLE revisions(platform,title_id,profile_id,revision_id,common_relative_path,"
                "source_kind,source_time,ingested_at,content_hash)"
            )
            db.execute(
                "INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                ("switch", TITLE, PROFILE, REVISION, self.relative, "jksv", None, "2026-12-03", "sha256:test"),
            )

    def test_history_and_download_use_selected_immutable_revision(self):
        history = files.revision_history(self.state, self.common, TITLE, PROFILE)
        self.assertEqual(history["head_revision_id"], REVISION)
        self.assertEqual(history["revisions"][0]["revision_id"], REVISION)
        output = io.BytesIO()
        files.write_revision_zip(self.state, self.common, TITLE, PROFILE, "head", output)
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(archive.read("save.bin"), b"save contents")
            self.assertEqual(archive.read(".nx_save_meta.bin"), b"original metadata")

    def test_download_rejects_db_paths_and_symlinks_outside_revision(self):
        (self.revision / "data" / "outside").symlink_to(self.state / "sj-switchsave.sqlite3")
        with self.assertRaises(ValueError):
            files.write_revision_zip(self.state, self.common, TITLE, PROFILE, REVISION, io.BytesIO())
        with sqlite3.connect(self.state / "sj-switchsave.sqlite3") as db:
            db.execute("UPDATE revisions SET common_relative_path='/tmp'")
        with self.assertRaises(ValueError):
            files.write_revision_zip(self.state, self.common, TITLE, PROFILE, REVISION, io.BytesIO())

    def test_public_endpoints_omit_disabled_listeners_and_unsafe_urls(self):
        with patch.dict("os.environ", {
            "SJ_SWITCHSAVE_JKSV_DAV_PORT": "8080",
            "SJ_SWITCHSAVE_JKSV_DAV_PUBLIC_URL": "https://dav.example.test/jksv",
            "SJ_SWITCHSAVE_NXSYNC_DAV_PUBLIC_URL": "https://user:secret@other.example.test/dav",
        }, clear=True):
            rendered = files.render_endpoints(files.connection_endpoints())
        self.assertIn("https://dav.example.test/jksv", rendered)
        self.assertNotIn("secret", rendered)
        self.assertNotIn("other.example.test", rendered)
