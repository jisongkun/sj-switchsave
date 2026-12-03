import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from sj_switchsave.migrate import migrate


class OfflineMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'source-state'
        self.common = self.root / 'source-common'
        self.state.mkdir()
        revision = self.common / '0100123412341234/main/revisions/rev1'
        (revision / 'data').mkdir(parents=True)
        (revision / 'data/save').write_bytes(b'progress')
        digest = hashlib.sha256(b'gamevaultops-tree-v1\0')
        digest.update(struct.pack('<I', 4) + b'save' + b'F' + struct.pack('<Q', 8) + b'progress')
        self.hash = 'sha256:' + digest.hexdigest()
        manifest = {'schema_version': 1, 'platform': 'switch', 'title_id': '0100123412341234',
                    'profile_id': 'main', 'revision_id': 'rev1', 'content_hash': self.hash,
                    'payload': {'root': 'data', 'file_count': 1, 'size_bytes': 8}}
        (revision / 'manifest.json').write_text(json.dumps(manifest))
        metadata = struct.pack('<IBQ16sQBBHQQIqqQB', 0x56534B4A, 1, int('0100123412341234', 16), bytes.fromhex('00112233445566778899aabbccddeeff'), 0, 1, 0, 0, 123, 1700000000, 0, 33554432, 16777216, 42, 1)
        (revision / 'format').mkdir()
        (revision / 'format/.nx_save_meta.bin').write_bytes(metadata)
        refs = revision.parent.parent / 'refs'
        refs.mkdir()
        (refs / 'head.json').write_text(json.dumps({'revision_id': 'rev1'}))
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.executescript('''
              CREATE TABLE revisions(revision_id TEXT PRIMARY KEY, platform TEXT NOT NULL, title_id TEXT NOT NULL,
                profile_id TEXT NOT NULL, content_hash TEXT NOT NULL, source_time TEXT, source_time_kind TEXT NOT NULL,
                ingested_at TEXT NOT NULL, source_kind TEXT NOT NULL, source_mount_id TEXT NOT NULL,
                source_relative_path TEXT NOT NULL, common_relative_path TEXT NOT NULL, file_count INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL, UNIQUE(platform,title_id,profile_id,content_hash));
              CREATE TABLE service_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL);
              CREATE TABLE profile_bindings(platform TEXT NOT NULL, profile_id TEXT NOT NULL, endpoint TEXT NOT NULL, endpoint_user_id TEXT NOT NULL, PRIMARY KEY(platform, profile_id, endpoint), UNIQUE(platform, endpoint, endpoint_user_id));
              CREATE TABLE metadata_templates(platform TEXT NOT NULL,title_id TEXT NOT NULL,profile_id TEXT NOT NULL,account_uid TEXT NOT NULL,common_relative_path TEXT NOT NULL,updated_at TEXT NOT NULL, PRIMARY KEY(platform,title_id,profile_id));
              CREATE TABLE replicas(platform TEXT NOT NULL,title_id TEXT NOT NULL,profile_id TEXT NOT NULL,endpoint TEXT NOT NULL,revision_id TEXT NOT NULL,mount_id TEXT,relative_path TEXT,state TEXT NOT NULL,observed_at TEXT NOT NULL,PRIMARY KEY(platform,title_id,profile_id,endpoint));
              CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);
              CREATE TABLE conflicts(id INTEGER PRIMARY KEY,platform TEXT,title_id TEXT,profile_id TEXT,left_revision_id TEXT,right_revision_id TEXT,reason TEXT,status TEXT,observed_at TEXT);
              CREATE TABLE romm_links(platform TEXT,title_id TEXT,profile_id TEXT,rom_id INTEGER,slot TEXT,save_id INTEGER,revision_id TEXT,server_content_hash TEXT,server_updated_at TEXT,observed_at TEXT);
              CREATE TABLE file_observations(mount_id TEXT,relative_path TEXT,size_bytes INTEGER,mtime_ns INTEGER,stable_count INTEGER,observed_at TEXT);
              CREATE TABLE sync_runs(id INTEGER PRIMARY KEY,trigger_kind TEXT,started_at TEXT,completed_at TEXT,status TEXT,files_seen INTEGER,revisions_ingested INTEGER,downloads INTEGER,uploads INTEGER,no_ops INTEGER,conflicts INTEGER,failures INTEGER,error TEXT);
              CREATE TABLE inventory_snapshots(id INTEGER PRIMARY KEY,observed_at TEXT,payload_json TEXT);
            ''')
            db.execute('INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', ('rev1','switch','0100123412341234','main',self.hash,None,'payload_mtime','time','jksv_file','jksv','test.zip','0100123412341234/main/revisions/rev1',1,8))
            db.execute("INSERT INTO settings VALUES('sync_enabled','1','time')")
            db.execute("INSERT INTO profile_bindings VALUES('switch','main','jksv','00112233445566778899aabbccddeeff')")
            db.execute("INSERT INTO metadata_templates VALUES('switch','0100123412341234','main','00112233445566778899aabbccddeeff','0100123412341234/main/revisions/rev1/format/.nx_save_meta.bin','time')")
            db.execute("INSERT INTO replicas VALUES('switch','0100123412341234','main','jksv','rev1','jksv','test.zip','observed','time')")
            db.execute("INSERT INTO service_state VALUES('romm_device_id','device-1','time')")
            db.execute("INSERT INTO conflicts VALUES(1,'switch','0100123412341234','main','rev1',NULL,'manual','open','time')")
        self.dest = self.root / 'result'

    def run_cli(self, *extra):
        return subprocess.run([sys.executable, '-m', 'sj_switchsave.migrate', '--source-state', str(self.state), '--source-common', str(self.common), '--destination', str(self.dest), '--source-is-offline-snapshot', *extra], capture_output=True, text=True)

    def test_preview_apply_repeat_and_tamper(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.dest.exists())
        workspace = self.root / 'workspace'
        workspace.mkdir()
        (workspace / 'save').write_bytes(b'workspace')
        result = self.run_cli('--workspace', 'jksv=' + str(workspace), '--apply')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dest / 'workspaces/jksv/save').read_bytes(), b'workspace')
        with sqlite3.connect(self.dest / 'state/sj-switchsave.sqlite3') as db:
            self.assertEqual(db.execute('SELECT content_hash FROM revisions').fetchone()[0], self.hash)
            self.assertEqual(db.execute("SELECT value FROM service_state WHERE key='content_tree_hash_domain'").fetchone()[0], 'gamevaultops-tree-v1')
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='sync_enabled'").fetchone()[0], '1')
            self.assertEqual(db.execute("SELECT value FROM service_state WHERE key='romm_device_id'").fetchone()[0], 'device-1')
            self.assertEqual(db.execute('SELECT endpoint_user_id FROM profile_bindings').fetchone()[0], '00112233445566778899aabbccddeeff')
            self.assertEqual(db.execute('SELECT reason FROM conflicts').fetchone()[0], 'manual')
        self.assertEqual(self.run_cli('--workspace', 'jksv=' + str(workspace), '--apply').returncode, 0)
        (self.dest / 'common/0100123412341234/main/revisions/rev1/data/save').write_bytes(b'bad')
        self.assertNotEqual(self.run_cli('--workspace', 'jksv=' + str(workspace), '--apply').returncode, 0)

    def test_invalid_head_or_hash_never_installs(self):
        (self.common / '0100123412341234/main/refs/head.json').write_text('{"revision_id":"missing"}')
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertFalse(self.dest.exists())

    def test_interrupted_publish_can_retry_and_source_is_still_usable_for_rollback(self):
        source = self.common / '0100123412341234/main/revisions/rev1/data/save'
        before = source.read_bytes()
        with patch('sj_switchsave.migrate._rename_no_replace', side_effect=InterruptedError('stop')):
            with self.assertRaises(InterruptedError):
                migrate(self.state, self.common, self.dest, {}, apply=True)
        self.assertFalse(self.dest.exists())
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(migrate(self.state, self.common, self.dest, {}, apply=True), 'installed snapshot')
        target = self.dest / 'common' / source.relative_to(self.common)
        target.write_bytes(b'hypothetical new instance progress')
        self.assertEqual(source.read_bytes(), before)
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as connection:
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_recover_missing_templates_from_matching_registered_backup(self):
        metadata_file = self.common / '0100123412341234/main/revisions/rev1/format/.nx_save_meta.bin'
        metadata = metadata_file.read_bytes()
        metadata_file.unlink()
        jksv = self.root / 'jksv'
        jksv.mkdir()
        original = jksv / 'test.zip'
        with zipfile.ZipFile(original, 'w') as archive:
            archive.writestr('.nx_save_meta.bin', metadata)
            archive.writestr('save', b'progress')
        args = ('--workspace', 'jksv=' + str(jksv), '--recover-jksv-templates', '--apply')
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(metadata_file.exists())
        self.assertEqual(
            (self.dest / 'common/.formats/jksv/0100123412341234/main/rev1/.nx_save_meta.bin').read_bytes(), metadata,
        )
        self.assertEqual(self.run_cli(*args).returncode, 0)

    def test_rejects_unindexed_revision_and_broken_metadata_template(self):
        orphan = self.common / '0100123412341234/main/revisions/orphan/data'
        orphan.mkdir(parents=True)
        (orphan / 'save').write_text('orphan')
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertFalse(self.dest.exists())
        import shutil
        shutil.rmtree(orphan.parent)
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.execute("UPDATE metadata_templates SET common_relative_path='missing'")
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertFalse(self.dest.exists())

    def test_rejects_headless_revision_without_selecting_a_head(self):
        (self.common / '0100123412341234/main/refs/head.json').unlink()
        result = self.run_cli('--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('missing head', result.stderr)
        self.assertFalse(self.dest.exists())

    def test_rejects_invalid_metadata_identity_and_missing_binding(self):
        template = self.common / '0100123412341234/main/revisions/rev1/format/.nx_save_meta.bin'
        original = template.read_bytes()
        for bad in (b'invalid', original[:5] + bytes([original[5] ^ 1]) + original[6:]):
            with self.subTest(bad=bad):
                template.write_bytes(bad)
                self.assertNotEqual(self.run_cli('--apply').returncode, 0)
                self.assertFalse(self.dest.exists())
        template.write_bytes(original)
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.execute("UPDATE metadata_templates SET account_uid='different'")
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.execute("UPDATE metadata_templates SET account_uid='00112233445566778899aabbccddeeff'")
            db.execute('DELETE FROM profile_bindings')
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertFalse(self.dest.exists())

    def test_rejects_dangling_replica_and_romm_revision(self):
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.execute("UPDATE replicas SET revision_id='missing'")
        result = self.run_cli('--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('replica', result.stderr)
        with sqlite3.connect(self.state / 'gamevaultops.sqlite3') as db:
            db.execute("UPDATE replicas SET revision_id='rev1'")
            db.execute("INSERT INTO romm_links VALUES('switch','0100123412341234','main',1,'autosave',42,'missing',NULL,NULL,'time')")
        result = self.run_cli('--apply')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('RomM', result.stderr)
        self.assertFalse(self.dest.exists())

    def test_rejects_unexpected_workspace_on_repeat(self):
        workspace = self.root / 'workspace'
        workspace.mkdir()
        args = ('--workspace', 'jksv=' + str(workspace), '--apply')
        self.assertEqual(self.run_cli(*args).returncode, 0)
        (self.dest / 'workspaces/unexpected').mkdir()
        self.assertNotEqual(self.run_cli(*args).returncode, 0)

    def test_rejects_existing_unrelated_destination_and_symlink(self):
        self.dest.mkdir()
        (self.dest / 'keep').write_text('safe')
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertEqual((self.dest / 'keep').read_text(), 'safe')
        self.dest.rename(self.root / 'existing')
        os.symlink('/tmp', self.common / 'link')
        self.assertNotEqual(self.run_cli('--apply').returncode, 0)
        self.assertFalse(self.dest.exists())


if __name__ == '__main__':
    unittest.main()
