from __future__ import annotations

import dataclasses
import os
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

from sj_switchsave.app import Config
from sj_switchsave.store import SAVE_META, SAVE_META_MAGIC, SAVE_META_REVISION, list_games, select_head
from sj_switchsave.sync import (
    _discover_jksv,
    _extract_romm_zip,
    _head_revision,
    _promote_if_newer,
    _romm_slot,
    _write_switch_export,
    get_settings,
    promote_jksv_golden,
    resolve_jksv_profile,
    run_sync,
    sync_status,
    update_settings,
)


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

    def _romm_zip(self, name: str, payload: bytes, title_id="0100123412341234") -> Path:
        target = self.mounts["state"] / name
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr(f"{title_id}/save.dat", payload)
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

    def _switch_export(self, title_id="0100123412341234"):
        root = Path(self.temp.name) / "switch_exports"
        self.mounts["switch_exports"] = root
        save = root / title_id / "switch-default"
        save.mkdir(parents=True)
        return save

    def test_switch_export_imports_stable_payload_without_syncthing_metadata(self):
        save = self._switch_export()
        (save / "system").write_bytes(b"local save")
        (save / "metadata").mkdir()
        (save / "metadata" / "slot.dat").write_bytes(b"generic export")
        (save / ".stfolder").mkdir()
        (save / ".stversions").mkdir()
        (save / ".stversions" / "system").write_bytes(b"an older save")
        (save / ".stignore").write_text("", encoding="utf-8")
        (save / ".mhgu-in-use").touch()
        os.utime(save / ".mhgu-in-use", (1, 1))

        self.assertEqual(run_sync(self.config)["revisions_ingested"], 0)
        self.assertEqual(run_sync(self.config)["revisions_ingested"], 1)
        head = next((self.mounts["common_switch"] / save.parent.name / save.name / "revisions").glob("*/data"))
        self.assertEqual((head / "system").read_bytes(), b"local save")
        self.assertEqual((head / "metadata" / "slot.dat").read_bytes(), b"generic export")
        self.assertEqual({path.name for path in head.iterdir()}, {"system", "metadata"})
        self.assertEqual(run_sync(self.config)["revisions_ingested"], 0)

    def test_switch_export_publication_waits_for_game_exit_and_preserves_control_files(self):
        save = self._switch_export()
        (save / "save.dat").write_bytes(b"local save")
        (save / ".stfolder").mkdir()
        (save / ".stversions").mkdir()
        (save / ".stversions" / "save.dat").write_bytes(b"older save")
        run_sync(self.config)
        run_sync(self.config)
        newer = _extract_romm_zip(
            self.config, self._romm_zip("download.zip", b"cloud save"),
            save.parent.name, save.name, "2030-01-01T00:00:00+00:00"
        )
        _promote_if_newer(self.config, newer)
        lease = save / ".mhgu-in-use"
        lease.touch()
        run_sync(self.config)
        self.assertEqual((save / "save.dat").read_bytes(), b"local save")
        lease.unlink()
        replica = save / "save.sync-conflict-20261128.dat"
        replica.write_bytes(b"conflict copy")
        self.assertGreater(run_sync(self.config)["conflicts"], 0)
        self.assertEqual((save / "save.dat").read_bytes(), b"local save")
        self.assertEqual(replica.read_bytes(), b"conflict copy")
        replica.unlink()
        run_sync(self.config)
        self.assertEqual((save / "save.dat").read_bytes(), b"cloud save")
        self.assertTrue((save / ".stfolder").is_dir())
        self.assertEqual((save / ".stversions" / "save.dat").read_bytes(), b"older save")

    def test_stable_switch_export_can_receive_new_head_without_false_conflict(self):
        save = self._switch_export()
        (save / "save.dat").write_bytes(b"observed baseline")
        run_sync(self.config)
        run_sync(self.config)
        content = self._romm_zip("replacement.zip", b"new confirmed head")
        # The operator selected this head. The unchanged replica was observed moments earlier.
        from sj_switchsave.app import utc_now
        revision = _extract_romm_zip(self.config, content, save.parent.name, save.name, utc_now())
        select_head(self.config, save.parent.name, save.name, revision["revision_id"])
        run_sync(self.config)
        self.assertEqual((save / "save.dat").read_bytes(), b"new confirmed head")

    def test_switch_export_uses_the_existing_romm_switch_slot(self):
        save = self._switch_export()
        (save / "system").write_bytes(b"raw switch payload")
        (save / ".stfolder").mkdir()
        config = dataclasses.replace(self.config, romm_url="http://romm.invalid", romm_token="test")
        run_sync(config)

        def api(_config, method, path, *, payload=None):
            if path.startswith("/api/roms?"):
                return {"items": [{"id": 2, "title_id": save.parent.name, "fs_name": "MHGU.xci"}]}
            if path == "/api/devices":
                return {"device_id": "device"}
            if path == "/api/sync/negotiate":
                self.assertEqual(payload["saves"][0]["slot"], "autosave")
                return {"session_id": 3, "operations": [{"rom_id": 2, "action": "upload", "slot": "autosave"}]}
            self.assertEqual(path, "/api/sync/sessions/3/complete")
            self.assertEqual(payload["operations_completed"], 1)
            return {}

        def upload(_config, path, file_path, _file_name):
            self.assertIn("rom_id=2", path)
            self.assertIn("overwrite=false", path)
            self.assertIn("autocleanup=false", path)
            self.assertIn("content_hash=", path)
            with zipfile.ZipFile(file_path) as archive:
                self.assertEqual(archive.namelist(), [f"{save.parent.name}/system"])
                self.assertEqual(archive.read(archive.namelist()[0]), b"raw switch payload")
            return {"id": 56}

        with patch("sj_switchsave.sync._api", side_effect=api), patch(
            "sj_switchsave.sync._multipart_upload", side_effect=upload
        ):
            result = run_sync(config)
        self.assertEqual(result["uploads"], 1)
        self.assertEqual(result["failures"], 0)

    def test_switch_export_restores_original_when_publish_is_interrupted(self):
        from sj_switchsave.store import content_tree_hash

        save = self._switch_export()
        (save / "system").write_bytes(b"local")
        (save / "system_backup").write_bytes(b"local backup")
        incoming = self.mounts["state"] / "cloud"
        incoming.mkdir()
        (incoming / "system").write_bytes(b"cloud")
        (incoming / "system_backup").write_bytes(b"cloud backup")
        original = content_tree_hash(save)[0]
        replacement = content_tree_hash(incoming)[0]
        link = os.link

        def fail_on_backup(source, target):
            if source.parent.name == "incoming" and source.name == "system_backup":
                raise OSError("simulated disk error")
            return link(source, target)

        with patch("sj_switchsave.sync.os.link", side_effect=fail_on_backup):
            with self.assertRaisesRegex(OSError, "simulated disk error"):
                _write_switch_export(save, incoming, original, replacement)
        self.assertEqual(content_tree_hash(save)[0], original)
        self.assertEqual(list(save.parent.iterdir()), [save])

    def test_switch_export_preserves_a_concurrent_publish_collision(self):
        from sj_switchsave.store import content_tree_hash

        save = self._switch_export()
        data = save / "system"
        data.write_bytes(b"baseline")
        incoming = self.mounts["state"] / "cloud"
        incoming.mkdir()
        (incoming / data.name).write_bytes(b"cloud")
        old_hash, new_hash = content_tree_hash(save)[0], content_tree_hash(incoming)[0]
        link = os.link

        def collide(source, destination):
            destination.write_bytes(b"concurrent progress")
            return link(source, destination)

        with patch("sj_switchsave.sync.os.link", side_effect=collide):
            with self.assertRaises(OSError):
                _write_switch_export(save, incoming, old_hash, new_hash)
        self.assertEqual(data.read_bytes(), b"concurrent progress")
        stage = save.parent / f".gamevaultops-publish-{save.name}"
        self.assertEqual((stage / "previous" / data.name).read_bytes(), b"baseline")
        self.assertEqual((stage / "incoming" / data.name).read_bytes(), b"cloud")

    def _peanuts_native(self):
        mount = Path(self.temp.name) / "peanuts"
        save = mount / "0100300012F2A000"
        save.mkdir(parents=True)
        env = {
            **{f"SJ_SWITCHSAVE_{key.upper()}_ROOT": str(path) for key, path in self.mounts.items()},
            "SJ_SWITCHSAVE_PEANUTS_NATIVE_ROOT": str(mount),
            "SJ_SWITCHSAVE_PEANUTS_NATIVE_BINDINGS": f"{save.name}:switch-default",
            "SJ_SWITCHSAVE_MIN_FREE_BYTES": "0",
        }
        with patch.dict(os.environ, env, clear=True):
            return Config.from_env(), save

    def test_peanuts_native_reads_verified_title_and_publishes_from_its_baseline(self):
        config, save = self._peanuts_native()
        data = save / "SaveData"
        data.mkdir()
        (data / "gameState").write_bytes(b"local")
        unbound = save.parent / "0100133412341234"
        unbound.mkdir()
        (unbound / "gameState").write_bytes(b"unbound")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual(run_sync(config)["revisions_ingested"], 1)
        baseline = _head_revision(config, save.name, "switch-default")
        self.assertEqual(baseline["source_mount_id"], "peanuts_native")
        self.assertEqual(baseline["source_relative_path"], save.name)
        self.assertEqual(len(list(self.mounts["common_switch"].iterdir())), 1)
        incoming = self._romm_zip("newer.zip", b"common", save.name)
        newer = _extract_romm_zip(config, incoming, save.name, "switch-default", "2000-01-01T00:00:00Z")
        select_head(config, save.name, "switch-default", newer["revision_id"])
        self.assertEqual(run_sync(config)["failures"], 0)
        self.assertEqual((save / "save.dat").read_bytes(), b"common")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual(_head_revision(config, save.name, "switch-default")["revision_id"], newer["revision_id"])

    def test_peanuts_native_preserves_both_sides_of_a_divergence(self):
        config, save = self._peanuts_native()
        data = save / "save.dat"
        data.write_bytes(b"baseline")
        run_sync(config)
        run_sync(config)
        newer = _extract_romm_zip(
            config, self._romm_zip("newer.zip", b"common", save.name), save.name, "switch-default", "2000-01-01T00:00:00Z"
        )
        select_head(config, save.name, "switch-default", newer["revision_id"])
        data.write_bytes(b"native")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        report = run_sync(config)
        self.assertEqual(report["revisions_ingested"], 1)
        self.assertEqual(report["conflicts"], 1)
        self.assertEqual(data.read_bytes(), b"native")
        self.assertEqual(_head_revision(config, save.name, "switch-default")["revision_id"], newer["revision_id"])

    def test_peanuts_native_waits_for_transactions_and_rejects_conflicted_slots(self):
        config, save = self._peanuts_native()
        data = save / "save.dat"
        data.write_bytes(b"baseline")
        sidecar = save.with_suffix(".work")
        sidecar.mkdir()
        (sidecar / "pending.dat").write_bytes(b"pending")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual((sidecar / "pending.dat").read_bytes(), b"pending")
        sidecar.rename(save.parent / "unrelated-transaction")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        stage = save.parent / f".gamevaultops-publish-{save.name}.work"
        stage.mkdir()
        self.assertEqual(run_sync(config)["conflicts"], 1)
        self.assertTrue(stage.is_dir())
        stage.rmdir()
        alias = save / "alias"
        alias.symlink_to("save.dat")
        self.assertEqual(run_sync(config)["conflicts"], 1)
        self.assertTrue(alias.is_symlink())
        alias.unlink()
        conflict = save.with_suffix(".sync-conflict-20261203")
        conflict.mkdir()
        self.assertEqual(run_sync(config)["conflicts"], 1)
        conflict.rmdir()
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual(run_sync(config)["revisions_ingested"], 1)
        self.assertEqual(data.read_bytes(), b"baseline")

    def test_peanuts_native_preserves_a_concurrent_writeback_collision(self):
        config, save = self._peanuts_native()
        data = save / "save.dat"
        data.write_bytes(b"baseline")
        run_sync(config)
        run_sync(config)
        newer = _extract_romm_zip(
            config, self._romm_zip("newer.zip", b"common", save.name),
            save.name, "switch-default", "2000-01-01T00:00:00Z",
        )
        select_head(config, save.name, "switch-default", newer["revision_id"])
        link = os.link

        def create_collision(source, target):
            if target.name == data.name:
                target.write_bytes(b"concurrent Syncthing commit")
            return link(source, target)

        with patch("sj_switchsave.sync.os.link", side_effect=create_collision):
            self.assertEqual(run_sync(config)["failures"], 1)
        self.assertEqual(data.read_bytes(), b"concurrent Syncthing commit")
        stage = save.parent / f".gamevaultops-publish-{save.name}.work"
        self.assertEqual((stage / "previous" / data.name).read_bytes(), b"baseline")
        self.assertEqual((stage / "incoming" / data.name).read_bytes(), b"common")
        self.assertEqual(run_sync(config)["conflicts"], 1)

    def test_peanuts_native_requires_matching_first_baseline(self):
        config, save = self._peanuts_native()
        newer = _extract_romm_zip(
            config, self._romm_zip("existing.zip", b"common", save.name),
            save.name, "switch-default", "2000-01-01T00:00:00Z",
        )
        select_head(config, save.name, "switch-default", newer["revision_id"])
        (save / "save.dat").write_bytes(b"unverified")
        self.assertEqual(run_sync(config)["revisions_ingested"], 0)
        self.assertEqual(run_sync(config)["conflicts"], 1)
        self.assertEqual((save / "save.dat").read_bytes(), b"unverified")
        self.assertEqual(_head_revision(config, save.name, "switch-default")["revision_id"], newer["revision_id"])

    def test_peanuts_native_historical_bytes_do_not_replace_newer_head(self):
        config, save = self._peanuts_native()
        data = save / "save.dat"
        data.write_bytes(b"baseline")
        run_sync(config)
        run_sync(config)
        data.write_bytes(b"newer")
        run_sync(config)
        self.assertEqual(run_sync(config)["revisions_ingested"], 1)
        newer = _head_revision(config, save.name, "switch-default")["revision_id"]
        data.write_bytes(b"baseline")
        run_sync(config)
        self.assertEqual(run_sync(config)["conflicts"], 1)
        self.assertEqual(_head_revision(config, save.name, "switch-default")["revision_id"], newer)
        self.assertEqual(data.read_bytes(), b"baseline")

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

    def test_generated_jksv_exports_are_not_reingested(self):
        source = self._jksv_zip("游戏名", "backup.zip", b"one")
        generated = self._jksv_zip(
            "游戏名", "GameVaultOps-latest-revision.zip", b"two"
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


    def test_eden_accounts_are_separate_and_unobserved_edits_survive_writeback(self):
        title = "0100123412341234"
        account = self.mounts["emulator"] / "user/save/account"
        first = account / "account-one" / title / "0"
        second = account / "account-two" / title / "0"
        for folder, payload in ((first, b"first account"), (second, b"second account")):
            folder.mkdir(parents=True)
            (folder / "save.dat").write_bytes(payload)
        run_sync(self.config)
        run_sync(self.config)
        self.assertEqual(len(list_games(self.config)), 2)

        remote = self._romm_zip("remote.zip", b"new Common head")
        revision = _extract_romm_zip(self.config, remote, title, "switch-default", "2026-12-03T00:00:00Z")
        select_head(self.config, title, "switch-default", revision["revision_id"])
        (first / "save.dat").write_bytes(b"recent unsynchronized edit")
        run_sync(self.config)
        self.assertEqual((first / "save.dat").read_bytes(), b"recent unsynchronized edit")
        self.assertEqual((second / "save.dat").read_bytes(), b"second account")
        run_sync(self.config)
        self.assertEqual(_head_revision(self.config, title, "switch-default")["revision_id"], revision["revision_id"])

    def test_romm_offline_does_not_block_jksv_publish(self):
        config = dataclasses.replace(self.config, romm_url="https://romm.example.test", romm_token="test")
        title = "0100123412341234"
        self._jksv_zip(title, "from-client.zip", b"progress")
        with patch("sj_switchsave.sync._sync_romm", side_effect=OSError("offline")):
            run_sync(config)
            result = run_sync(config)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(list((self.mounts["jksv"] / title).glob("SJ-SwitchSave-latest-*.zip"))), 1)


class PausedSyncTests(unittest.TestCase):
    def test_paused_sync_performs_no_work_even_with_persisted_settings(self):
        import dataclasses
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            mounts = {name: root / name for name in ('common_switch', 'jksv', 'emulator', 'state')}
            for path in mounts.values():
                path.mkdir()
            with patch.dict(os.environ, {'SJ_SWITCHSAVE_SYNC_PAUSED': 'true'}, clear=True):
                config = dataclasses.replace(Config.from_env(), mounts=mounts, min_free_bytes=0)
            result = run_sync(config)
            self.assertEqual(result['status'], 'paused')
            self.assertFalse((mounts['state'] / 'sj-switchsave.sqlite3').exists())

class EndpointFlagTests(unittest.TestCase):
    def test_disabled_jksv_and_eden_do_not_ingest_existing_saves(self):
        import dataclasses
        case = SyncTests(methodName='test_generated_jksv_exports_are_not_reingested')
        case.setUp()
        try:
            case._jksv_zip('game', 'save.zip', b'jksv data')
            eden = case.mounts['emulator'] / 'user/save/account/player/0100123412341234/0'
            eden.mkdir(parents=True)
            (eden / 'save.dat').write_bytes(b'eden data')
            config = dataclasses.replace(case.config, jksv_enabled=False, eden_enabled=False)
            self.assertEqual(run_sync(config)['files_seen'], 0)
            self.assertEqual(run_sync(config)['revisions_ingested'], 0)
            self.assertEqual(list_games(config), [])
        finally:
            case.tearDown()
