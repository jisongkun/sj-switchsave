"""Small periodic reconciler for Switch saves and RomM.

The file mounts remain the transport.  SQLite only stores observations,
settings, replica pointers, and run results; save payloads live in Common.
"""

from __future__ import annotations

import datetime as dt
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from .app import Config, TITLE_ID_RE, utc_now
from .store import (
    HASH_CHUNK,
    MAX_ZIP_BYTES,
    MAX_ZIP_FILES,
    _connect,
    _find_manifest,
    _require_safe_writes,
    _revision_id,
    _safe_member,
    content_tree_hash,
    import_jksv_backup,
    inspect_jksv_directory,
    inspect_jksv_zip,
    export_jksv_zip,
    select_head,
)


DEFAULT_INTERVAL_SECONDS = 60
MIN_INTERVAL_SECONDS = 15
MAX_INTERVAL_SECONDS = 86_400
DEFAULT_PROFILE_ID = "switch-default"
CONFLICT_WINDOW_SECONDS = 120


def ensure_sync_schema(config: Config) -> None:
    connection = _connect(config)
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
              key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sync_runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT, trigger_kind TEXT NOT NULL,
              started_at TEXT NOT NULL, completed_at TEXT, status TEXT NOT NULL,
              files_seen INTEGER NOT NULL DEFAULT 0,
              revisions_ingested INTEGER NOT NULL DEFAULT 0,
              downloads INTEGER NOT NULL DEFAULT 0,
              uploads INTEGER NOT NULL DEFAULT 0,
              no_ops INTEGER NOT NULL DEFAULT 0,
              conflicts INTEGER NOT NULL DEFAULT 0,
              failures INTEGER NOT NULL DEFAULT 0,
              error TEXT
            );
            CREATE TABLE IF NOT EXISTS file_observations (
              mount_id TEXT NOT NULL, relative_path TEXT NOT NULL,
              size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
              stable_count INTEGER NOT NULL, observed_at TEXT NOT NULL,
              PRIMARY KEY(mount_id, relative_path)
            );
            CREATE TABLE IF NOT EXISTS conflicts (
              id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL,
              title_id TEXT NOT NULL, profile_id TEXT NOT NULL,
              left_revision_id TEXT, right_revision_id TEXT,
              reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
              observed_at TEXT NOT NULL,
              UNIQUE(platform, title_id, profile_id, left_revision_id, right_revision_id, reason)
            );
            CREATE TABLE IF NOT EXISTS romm_links (
              platform TEXT NOT NULL, title_id TEXT NOT NULL, profile_id TEXT NOT NULL,
              rom_id INTEGER NOT NULL, slot TEXT NOT NULL, save_id INTEGER,
              revision_id TEXT, server_content_hash TEXT, server_updated_at TEXT,
              observed_at TEXT NOT NULL,
              PRIMARY KEY(platform, title_id, profile_id)
            );
            CREATE TABLE IF NOT EXISTS aerofoil_links (
              profile_id TEXT NOT NULL, title_id TEXT NOT NULL,
              save_id TEXT NOT NULL, revision_id TEXT NOT NULL,
              content_hash TEXT NOT NULL, server_created_at TEXT,
              observed_at TEXT NOT NULL,
              PRIMARY KEY(profile_id, title_id, save_id)
            );
            CREATE TABLE IF NOT EXISTS service_state (
              key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """
        )
        now = utc_now()
        with connection:
            connection.execute(
                "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES ('sync_enabled',?,?)",
                ("1" if config.sync_enabled_default else "0", now),
            )
            connection.execute(
                "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES ('file_interval_seconds',?,?)",
                (str(config.file_interval_seconds_default), now),
            )
            connection.execute(
                "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES ('default_profile_id',?,?)",
                (config.default_profile_id, now),
            )
    finally:
        connection.close()


def get_settings(config: Config) -> dict[str, Any]:
    ensure_sync_schema(config)
    connection = _connect(config)
    try:
        values = {row["key"]: row["value"] for row in connection.execute("SELECT key,value FROM settings")}
    finally:
        connection.close()
    try:
        interval = int(values.get("file_interval_seconds", DEFAULT_INTERVAL_SECONDS))
    except ValueError:
        interval = DEFAULT_INTERVAL_SECONDS
    return {
        "sync_enabled": values.get("sync_enabled", "1") == "1",
        "file_interval_seconds": max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, interval)),
        "default_profile_id": values.get("default_profile_id", DEFAULT_PROFILE_ID),
    }


def update_settings(config: Config, *, sync_enabled: bool, file_interval_seconds: int) -> dict[str, Any]:
    interval = max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, int(file_interval_seconds)))
    ensure_sync_schema(config)
    connection = _connect(config)
    try:
        with connection:
            for key, value in (("sync_enabled", "1" if sync_enabled else "0"), ("file_interval_seconds", str(interval))):
                connection.execute(
                    "INSERT INTO settings(key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, value, utc_now()),
                )
    finally:
        connection.close()
    return get_settings(config)


def sync_status(config: Config) -> dict[str, Any]:
    ensure_sync_schema(config)
    connection = _connect(config)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        connection.close()
    return {"settings": get_settings(config), "last_run": dict(row) if row else None}


def _parse_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _head_revision(config: Config, title_id: str, profile_id: str) -> sqlite3.Row | None:
    head_path = config.mounts["common_switch"] / title_id / profile_id / "refs" / "head.json"
    try:
        revision_id = json.loads(head_path.read_text(encoding="utf-8"))["revision_id"]
    except (OSError, KeyError, json.JSONDecodeError):
        return None
    connection = _connect(config)
    try:
        return connection.execute("SELECT * FROM revisions WHERE revision_id=?", (revision_id,)).fetchone()
    finally:
        connection.close()


def _record_conflict(
    config: Config,
    title_id: str,
    profile_id: str,
    left_revision_id: str | None,
    right_revision_id: str | None,
    reason: str,
) -> None:
    connection = _connect(config)
    try:
        with connection:
            connection.execute(
                "INSERT OR IGNORE INTO conflicts(platform,title_id,profile_id,left_revision_id,right_revision_id,reason,status,observed_at) VALUES ('switch',?,?,?,?,?,'open',?)",
                (title_id, profile_id, left_revision_id, right_revision_id, reason, utc_now()),
            )
    finally:
        connection.close()


def _promote_if_newer(config: Config, result: dict[str, Any]) -> str:
    candidate_id = result["revision_id"]
    title_id = result["title_id"]
    profile_id = result["profile_id"]
    head = _head_revision(config, title_id, profile_id)
    if head is None or head["revision_id"] == candidate_id:
        select_head(config, title_id, profile_id, candidate_id)
        return "head"
    connection = _connect(config)
    try:
        candidate = connection.execute("SELECT * FROM revisions WHERE revision_id=?", (candidate_id,)).fetchone()
    finally:
        connection.close()
    if not candidate or candidate["content_hash"] == head["content_hash"]:
        return "same"
    candidate_time = _parse_time(candidate["source_time"]) or _parse_time(candidate["ingested_at"])
    head_time = _parse_time(head["source_time"]) or _parse_time(head["ingested_at"])
    if candidate_time and head_time:
        delta = (candidate_time - head_time).total_seconds()
        if delta > CONFLICT_WINDOW_SECONDS:
            select_head(config, title_id, profile_id, candidate_id)
            return "head"
        if delta < -CONFLICT_WINDOW_SECONDS:
            return "older"
    _record_conflict(
        config,
        title_id,
        profile_id,
        head["revision_id"],
        candidate_id,
        "Content differs and source timestamps cannot determine a reliable order",
    )
    return "conflict"


def _observe_stable(config: Config, mount_id: str, path: Path) -> bool:
    root = config.mounts[mount_id].resolve()
    resolved = path.resolve()
    stat = resolved.stat()
    if resolved.is_dir():
        size = 0
        mtime_ns = stat.st_mtime_ns
        for child in resolved.rglob("*"):
            if child.is_file() and not child.is_symlink():
                child_stat = child.stat()
                size += child_stat.st_size
                mtime_ns = max(mtime_ns, child_stat.st_mtime_ns)
    else:
        size, mtime_ns = stat.st_size, stat.st_mtime_ns
    relative = resolved.relative_to(root).as_posix()
    connection = _connect(config)
    try:
        old = connection.execute(
            "SELECT size_bytes,mtime_ns,stable_count FROM file_observations WHERE mount_id=? AND relative_path=?",
            (mount_id, relative),
        ).fetchone()
        stable_count = old["stable_count"] + 1 if old and old["size_bytes"] == size and old["mtime_ns"] == mtime_ns else 1
        with connection:
            connection.execute(
                "INSERT INTO file_observations(mount_id,relative_path,size_bytes,mtime_ns,stable_count,observed_at) VALUES (?,?,?,?,?,?) ON CONFLICT(mount_id,relative_path) DO UPDATE SET size_bytes=excluded.size_bytes,mtime_ns=excluded.mtime_ns,stable_count=excluded.stable_count,observed_at=excluded.observed_at",
                (mount_id, relative, size, mtime_ns, stable_count, utc_now()),
            )
    finally:
        connection.close()
    return stable_count >= 2


def _discover_jksv(root: Path) -> list[Path]:
    candidates: list[Path] = []
    for path in root.rglob("*.zip"):
        if (
            path.is_file()
            and not path.is_symlink()
            and not path.name.startswith(".sj-switchsave-")
            and not path.name.startswith("SJ-SwitchSave-latest-")
        ):
            candidates.append(path)
    for metadata in root.rglob(".nx_save_meta.bin"):
        if metadata.is_file() and not metadata.is_symlink():
            candidates.append(metadata.parent)
    return sorted(set(candidates), key=lambda item: item.as_posix())


def resolve_jksv_profile(
    config: Config, candidate: Path, default_profile_id: str = DEFAULT_PROFILE_ID
) -> str:
    """Map JKSV's real AccountUid/save type to one stable logical profile."""
    if candidate.is_file():
        metadata, _, _ = inspect_jksv_zip(candidate)
    else:
        metadata, _, _ = inspect_jksv_directory(candidate)
    connection = _connect(config)
    try:
        existing = connection.execute(
            "SELECT profile_id FROM profile_bindings WHERE platform='switch' AND endpoint='jksv' AND endpoint_user_id=?",
            (metadata.account_uid,),
        ).fetchone()
        if existing:
            return str(existing["profile_id"])
        if metadata.account_uid == "0" * 32:
            return "switch-device"
        default_binding = connection.execute(
            "SELECT endpoint_user_id FROM profile_bindings WHERE platform='switch' AND profile_id=? AND endpoint='jksv'",
            (default_profile_id,),
        ).fetchone()
        if not default_binding:
            return default_profile_id
        return f"switch-{metadata.account_uid[:12]}"
    finally:
        connection.close()


def _discover_emulator(root: Path) -> list[tuple[str, str, Path]]:
    candidates: list[tuple[str, str, Path]] = []
    account = root / "user" / "save" / "account"
    if account.is_dir():
        for profile in account.iterdir():
            if not profile.is_dir() or profile.is_symlink():
                continue
            for title in profile.iterdir():
                title_id = title.name.upper()
                data = title / "0"
                if TITLE_ID_RE.fullmatch(title_id) and data.is_dir() and any(item.is_file() for item in data.rglob("*")):
                    candidates.append((title_id, profile.name, data))
    legacy = root / "user" / "save" / "0000000000000000"
    if legacy.is_dir():
        for profile in legacy.iterdir():
            if not profile.is_dir() or profile.is_symlink():
                continue
            for title in profile.iterdir():
                title_id = title.name.upper()
                if TITLE_ID_RE.fullmatch(title_id) and title.is_dir() and any(item.is_file() for item in title.rglob("*")):
                    candidates.append((title_id, profile.name, title))
    return candidates


def _import_payload_directory(
    config: Config,
    source: Path,
    title_id: str,
    profile_id: str,
    *,
    source_kind: str,
    source_mount_id: str,
    source_time: str | None,
) -> dict[str, Any]:
    title_id = title_id.upper()
    _require_safe_writes(config, ("common_switch", "state"))
    common_root = config.mounts["common_switch"].resolve()
    source_root = config.mounts[source_mount_id].resolve()
    source = source.resolve()
    if source != source_root and source_root not in source.parents:
        raise ValueError("save payload is outside its configured mount")
    revisions_root = common_root / title_id / profile_id / "revisions"
    revisions_root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".sj-switchsave-import-", dir=revisions_root))
    try:
        data_root = stage / "data"
        shutil.copytree(source, data_root, copy_function=shutil.copy2)
        content_hash, file_count, size_bytes, max_mtime = content_tree_hash(data_root)
        existing = _find_manifest(common_root, title_id, profile_id, content_hash)
        if existing:
            shutil.rmtree(stage)
            stage = None
            revision_id, common_relative_path = existing
            deduplicated = True
        else:
            revision_id = _revision_id()
            final_root = revisions_root / revision_id
            manifest = {
                "schema_version": 1,
                "platform": "switch",
                "title_id": title_id,
                "profile_id": profile_id,
                "save_type": "account",
                "revision_id": revision_id,
                "parent_revision_ids": [],
                "content_hash": content_hash,
                "source_time": source_time or max_mtime,
                "source_time_kind": "source_updated_at" if source_time else "payload_mtime",
                "ingested_at": utc_now(),
                "source": {
                    "kind": source_kind,
                    "mount_id": source_mount_id,
                    "relative_path": source.relative_to(source_root).as_posix(),
                },
                "payload": {"format": "directory", "root": "data", "file_count": file_count, "size_bytes": size_bytes},
            }
            (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            stage.rename(final_root)
            stage = None
            common_relative_path = final_root.relative_to(common_root).as_posix()
            deduplicated = False
        manifest = json.loads((common_root / common_relative_path / "manifest.json").read_text(encoding="utf-8"))
        connection = _connect(config)
        try:
            with connection:
                connection.execute(
                    "INSERT OR IGNORE INTO revisions(revision_id,platform,title_id,profile_id,content_hash,source_time,source_time_kind,ingested_at,source_kind,source_mount_id,source_relative_path,common_relative_path,file_count,size_bytes) VALUES (?,'switch',?,?,?,?,?,?,?,?,?,?,?,?)",
                    (revision_id, title_id, profile_id, content_hash, manifest.get("source_time"), manifest["source_time_kind"], manifest["ingested_at"], source_kind, source_mount_id, source.relative_to(source_root).as_posix(), common_relative_path, manifest["payload"]["file_count"], manifest["payload"]["size_bytes"]),
                )
                connection.execute(
                    "INSERT INTO replicas(platform,title_id,profile_id,endpoint,revision_id,mount_id,relative_path,state,observed_at) VALUES ('switch',?,?,?,?,?,?,?,?) ON CONFLICT(platform,title_id,profile_id,endpoint) DO UPDATE SET revision_id=excluded.revision_id,mount_id=excluded.mount_id,relative_path=excluded.relative_path,state=excluded.state,observed_at=excluded.observed_at",
                    (title_id, profile_id, source_kind, revision_id, source_mount_id, source.relative_to(source_root).as_posix(), "observed", utc_now()),
                )
        finally:
            connection.close()
        return {"revision_id": revision_id, "content_hash": content_hash, "deduplicated": deduplicated, "title_id": title_id, "profile_id": profile_id}
    finally:
        if stage is not None and stage.exists():
            shutil.rmtree(stage)


def _extract_save_zip(
    config: Config,
    archive_path: Path,
    title_id: str,
    profile_id: str,
    updated_at: str,
    *,
    source_kind: str,
) -> dict[str, Any]:
    temp_root = Path(tempfile.mkdtemp(prefix=f"sj-switchsave-{source_kind}-", dir=config.mounts["state"]))
    data_root = temp_root / "payload"
    data_root.mkdir()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_FILES or sum(info.file_size for info in infos) > MAX_ZIP_BYTES:
                raise ValueError(f"{source_kind} save ZIP exceeds safety limits")
            members = [(info, _safe_member(info)) for info in infos]
            files = [(info, path) for info, path in members if not info.is_dir()]
            if not files:
                raise ValueError(f"{source_kind} save ZIP payload is empty")
            strip_title = all(path.parts[0].upper() == title_id for _, path in files)
            for info, member in members:
                parts = member.parts[1:] if strip_title else member.parts
                if not parts:
                    continue
                target = data_root.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source_file, target.open("xb") as target_file:
                        shutil.copyfileobj(source_file, target_file, HASH_CHUNK)
                    try:
                        stamp = dt.datetime(*info.date_time, tzinfo=dt.timezone.utc).timestamp()
                        os.utime(target, (stamp, stamp))
                    except (OSError, ValueError, OverflowError):
                        pass
        return _import_payload_directory(
            config,
            data_root,
            title_id,
            profile_id,
            source_kind=source_kind,
            source_mount_id="state",
            source_time=updated_at,
        )
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def _extract_romm_zip(
    config: Config, archive_path: Path, title_id: str, profile_id: str, updated_at: str
) -> dict[str, Any]:
    return _extract_save_zip(
        config,
        archive_path,
        title_id,
        profile_id,
        updated_at,
        source_kind="romm",
    )


def _aerofoil_headers(config: Config) -> dict[str, str]:
    if not config.aerofoil_username or not config.aerofoil_password:
        raise RuntimeError("AeroFoil credentials are not configured")
    token = base64.b64encode(
        f"{config.aerofoil_username}:{config.aerofoil_password}".encode("utf-8")
    ).decode("ascii")
    return {
        "Accept": "application/json",
        "Authorization": f"Basic {token}",
        "User-Agent": "SJ SwitchSave/0.1.01",
    }


def _aerofoil_url(config: Config, path: str) -> str:
    if not config.aerofoil_url:
        raise RuntimeError("AeroFoil URL is not configured")
    return urllib.parse.urljoin(config.aerofoil_url.rstrip("/") + "/", path.lstrip("/"))


def _aerofoil_api(config: Config, path: str) -> dict[str, Any]:
    request = urllib.request.Request(
        _aerofoil_url(config, path), headers=_aerofoil_headers(config), method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", "replace")
        raise RuntimeError(
            f"AeroFoil API GET {path} failed: HTTP {exc.code}: {detail}"
        ) from exc
    if len(raw) > 8 * 1024 * 1024:
        raise RuntimeError("AeroFoil save list response is too large")
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict):
        raise RuntimeError("AeroFoil returned an invalid JSON response")
    return result


def _aerofoil_download(config: Config, path: str, target: Path) -> None:
    request = urllib.request.Request(
        _aerofoil_url(config, path), headers=_aerofoil_headers(config), method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response, target.open("xb") as output:
            while chunk := response.read(HASH_CHUNK):
                output.write(chunk)
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", "replace")
        raise RuntimeError(
            f"AeroFoil save download failed: HTTP {exc.code}: {detail}"
        ) from exc


def _aerofoil_upload(
    config: Config, title_id: str, archive: Path, note: str
) -> dict[str, Any]:
    url = urllib.parse.urlsplit(
        _aerofoil_url(config, f"/api/saves/upload/{title_id}")
    )
    boundary = "----SJSwitchSave" + secrets.token_hex(12)
    note_bytes = note.encode("utf-8")
    prefix = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="note"\r\n\r\n'
    ).encode("ascii") + note_bytes + (
        f"\r\n--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{title_id}.zip"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode("ascii")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    connection_class = (
        http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_class(url.hostname, url.port, timeout=120)
    request_path = urllib.parse.urlunsplit(("", "", url.path, url.query, ""))
    headers = _aerofoil_headers(config)
    headers.update(
        {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(prefix) + archive.stat().st_size + len(suffix)),
        }
    )
    try:
        connection.putrequest("POST", request_path)
        for key, value in headers.items():
            connection.putheader(key, value)
        connection.endheaders()
        connection.send(prefix)
        with archive.open("rb") as source:
            while chunk := source.read(HASH_CHUNK):
                connection.send(chunk)
        connection.send(suffix)
        response = connection.getresponse()
        raw = response.read(8 * 1024 * 1024 + 1)
        if response.status < 200 or response.status >= 300:
            detail = raw[:2048].decode("utf-8", "replace")
            raise RuntimeError(
                f"AeroFoil save upload failed: HTTP {response.status}: {detail}"
            )
    finally:
        connection.close()
    if len(raw) > 8 * 1024 * 1024:
        raise RuntimeError("AeroFoil upload response is too large")
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict) or not result.get("success"):
        raise RuntimeError("AeroFoil rejected the save upload")
    return result


def _api(config: Config, method: str, path: str, *, payload: Any = None) -> Any:
    if not config.romm_url or not config.romm_token:
        raise RuntimeError("RomM API token is not configured")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {config.romm_token}", "User-Agent": "SJ SwitchSave/0.1.01"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(config.romm_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", "replace")
        raise RuntimeError(f"RomM API {method} {path} failed: HTTP {exc.code}: {detail}") from exc
    return json.loads(raw) if raw else None


def _download(config: Config, path: str, target: Path) -> str:
    request = urllib.request.Request(
        config.romm_url + path,
        headers={"Authorization": f"Bearer {config.romm_token}", "User-Agent": "SJ SwitchSave/0.1.01"},
    )
    digest = hashlib.md5()
    with urllib.request.urlopen(request, timeout=120) as response, target.open("xb") as output:
        while chunk := response.read(HASH_CHUNK):
            digest.update(chunk)
            output.write(chunk)
    return digest.hexdigest()


def _multipart_upload(config: Config, path: str, file_path: Path, file_name: str) -> dict[str, Any]:
    boundary = "----SJ SwitchSave" + secrets.token_hex(12)
    prefix = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"saveFile\"; filename=\"{file_name}\"\r\n"
        "Content-Type: application/zip\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    body = prefix + file_path.read_bytes() + suffix
    request = urllib.request.Request(
        config.romm_url + path,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {config.romm_token}",
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "User-Agent": "SJ SwitchSave/0.1.01",
        },
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read())


def _rom_mapping(config: Config) -> tuple[dict[str, int], dict[int, str]]:
    query = urllib.parse.urlencode([("platform_ids", value) for value in (config.romm_platform_ids or (2,))] + [("limit", 10000)])
    result = _api(config, "GET", f"/api/roms?{query}")
    items = result.get("items", result) if isinstance(result, dict) else result
    title_to_rom: dict[str, int] = {}
    for item in items or []:
        text = " ".join(str(item.get(key) or "") for key in ("fs_name", "name", "path", "file_name"))
        match = TITLE_ID_RE.search(text)
        if match:
            title_to_rom.setdefault(match.group(0).upper(), int(item["id"]))
    return title_to_rom, {rom_id: title_id for title_id, rom_id in title_to_rom.items()}


def _device_id(config: Config) -> str:
    connection = _connect(config)
    try:
        row = connection.execute("SELECT value FROM service_state WHERE key='romm_device_id'").fetchone()
        if row:
            return row["value"]
    finally:
        connection.close()
    response = _api(
        config,
        "POST",
        "/api/devices",
        payload={"name": config.romm_device_name, "platform": "switch", "client": "sj-switchsave", "client_version": "0.1.01", "sync_mode": "api", "allow_existing": True},
    )
    device_id = response["device_id"]
    connection = _connect(config)
    try:
        with connection:
            connection.execute("INSERT OR REPLACE INTO service_state(key,value,updated_at) VALUES ('romm_device_id',?,?)", (device_id, utc_now()))
    finally:
        connection.close()
    return device_id


def _build_head_zip(config: Config, row: sqlite3.Row, target: Path) -> str:
    data_root = config.mounts["common_switch"] / row["common_relative_path"] / "data"
    title_id = row["title_id"]
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for path in sorted(data_root.rglob("*"), key=lambda item: item.relative_to(data_root).as_posix()):
            if path.is_symlink():
                raise ValueError("Common revision contains a symlink")
            relative = f"{title_id}/{path.relative_to(data_root).as_posix()}"
            if path.is_dir():
                archive.writestr(relative.rstrip("/") + "/", b"")
            elif path.is_file():
                archive.write(path, relative)
    digest = hashlib.md5()
    with target.open("rb") as source:
        while chunk := source.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _build_raw_head_zip(config: Config, row: sqlite3.Row, target: Path) -> None:
    """Build the raw save-root ZIP expected by CyberFoil/AeroFoil."""
    data_root = config.mounts["common_switch"] / row["common_relative_path"] / "data"
    content_hash, _, _, _ = content_tree_hash(data_root)
    if content_hash != row["content_hash"]:
        raise ValueError("Common revision payload hash mismatch")
    with zipfile.ZipFile(
        target, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True
    ) as archive:
        for path in sorted(
            data_root.rglob("*"),
            key=lambda item: item.relative_to(data_root).as_posix(),
        ):
            if path.is_symlink():
                raise ValueError("Common revision contains a symlink")
            relative = path.relative_to(data_root).as_posix()
            if path.is_dir():
                archive.writestr(relative.rstrip("/") + "/", b"")
            elif path.is_file():
                archive.write(path, relative)


def _common_heads(config: Config) -> list[sqlite3.Row]:
    connection = _connect(config)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute("SELECT * FROM revisions ORDER BY ingested_at DESC").fetchall()
    finally:
        connection.close()
    heads: list[sqlite3.Row] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row["title_id"], row["profile_id"])
        if key in seen:
            continue
        head = _head_revision(config, *key)
        if head:
            heads.append(head)
        seen.add(key)
    return heads


def _romm_emulator_name(
    profile_id: str, default_profile_id: str = DEFAULT_PROFILE_ID
) -> str:
    return "SJ SwitchSave" if profile_id == default_profile_id else f"SJ SwitchSave ({profile_id})"


def _romm_slot(profile_id: str, default_profile_id: str = DEFAULT_PROFILE_ID) -> str:
    return "autosave" if profile_id == default_profile_id else f"autosave-{profile_id}"


def _sync_aerofoil(config: Config, counts: dict[str, int]) -> None:
    if not config.aerofoil_url:
        return
    ensure_sync_schema(config)
    response = _aerofoil_api(config, "/api/saves/list")
    saves = response.get("saves", [])
    if not isinstance(saves, list):
        raise RuntimeError("AeroFoil save list is not an array")
    valid: list[tuple[int, str, str, str]] = []
    for item in saves:
        if not isinstance(item, dict):
            continue
        title_id = str(item.get("title_id") or item.get("titleId") or "").upper()
        save_id = str(item.get("save_id") or item.get("saveId") or "")
        if not TITLE_ID_RE.fullmatch(title_id) or not re.fullmatch(
            r"[A-Za-z0-9._-]{1,96}", save_id
        ):
            continue
        created_at = str(item.get("created_at") or item.get("createdAt") or "")
        try:
            created_ts = int(item.get("created_ts") or item.get("createdTs") or 0)
        except (TypeError, ValueError):
            created_ts = 0
        if not created_at and created_ts > 0:
            created_at = dt.datetime.fromtimestamp(
                created_ts, dt.timezone.utc
            ).isoformat()
        valid.append((created_ts, title_id, save_id, created_at or utc_now()))

    temp_root = Path(
        tempfile.mkdtemp(prefix="sj-switchsave-aerofoil-sync-", dir=config.mounts["state"])
    )
    try:
        for _, title_id, save_id, created_at in sorted(valid):
            connection = _connect(config)
            try:
                existing = connection.execute(
                    "SELECT 1 FROM aerofoil_links WHERE profile_id=? AND title_id=? AND save_id=?",
                    (config.aerofoil_profile_id, title_id, save_id),
                ).fetchone()
            finally:
                connection.close()
            if existing:
                continue
            archive = temp_root / f"download-{title_id}-{save_id}.zip"
            _aerofoil_download(
                config,
                f"/api/saves/download/{title_id}/{urllib.parse.quote(save_id)}.zip",
                archive,
            )
            result = _extract_save_zip(
                config,
                archive,
                title_id,
                config.aerofoil_profile_id,
                created_at,
                source_kind="aerofoil",
            )
            outcome = _promote_if_newer(config, result)
            connection = _connect(config)
            try:
                with connection:
                    connection.execute(
                        "INSERT INTO aerofoil_links(profile_id,title_id,save_id,revision_id,content_hash,server_created_at,observed_at) VALUES (?,?,?,?,?,?,?)",
                        (
                            config.aerofoil_profile_id,
                            title_id,
                            save_id,
                            result["revision_id"],
                            result["content_hash"],
                            created_at,
                            utc_now(),
                        ),
                    )
            finally:
                connection.close()
            counts["downloads"] += 1
            counts["revisions_ingested"] += 0 if result["deduplicated"] else 1
            counts["conflicts"] += 1 if outcome == "conflict" else 0
            archive.unlink(missing_ok=True)

        for head in _common_heads(config):
            if head["profile_id"] != config.aerofoil_profile_id:
                continue
            connection = _connect(config)
            try:
                represented = connection.execute(
                    "SELECT 1 FROM aerofoil_links WHERE profile_id=? AND title_id=? AND revision_id=?",
                    (
                        config.aerofoil_profile_id,
                        head["title_id"],
                        head["revision_id"],
                    ),
                ).fetchone()
            finally:
                connection.close()
            if represented:
                continue
            archive = temp_root / f"upload-{head['title_id']}-{head['revision_id']}.zip"
            _build_raw_head_zip(config, head, archive)
            uploaded = _aerofoil_upload(
                config,
                head["title_id"],
                archive,
                f"SJ SwitchSave {head['revision_id']}",
            )
            save_id = str(uploaded.get("save_id") or uploaded.get("saveId") or "")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", save_id):
                raise RuntimeError("AeroFoil upload response omitted a valid save_id")
            created_at = str(
                uploaded.get("created_at") or uploaded.get("createdAt") or utc_now()
            )
            connection = _connect(config)
            try:
                with connection:
                    connection.execute(
                        "INSERT INTO aerofoil_links(profile_id,title_id,save_id,revision_id,content_hash,server_created_at,observed_at) VALUES (?,?,?,?,?,?,?)",
                        (
                            config.aerofoil_profile_id,
                            head["title_id"],
                            save_id,
                            head["revision_id"],
                            head["content_hash"],
                            created_at,
                            utc_now(),
                        ),
                    )
            finally:
                connection.close()
            counts["uploads"] += 1
            archive.unlink(missing_ok=True)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def _sync_romm(config: Config, profile_id: str, counts: dict[str, int]) -> None:
    if not config.romm_url or not config.romm_token:
        return
    title_to_rom, rom_to_title = _rom_mapping(config)
    device_id = _device_id(config)
    default_profile_id = get_settings(config)["default_profile_id"]
    client_saves: list[dict[str, Any]] = []
    temp_files: dict[int, tuple[Path, sqlite3.Row, str]] = {}
    temp_root = Path(tempfile.mkdtemp(prefix="sj-switchsave-sync-", dir=config.mounts["state"]))
    try:
        connection = _connect(config)
        try:
            for head in _common_heads(config):
                rom_id = title_to_rom.get(head["title_id"])
                if rom_id is None or head["profile_id"] != profile_id:
                    continue
                link = connection.execute("SELECT * FROM romm_links WHERE platform='switch' AND title_id=? AND profile_id=?", (head["title_id"], profile_id)).fetchone()
                archive = temp_root / f"{rom_id}.zip"
                content_hash = _build_head_zip(config, head, archive)
                if link and link["revision_id"] == head["revision_id"] and link["server_content_hash"]:
                    content_hash = link["server_content_hash"]
                temp_files[rom_id] = (archive, head, content_hash)
                emulator_name = _romm_emulator_name(profile_id, default_profile_id)
                client_saves.append({
                    "rom_id": rom_id,
                    "file_name": f"SJ SwitchSave [{head['title_id']}].zip",
                    "slot": _romm_slot(profile_id, default_profile_id),
                    "emulator": emulator_name,
                    "content_hash": content_hash,
                    "updated_at": head["source_time"] or head["ingested_at"],
                    "file_size_bytes": archive.stat().st_size,
                })
        finally:
            connection.close()
        negotiation = _api(config, "POST", "/api/sync/negotiate", payload={"device_id": device_id, "saves": client_saves})
        session_id = negotiation["session_id"]
        completed = failed = 0
        for operation in negotiation["operations"]:
            rom_id = int(operation["rom_id"])
            title_id = rom_to_title.get(rom_id)
            if not title_id:
                continue
            action = operation["action"]
            try:
                if action == "download":
                    save_id = int(operation["save_id"])
                    target = temp_root / f"server-{save_id}.zip"
                    server_hash = _download(config, f"/api/saves/{save_id}/content?{urllib.parse.urlencode({'device_id': device_id, 'session_id': session_id})}", target)
                    result = _extract_romm_zip(config, target, title_id, profile_id, operation.get("server_updated_at") or utc_now())
                    outcome = _promote_if_newer(config, result)
                    connection = _connect(config)
                    try:
                        with connection:
                            connection.execute(
                                "INSERT INTO romm_links(platform,title_id,profile_id,rom_id,slot,save_id,revision_id,server_content_hash,server_updated_at,observed_at) VALUES ('switch',?,?,?,?,?,?,?,?,?) ON CONFLICT(platform,title_id,profile_id) DO UPDATE SET rom_id=excluded.rom_id,slot=excluded.slot,save_id=excluded.save_id,revision_id=excluded.revision_id,server_content_hash=excluded.server_content_hash,server_updated_at=excluded.server_updated_at,observed_at=excluded.observed_at",
                                (title_id, profile_id, rom_id, _romm_slot(profile_id, default_profile_id), save_id, result["revision_id"], operation.get("server_content_hash") or server_hash, operation.get("server_updated_at"), utc_now()),
                            )
                    finally:
                        connection.close()
                    if outcome == "conflict":
                        counts["conflicts"] += 1
                    counts["downloads"] += 1
                    counts["revisions_ingested"] += 0 if result["deduplicated"] else 1
                elif action == "upload":
                    archive, head, _ = temp_files[rom_id]
                    query = urllib.parse.urlencode({"rom_id": rom_id, "emulator": _romm_emulator_name(profile_id, default_profile_id), "slot": _romm_slot(profile_id, default_profile_id), "device_id": device_id, "session_id": session_id, "overwrite": "true", "autocleanup": "true"})
                    saved = _multipart_upload(config, f"/api/saves?{query}", archive, f"SJ SwitchSave [{title_id}].zip")
                    connection = _connect(config)
                    try:
                        with connection:
                            connection.execute(
                                "INSERT INTO romm_links(platform,title_id,profile_id,rom_id,slot,save_id,revision_id,server_content_hash,server_updated_at,observed_at) VALUES ('switch',?,?,?,?,?,?,?,?,?) ON CONFLICT(platform,title_id,profile_id) DO UPDATE SET rom_id=excluded.rom_id,slot=excluded.slot,save_id=excluded.save_id,revision_id=excluded.revision_id,server_content_hash=excluded.server_content_hash,server_updated_at=excluded.server_updated_at,observed_at=excluded.observed_at",
                                (title_id, profile_id, rom_id, _romm_slot(profile_id, default_profile_id), saved["id"], head["revision_id"], saved.get("content_hash"), saved.get("updated_at"), utc_now()),
                            )
                    finally:
                        connection.close()
                    counts["uploads"] += 1
                elif action == "conflict":
                    head = temp_files.get(rom_id, (None, None, None))[1]
                    _record_conflict(config, title_id, profile_id, head["revision_id"] if head else None, None, f"RomM: {operation.get('reason', 'conflict')}")
                    counts["conflicts"] += 1
                else:
                    counts["no_ops"] += 1
                completed += 1
            except (OSError, ValueError, RuntimeError, KeyError, zipfile.BadZipFile, urllib.error.URLError):
                failed += 1
                counts["failures"] += 1
        _api(config, "POST", f"/api/sync/sessions/{session_id}/complete", payload={"operations_completed": completed, "operations_failed": failed})
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def promote_jksv_golden(config: Config, backup_paths: list[Path]) -> dict[str, Any]:
    """One-shot baseline import: explicitly selected JKSV backups win this run only."""
    ensure_sync_schema(config)
    settings = get_settings(config)
    selected: dict[tuple[str, str], dict[str, Any]] = {}
    failures: list[dict[str, str]] = []
    for candidate in backup_paths:
        try:
            profile_id = resolve_jksv_profile(
                config, candidate, settings["default_profile_id"]
            )
            result = import_jksv_backup(config, candidate, profile_id)
            select_head(config, result["title_id"], profile_id, result["revision_id"])
            selected[(result["title_id"], profile_id)] = result
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
            failures.append({"path": str(candidate), "error": str(exc)})

    uploaded: list[dict[str, Any]] = []
    waiting: list[dict[str, str]] = []
    if selected and config.romm_url and config.romm_token:
        title_to_rom, _ = _rom_mapping(config)
        device_id = _device_id(config)
        temp_root = Path(
            tempfile.mkdtemp(prefix="sj-switchsave-golden-", dir=config.mounts["state"])
        )
        try:
            for (title_id, profile_id), result in selected.items():
                rom_id = title_to_rom.get(title_id)
                if rom_id is None:
                    waiting.append({"title_id": title_id, "profile_id": profile_id})
                    continue
                try:
                    head = _head_revision(config, title_id, profile_id)
                    if head is None:
                        raise ValueError("selected Common head is missing")
                    archive = temp_root / f"{title_id}-{profile_id}.zip"
                    _build_head_zip(config, head, archive)
                    query = urllib.parse.urlencode(
                        {
                            "rom_id": rom_id,
                            "emulator": _romm_emulator_name(profile_id, settings["default_profile_id"]),
                            "slot": _romm_slot(profile_id, settings["default_profile_id"]),
                            "device_id": device_id,
                            "overwrite": "true",
                            "autocleanup": "true",
                        }
                    )
                    saved = _multipart_upload(
                        config,
                        f"/api/saves?{query}",
                        archive,
                        f"SJ SwitchSave [{title_id}].zip",
                    )
                    connection = _connect(config)
                    try:
                        with connection:
                            connection.execute(
                                "INSERT INTO romm_links(platform,title_id,profile_id,rom_id,slot,save_id,revision_id,server_content_hash,server_updated_at,observed_at) VALUES ('switch',?,?,?,?,?,?,?,?,?) ON CONFLICT(platform,title_id,profile_id) DO UPDATE SET rom_id=excluded.rom_id,slot=excluded.slot,save_id=excluded.save_id,revision_id=excluded.revision_id,server_content_hash=excluded.server_content_hash,server_updated_at=excluded.server_updated_at,observed_at=excluded.observed_at",
                                (
                                    title_id,
                                    profile_id,
                                    rom_id,
                                    _romm_slot(profile_id, settings["default_profile_id"]),
                                    saved["id"],
                                    result["revision_id"],
                                    saved.get("content_hash"),
                                    saved.get("updated_at"),
                                    utc_now(),
                                ),
                            )
                    finally:
                        connection.close()
                    uploaded.append(
                        {
                            "title_id": title_id,
                            "profile_id": profile_id,
                            "rom_id": rom_id,
                            "save_id": saved["id"],
                        }
                    )
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    KeyError,
                    urllib.error.URLError,
                ) as exc:
                    failures.append(
                        {
                            "path": str(result.get("title_id", title_id)),
                            "error": str(exc),
                        }
                    )
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
    else:
        waiting.extend(
            {"title_id": title_id, "profile_id": profile_id}
            for title_id, profile_id in selected
        )

    publish_counts = {"failures": 0}
    for profile_id in sorted({profile_id for _, profile_id in selected}):
        _publish_file_channels(config, profile_id, publish_counts)
    return {
        "mode": "one_time_golden",
        "selected": [
            {
                "title_id": title_id,
                "profile_id": profile_id,
                "revision_id": result["revision_id"],
            }
            for (title_id, profile_id), result in selected.items()
        ],
        "uploaded": uploaded,
        "waiting_for_romm": waiting,
        "publish_failures": publish_counts["failures"],
        "failures": failures,
    }


def _scan_files(config: Config, profile_id: str, counts: dict[str, int]) -> None:
    for candidate in _discover_jksv(config.mounts["jksv"]):
        counts["files_seen"] += 1
        if not _observe_stable(config, "jksv", candidate):
            continue
        try:
            resolved_profile = resolve_jksv_profile(config, candidate, profile_id)
            result = import_jksv_backup(config, candidate, resolved_profile)
            outcome = _promote_if_newer(config, result)
            counts["revisions_ingested"] += 0 if result["deduplicated"] else 1
            counts["conflicts"] += 1 if outcome == "conflict" else 0
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
            counts["failures"] += 1
    for title_id, endpoint_profile, candidate in _discover_emulator(config.mounts["emulator"]):
        counts["files_seen"] += 1
        if not _observe_stable(config, "emulator", candidate):
            continue
        try:
            result = _import_payload_directory(config, candidate, title_id, profile_id, source_kind="emulator", source_mount_id="emulator", source_time=None)
            outcome = _promote_if_newer(config, result)
            counts["revisions_ingested"] += 0 if result["deduplicated"] else 1
            counts["conflicts"] += 1 if outcome == "conflict" else 0
            connection = _connect(config)
            try:
                with connection:
                    connection.execute("INSERT OR IGNORE INTO profile_bindings(platform,profile_id,endpoint,endpoint_user_id) VALUES ('switch',?,'emulator',?)", (profile_id, endpoint_profile))
            finally:
                connection.close()
        except (OSError, ValueError, RuntimeError):
            counts["failures"] += 1


def _publish_file_channels(config: Config, profile_id: str, counts: dict[str, int]) -> None:
    """Publish heads only to endpoints whose real identity/layout was observed."""
    connection = _connect(config)
    connection.row_factory = sqlite3.Row
    try:
        for head in _common_heads(config):
            if head["profile_id"] != profile_id:
                continue
            title_id = head["title_id"]
            template = connection.execute(
                "SELECT 1 FROM metadata_templates WHERE platform='switch' AND title_id=? AND profile_id=?",
                (title_id, profile_id),
            ).fetchone()
            if template:
                output_name = f"SJ-SwitchSave-latest-{head['revision_id']}.zip"
                observed = connection.execute(
                    "SELECT relative_path FROM replicas WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint='jksv'",
                    (title_id, profile_id),
                ).fetchone()
                parent = Path(title_id)
                if observed and observed["relative_path"]:
                    relative = Path(observed["relative_path"])
                    if not relative.is_absolute() and ".." not in relative.parts and relative.parent != Path("."):
                        parent = relative.parent
                target = config.mounts["jksv"] / parent / output_name
                if not target.exists():
                    try:
                        export_jksv_zip(config, title_id, profile_id, output_name, head["revision_id"])
                    except (OSError, ValueError, RuntimeError):
                        counts["failures"] += 1
            replica = connection.execute(
                "SELECT relative_path,revision_id FROM replicas WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint='emulator'",
                (title_id, profile_id),
            ).fetchone()
            if not replica or replica["revision_id"] == head["revision_id"]:
                continue
            emulator_root = config.mounts["emulator"].resolve()
            target = (emulator_root / replica["relative_path"]).resolve()
            if target != emulator_root and emulator_root not in target.parents:
                counts["failures"] += 1
                continue
            source = config.mounts["common_switch"] / head["common_relative_path"] / "data"
            stage = target.parent / f".sj-switchsave-publish-{secrets.token_hex(6)}"
            backup = target.parent / f".sj-switchsave-previous-{secrets.token_hex(6)}"
            try:
                shutil.copytree(source, stage, copy_function=shutil.copy2)
                if target.exists():
                    os.replace(target, backup)
                os.replace(stage, target)
                shutil.rmtree(backup, ignore_errors=True)
                with connection:
                    connection.execute(
                        "UPDATE replicas SET revision_id=?,state='published',observed_at=? WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint='emulator'",
                        (head["revision_id"], utc_now(), title_id, profile_id),
                    )
            except OSError:
                counts["failures"] += 1
                if not target.exists() and backup.exists():
                    os.replace(backup, target)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
    finally:
        connection.close()


def run_sync(config: Config, trigger_kind: str = "manual") -> dict[str, Any]:
    ensure_sync_schema(config)
    settings = get_settings(config)
    counts = {key: 0 for key in ("files_seen", "revisions_ingested", "downloads", "uploads", "no_ops", "conflicts", "failures")}
    connection = _connect(config)
    try:
        with connection:
            cursor = connection.execute("INSERT INTO sync_runs(trigger_kind,started_at,status) VALUES (?,?,'running')", (trigger_kind, utc_now()))
            run_id = cursor.lastrowid
    finally:
        connection.close()
    error: str | None = None
    try:
        _scan_files(config, settings["default_profile_id"], counts)
        _sync_aerofoil(config, counts)
        profiles = sorted({row["profile_id"] for row in _common_heads(config)})
        for profile_id in profiles:
            _sync_romm(config, profile_id, counts)
            _publish_file_channels(config, profile_id, counts)
        status = "complete" if counts["failures"] == 0 else "partial"
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError, urllib.error.URLError, zipfile.BadZipFile) as exc:
        counts["failures"] += 1
        status = "failed"
        error = str(exc)[:1000]
    connection = _connect(config)
    try:
        with connection:
            connection.execute(
                "UPDATE sync_runs SET completed_at=?,status=?,files_seen=?,revisions_ingested=?,downloads=?,uploads=?,no_ops=?,conflicts=?,failures=?,error=? WHERE id=?",
                (utc_now(), status, counts["files_seen"], counts["revisions_ingested"], counts["downloads"], counts["uploads"], counts["no_ops"], counts["conflicts"], counts["failures"], error, run_id),
            )
    finally:
        connection.close()
    return {"id": run_id, "status": status, **counts, "error": error}
