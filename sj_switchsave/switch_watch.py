"""Wake synchronization when a save changes on a mounted filesystem."""

import os
from pathlib import Path
from typing import Callable

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .app import TITLE_ID_RE
from .sync import PEANUTS_NATIVE_SIDECARS, SWITCH_EXPORT_CONTROL


class SwitchExportEvents(FileSystemEventHandler):
    def __init__(
        self, root: Path, on_change: Callable[[], None], *, native_titles: set[str] | None = None, eden: bool = False
    ):
        self.root = root
        self.on_change = on_change
        self.native_titles = native_titles
        self.eden = eden

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "deleted", "modified", "moved", "closed"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        if self._matches(event.src_path, event.is_directory,
                         removing=event.event_type in {"deleted", "moved"}) or (
            event.dest_path and self._matches(event.dest_path, event.is_directory)
        ):
            self.on_change()

    def _matches(self, path: bytes | str, is_directory: bool, *, removing: bool = False) -> bool:
        candidate = Path(os.fsdecode(path))
        if not candidate.is_relative_to(self.root):
            return False
        parts = candidate.relative_to(self.root).parts
        if not parts:
            return False
        if self.eden:
            if (len(parts) < 6 or parts[:2] != ("user", "save")
                    or parts[2] not in {"account", "0000000000000000"}
                    or not TITLE_ID_RE.fullmatch(parts[4]) or parts[5] != "0"):
                return False
            return not any(part.startswith((".syncthing.", ".sj-switchsave-", "._")) for part in parts[6:])
        if self.native_titles is not None:
            title, _, suffix = parts[0].partition(".")
            if title.upper() not in self.native_titles:
                return False
            if suffix:
                return ".sync-conflict-" in parts[0].lower() or (
                    len(parts) == 1 and f".{suffix.lower()}" in PEANUTS_NATIVE_SIDECARS
                )
            if len(parts) == 2 and parts[-1] in {".mhgu-in-use", ".gamevaultops-in-use"}:
                return removing
            return not any(part in SWITCH_EXPORT_CONTROL or part.startswith(("._", ".syncthing."))
                           for part in parts[1:])
        if not TITLE_ID_RE.fullmatch(parts[0]) or parts[0] != parts[0].upper():
            return False
        if len(parts) == 1:
            return is_directory
        if parts[1].startswith("."):
            return False
        if len(parts) == 2:
            return is_directory
        if len(parts) == 3 and parts[-1] in {".mhgu-in-use", ".gamevaultops-in-use"}:
            return removing
        return not any(part in SWITCH_EXPORT_CONTROL or part.startswith(("._", ".syncthing."))
                       for part in parts[2:])


def watch_switch_exports(
    root: Path, on_change: Callable[[], None], *, native_titles: set[str] | None = None, eden: bool = False
) -> BaseObserver:
    root = root.resolve()
    observer = Observer()
    observer.schedule(SwitchExportEvents(root, on_change, native_titles=native_titles, eden=eden), str(root), recursive=True)
    observer.start()
    return observer
