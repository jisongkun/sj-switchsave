import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from watchdog.events import FileClosedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent

from sj_switchsave.app import Config, InventoryServer
from sj_switchsave.switch_watch import SwitchExportEvents
from sj_switchsave.sync import update_settings


TITLE = "0100770008DD8000"


class SwitchWatchTests(unittest.TestCase):
    def test_eden_watch_detects_both_account_layouts_and_ignores_temporary_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            notices = []
            handler = SwitchExportEvents(root, lambda: notices.append(True), eden=True)
            for layout in ("account", "0000000000000000"):
                slot = root / "user" / "save" / layout / "player" / TITLE / "0"
                partial = str(slot / ".syncthing.system.tmp")
                handler.dispatch(FileClosedEvent(partial))
                handler.dispatch(FileMovedEvent(partial, str(slot / "system")))
            handler.dispatch(FileClosedEvent(str(root / "user" / "config.ini")))
            self.assertEqual(notices, [True, True])

    def test_notifies_on_final_payload_rename_and_game_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            slot = root / TITLE / "switch-default"
            lease = str(slot / ".mhgu-in-use")
            staging = str(slot / ".syncthing.system.tmp")
            notices = []
            handler = SwitchExportEvents(root, lambda: notices.append(True))

            handler.dispatch(FileClosedEvent(staging))
            handler.dispatch(FileModifiedEvent(lease))
            handler.dispatch(FileClosedEvent(str(root / "unrelated.bin")))
            self.assertEqual(notices, [])
            handler.dispatch(FileMovedEvent(staging, str(slot / "system")))
            handler.dispatch(FileDeletedEvent(lease))
            self.assertEqual(len(notices), 2)

    def test_native_watch_uses_bound_titles_and_direct_payload_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            notices = []
            handler = SwitchExportEvents(root, lambda: notices.append(True), native_titles={TITLE})
            handler.dispatch(FileClosedEvent(str(root / TITLE / "gameState")))
            handler.dispatch(FileClosedEvent(str(root / TITLE / "SaveData" / "gameState")))
            handler.dispatch(FileDeletedEvent(str(root / f"{TITLE}.lock")))
            handler.dispatch(FileClosedEvent(str(root / TITLE / ".syncthing.gameState.tmp")))
            handler.dispatch(FileClosedEvent(str(root / "0100300012F2A000" / "gameState")))
            self.assertEqual(len(notices), 3)

    def test_worker_runs_two_checks_after_notice_even_when_first_try_is_busy(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            root = state / "switch"
            root.mkdir()
            config = Config({"state": state, "switch_exports": root}, None, None,
                            "missing", "admin", None, "missing")
            server = InventoryServer(("127.0.0.1", 0), config)
            calls = []
            checked_twice = threading.Event()

            def run(trigger):
                calls.append(trigger)
                attempts = calls.count("switch_export_event")
                if attempts == 3:
                    checked_twice.set()
                return attempts != 1

            try:
                with patch("sj_switchsave.app.SWITCH_EXPORT_SETTLE_SECONDS", 0.05), \
                     patch("sj_switchsave.switch_watch.watch_switch_exports") as watch, \
                     patch.object(server, "_run_sync_once", side_effect=run):
                    server.start_sync_worker()
                    on_change = watch.call_args.args[1]
                    on_change()
                    on_change()
                    self.assertTrue(checked_twice.wait(3), calls)
                    self.assertEqual(calls, ["startup"] + ["switch_export_event"] * 3)

                    update_settings(config, sync_enabled=False, file_interval_seconds=6000)
                    on_change()
                    time.sleep(0.2)
                    self.assertEqual(len(calls), 4)
            finally:
                server.server_close()
