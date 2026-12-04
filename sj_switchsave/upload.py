"""Recognize and import save archives and folders from the dashboard."""

from __future__ import annotations

import datetime as dt
import errno
import hmac
import html
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import nullcontext
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, NamedTuple
from urllib.parse import unquote

from . import files, store, sync
from .titles import english_name

if TYPE_CHECKING:
    from .app import Config, InventoryHandler

FOLDER_TYPE = "application/vnd.sj-switchsave.folder"
MAX_FOLDER_INDEX = 1024 * 1024


class UploadError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class SaveInput(NamedTuple):
    root: Path
    kind: str
    title: str
    profile: str


def _archive_limit(config: Config) -> int:
    return min(config.web_upload_max_bytes, store.MAX_ZIP_BYTES)


def _write_file(stream: BinaryIO, destination: Path | None, size: int) -> None:
    target = nullcontext()
    if destination is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = destination.open("xb")
    with target as output:
        while size:
            chunk = stream.read(min(size, store.HASH_CHUNK))
            if not chunk:
                raise ValueError("The upload ended before all its files arrived.")
            if output is not None:
                output.write(chunk)
            size -= len(chunk)


def _ignored(path: PurePosixPath) -> bool:
    return any(part in {"__MACOSX", ".DS_Store"} or part.startswith("._") for part in path.parts)


def _zip_identity(comment: bytes, filename: str) -> tuple[str, str]:
    if comment.startswith(files.SAVE_ZIP_IDENTITY):
        identity = json.loads(comment[len(files.SAVE_ZIP_IDENTITY):])
        if not isinstance(identity, dict) or not all(isinstance(identity.get(key), str) for key in ("title_id", "profile_id")):
            raise ValueError("The ZIP contains an invalid SJ SwitchSave identity.")
        return store._validate_identity(identity["title_id"], identity["profile_id"])
    stem = PurePosixPath(filename).stem
    if store.TITLE_ID_RE.fullmatch(stem):
        return stem.upper(), ""
    title, _, remainder = stem.partition("-")
    old_download = re.fullmatch(r"(.+)-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{10}", remainder)
    if store.TITLE_ID_RE.fullmatch(title) and old_download:
        return store._validate_identity(title, old_download[1])
    return "", ""


def _stage_zip(archive_path: Path, root: Path, config: Config, filename: str) -> tuple[str, str]:
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) > store.MAX_ZIP_FILES:
            raise ValueError("The ZIP contains too many entries.")
        if sum(entry.file_size for entry in entries) > _archive_limit(config):
            raise UploadError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The expanded save exceeds the upload limit.")
        for entry in entries:
            member = store._safe_member(entry)
            if entry.is_dir() or _ignored(member):
                continue
            with archive.open(entry) as stream:
                destination = root.joinpath(*member.parts)
                _write_file(stream, destination, entry.file_size)
                stream.read(1)  # Check CRC for empty entries as well.
            try:
                stamp = dt.datetime(*entry.date_time, tzinfo=dt.timezone.utc).timestamp()
                os.utime(destination, (stamp, stamp))
            except (OSError, ValueError, OverflowError):
                pass
        return _zip_identity(archive.comment, filename)


def _stage_folder(stream: BinaryIO, root: Path, remaining: int, limit: int) -> None:
    prefix = stream.read(4)
    index_size = int.from_bytes(prefix, "big")
    if len(prefix) != 4 or not 0 < index_size <= min(MAX_FOLDER_INDEX, remaining - 4):
        raise ValueError("The folder upload has an invalid file list.")
    entries = json.loads(stream.read(index_size))
    if not isinstance(entries, list) or not entries or len(entries) > store.MAX_ZIP_FILES:
        raise ValueError("The folder upload has an invalid file list.")
    remaining -= 4 + index_size
    if remaining > limit:
        raise UploadError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The folder exceeds the size limit.")
    destinations = []
    for entry in entries:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("The folder upload has an invalid file entry.")
        name, size = entry
        if not isinstance(name, str) or "\0" in name or type(size) is not int or not 0 <= size <= remaining:
            raise ValueError("The folder upload has an invalid file entry.")
        member = store._safe_member(zipfile.ZipInfo(name))
        destinations.append((member, size))
        remaining -= size
    if remaining:
        raise ValueError("The folder upload size does not match its file list.")
    for member, size in destinations:
        destination = None if _ignored(member) else root.joinpath(*member.parts)
        _write_file(stream, destination, size)


def _find_layout(path: Path, known_profiles: set[str]) -> SaveInput | None:
    folders = path.parts[:-1]
    for offset, part in enumerate(folders):
        prefix = folders[offset:]
        if len(prefix) >= 3 and (offset == 0 or folders[offset - 1] == "save") and store.TITLE_ID_RE.fullmatch(prefix[2]):
            _, account, title, *_ = prefix
            if part == "account" and prefix[3:4] == ("0",):
                return SaveInput(Path(*folders[:offset + 4]), "emulator", title.upper(), account)
            if part == "0000000000000000":
                return SaveInput(Path(*folders[:offset + 3]), "emulator", title.upper(), account)
        if part == "switch-exports" and len(prefix) >= 3 and store.TITLE_ID_RE.fullmatch(prefix[1]):
            title, profile = store._validate_identity(prefix[1], prefix[2])
            return SaveInput(Path(*folders[:offset + 3]), "raw", title, profile)
    if folders and store.TITLE_ID_RE.fullmatch(folders[0]):
        if len(folders) > 1 and folders[1] in known_profiles:
            return SaveInput(Path(*folders[:2]), "raw", folders[0].upper(), folders[1])
        return SaveInput(Path(folders[0]), "raw", folders[0].upper(), "")
    return None


def _identify_saves(root: Path, zip_identity: tuple[str, str], known_profiles: set[str]) -> list[SaveInput]:
    paths = sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file())
    jksv = {}
    for path in paths:
        if path.name == ".nx_save_meta.bin":
            metadata, _, _ = store.inspect_jksv_directory(root / path.parent)
            jksv[path.parent] = SaveInput(path.parent, "jksv", metadata.application_id, "")
    zip_title, zip_profile = zip_identity
    recognized = set()
    for path in paths:
        backups = [jksv[parent] for parent in path.parents if parent in jksv]
        if len(backups) > 1:
            raise ValueError("The upload contains overlapping JKSV backup folders.")
        if backups:
            save = backups[0]._replace(profile=zip_profile)
        elif zip_profile:
            save = SaveInput(Path(), "raw", zip_title, zip_profile)
        else:
            save = _find_layout(path, known_profiles)
        if save is None:
            if not zip_title:
                raise ValueError("Could not identify this save. Upload a JKSV backup, a dashboard ZIP, or keep the original Title ID and save folder layout.")
            save = SaveInput(Path(), "raw", zip_title, zip_profile)
        elif zip_title and zip_title != save.title:
            raise ValueError("The ZIP and its save files identify different games.")
        recognized.add(save)
    if not recognized:
        raise ValueError("The upload contains no save files.")
    by_root = {save.root: save for save in recognized}
    if len(by_root) != len(recognized) or any(parent in by_root for path in by_root for parent in path.parents):
        raise ValueError("The upload contains overlapping save layouts. Choose the backup folders separately.")
    return sorted(recognized)


def _import_saves(config: Config, root: Path, saves: list[SaveInput]) -> list[dict]:
    default_profile = sync.get_settings(config)["default_profile_id"]
    results = []
    for save in saves:
        source = root / save.root
        if save.kind == "jksv":
            profile = save.profile or sync.resolve_jksv_profile(config, source, default_profile)
            imported = store.import_jksv_backup(config, source, profile, uploaded=True)
        else:
            profile = save.profile or default_profile
            if save.kind == "emulator":
                profile = sync._eden_profile(config, save.profile, default_profile)
            title, profile = store._validate_identity(save.title, profile)
            imported = sync._import_payload_directory(
                config, source, title, profile, source_kind="manual_upload", source_mount_id="state",
                source_time=None, track_replica=False,
            )
        title, revision = imported["title_id"], imported["revision_id"]
        current = files._head(config.mounts["common_switch"].resolve(), title, profile)
        if current is None:
            store.select_head(config, title, profile, revision)
            current = revision
        results.append({
            "title_id": title,
            "game_name": english_name(title),
            "profile_id": profile,
            "revision_id": revision,
            "deduplicated": imported["deduplicated"],
            "current": current == revision,
            "history_url": files.identity_path(title, profile),
        })
    return results


def receive_upload(handler: InventoryHandler) -> list[dict]:
    server = handler.server
    config = server.config
    token = handler.headers.get("X-CSRF-Token", "")
    if not token.isascii() or not hmac.compare_digest(token, server.csrf_token):
        raise UploadError(HTTPStatus.FORBIDDEN, "Reload the upload page and try again.")
    if config.sync_paused:
        raise UploadError(HTTPStatus.CONFLICT, "The service is paused.")
    content_type = handler.headers.get_content_type()
    if content_type not in {"application/zip", FOLDER_TYPE}:
        raise UploadError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Choose a ZIP or a folder containing save files.")
    lengths = handler.headers.get_all("Content-Length", [])
    if (
        len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0])
        or int(lengths[0]) == 0 or handler.headers.get("Transfer-Encoding") is not None
    ):
        raise UploadError(HTTPStatus.BAD_REQUEST, "Send a nonempty upload with a Content-Length header.")
    length = int(lengths[0])
    limit = _archive_limit(config) + (MAX_FOLDER_INDEX + 4 if content_type == FOLDER_TYPE else 0)
    if length > limit:
        raise UploadError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The upload exceeds the size limit.")
    if not server.upload_lock.acquire(blocking=False):
        raise UploadError(HTTPStatus.CONFLICT, "Another upload is in progress. Try again shortly.")
    try:
        try:
            store._require_safe_writes(config, ("common_switch", "state"))
        except RuntimeError as exc:
            raise UploadError(HTTPStatus.SERVICE_UNAVAILABLE, "The save store is unavailable for writes.") from exc
        state = config.mounts["state"]
        if shutil.disk_usage(state).free - length < config.min_free_bytes:
            raise UploadError(HTTPStatus.INSUFFICIENT_STORAGE, "There is insufficient space for the upload.")
        with tempfile.TemporaryDirectory(prefix=".sj-switchsave-upload-", dir=state) as temporary:
            staging = Path(temporary)
            root = staging / "files"
            root.mkdir()
            handler.connection.settimeout(60)
            if content_type == FOLDER_TYPE:
                _stage_folder(handler.rfile, root, length, _archive_limit(config))
                identity = "", ""
            else:
                path = staging / "save.zip"
                _write_file(handler.rfile, path, length)
                filename = unquote(handler.headers.get("X-Save-Filename", ""), errors="strict")
                if not filename or "\\" in filename or "\0" in filename or PurePosixPath(filename).name != filename:
                    filename = ""
                identity = _stage_zip(path, root, config, filename)
            if not server.sync_lock.acquire(blocking=False):
                raise UploadError(HTTPStatus.CONFLICT, "Sync is in progress. Try the upload again shortly.")
            try:
                known_profiles = {sync.get_settings(config)["default_profile_id"]}
                for table in ("profile_bindings", "revisions"):
                    known_profiles.update(row[0] for row in sync._read_sync_rows(
                        config, table, f"SELECT DISTINCT profile_id FROM {table} WHERE platform='switch'",
                    ))
                saves = _identify_saves(root, identity, known_profiles)
                return _import_saves(config, root, saves)
            finally:
                server.sync_lock.release()
    except TimeoutError as exc:
        raise UploadError(HTTPStatus.REQUEST_TIMEOUT, "The upload timed out.") from exc
    except ValueError as exc:
        raise UploadError(HTTPStatus.BAD_REQUEST, str(exc)[:256]) from exc
    except (zipfile.BadZipFile, EOFError, FileExistsError, NotADirectoryError, IsADirectoryError, RuntimeError) as exc:
        raise UploadError(HTTPStatus.BAD_REQUEST, "The save could not be imported. Check its contents and format.") from exc
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise UploadError(HTTPStatus.INSUFFICIENT_STORAGE, "There is insufficient space for the save.") from exc
        raise UploadError(HTTPStatus.INTERNAL_SERVER_ERROR, "The save could not be written.") from exc
    except sqlite3.DatabaseError as exc:
        raise UploadError(HTTPStatus.INTERNAL_SERVER_ERROR, "The save database could not be updated.") from exc
    finally:
        server.upload_lock.release()


def render_upload_page(config: Config, csrf_token: str) -> bytes:
    limit = _archive_limit(config)
    limit_label = f"{limit // 1024**2:,} MiB" if limit % 1024**2 == 0 else f"{limit:,} bytes"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload save · SJ SwitchSave</title><script src="/saves/upload.js" defer></script>
<style>
  html {{ color-scheme: light dark; font-family: system-ui, sans-serif; line-height: 1.5; }}
  main {{ width: min(36rem, calc(100% - 2rem)); margin: 2.5rem auto; }}
  form, label {{ display: grid; gap: .4rem; }} form {{ gap: 1rem; }}
  input, button {{ font: inherit; padding: .45rem; max-width: 100%; }}
  button {{ justify-self: start; padding-inline: 1rem; }}
</style></head><body><main>
<a href="/">Back to service monitor</a>
<h1>Upload saves</h1>
<p>Choose a JKSV backup, a ZIP from SJ SwitchSave, or save files in their original Switch or emulator folder layout. The service identifies the game and player automatically.</p>
<form id="upload" method="post" action="/api/save-upload" data-max-bytes="{limit}">
  <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">
  <label>ZIP file <input type="file" name="archive" accept=".zip,application/zip"></label>
  <label>Save folder <input type="file" name="folder" webkitdirectory multiple></label>
  <small>Up to {limit_label} per upload, including expanded files.</small>
  <button type="submit" disabled>Upload saves</button>
</form>
<p role="status" id="upload-status"></p>
<ul id="upload-results" hidden></ul>
<noscript><p>Enable JavaScript to upload from this page.</p></noscript>
</main></body></html>""".encode()


UPLOAD_SCRIPT = b"""const form = document.querySelector('#upload');
const fields = form.elements;
const button = form.querySelector('button');
const status = document.querySelector('#upload-status');
const results = document.querySelector('#upload-results');
fields.archive.addEventListener('change', () => { if (fields.archive.files.length) fields.folder.value = ''; });
fields.folder.addEventListener('change', () => { if (fields.folder.files.length) fields.archive.value = ''; });
function folderBody(files) {
    const index = new TextEncoder().encode(JSON.stringify(files.map(file => [file.webkitRelativePath, file.size])));
    const header = new DataView(new ArrayBuffer(4));
    header.setUint32(0, index.length);
    return new Blob([header.buffer, index, ...files]);
}
form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const archive = fields.archive.files[0];
    const files = Array.from(fields.folder.files);
    results.replaceChildren();
    results.hidden = true;
    if (!archive && !files.length) {
        status.textContent = 'Choose a ZIP file or a save folder.';
        return;
    }
    if ((archive?.size ?? files.reduce((total, file) => total + file.size, 0)) > Number(form.dataset.maxBytes)) {
        status.textContent = 'Choose a ZIP or folder within the upload limit.';
        return;
    }
    button.disabled = true;
    status.textContent = 'Uploading and identifying saves...';
    const headers = {'X-CSRF-Token': fields.csrf_token.value};
    headers['Content-Type'] = archive ? 'application/zip' : 'application/vnd.sj-switchsave.folder';
    if (archive) headers['X-Save-Filename'] = encodeURIComponent(archive.name);
    try {
        const response = await fetch(form.action, {method: 'POST', headers, body: archive || folderBody(files)});
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            status.textContent = result.error || 'Upload failed (HTTP ' + response.status + ').';
            return;
        }
        status.textContent = result.items.length === 1 ? 'Save identified.' : 'Saves identified.';
        for (const save of result.items) {
            const entry = document.createElement('li');
            const link = document.createElement('a');
            link.href = save.history_url;
            link.textContent = save.game_name + ' / ' + save.profile_id;
            entry.append(link, save.deduplicated ? ' - already in history' : ' - added to history');
            if (save.current) entry.append(' (current version)');
            results.append(entry);
        }
        results.hidden = false;
        form.reset();
    } catch {
        status.textContent = 'Could not confirm the upload. You can try again.';
    } finally {
        button.disabled = false;
    }
});
button.disabled = false;
"""
