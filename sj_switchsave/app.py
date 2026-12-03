#!/usr/bin/env python3
"""SJ SwitchSave management, file access and synchronization worker."""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as dt
import errno
import hmac
import html
import json
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import ExitStack, closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any

from . import __version__


TITLE_ID_RE = re.compile(r"(?i)\b0100[0-9a-f]{12}\b")
PROFILE_UUID_RE = re.compile(
    r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
MOUNT_ORDER = ("common_switch", "jksv", "emulator", "state")
MOUNT_LABELS = {
    "common_switch": "Common save store",
    "jksv": "JKSV workspace",
    "emulator": "Emulator workspace",
    "state": "Application state",
}
DEFAULT_ROOTS = {
    "common_switch": "/mnt/saves/common/switch",
    "jksv": "/mnt/saves/jksv",
    "emulator": "/mnt/saves/emulator",
    "state": "/data",
}
SWITCH_EXPORT_SETTLE_SECONDS = 2.0
MAX_WALK_ENTRIES = 20_000
MAX_ROMM_RESPONSE = 8 * 1024 * 1024
DEFAULT_WEB_UPLOAD_MAX_BYTES = 256 * 1024 * 1024


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _read_secret(env_name: str, file_env_name: str) -> tuple[str | None, str]:
    value = os.environ.get(env_name)
    file_name = os.environ.get(file_env_name)
    if value and file_name:
        raise ValueError(f"configure only one of {env_name} or {file_env_name}")
    if value:
        return value, "environment"
    if file_name:
        try:
            return Path(file_name).read_text(encoding="utf-8").strip(), "secret_file"
        except OSError as exc:
            raise ValueError(f"unable to read secret reference {file_env_name}") from exc
    return None, "missing"


@dataclasses.dataclass(frozen=True)
class Config:
    mounts: dict[str, Path]
    romm_url: str | None
    romm_token: str | None
    romm_token_reference: str
    web_username: str
    web_password: str | None
    web_password_reference: str
    min_free_bytes: int = 1024 * 1024 * 1024
    romm_platform_ids: tuple[int, ...] = ()
    sync_enabled_default: bool = True
    file_interval_seconds_default: int = 60
    default_profile_id: str = "switch-default"
    romm_device_name: str = "SJ SwitchSave"
    aerofoil_url: str | None = None
    aerofoil_username: str | None = None
    aerofoil_password: str | None = None
    aerofoil_password_reference: str = "missing"
    aerofoil_profile_id: str = "switch-default"
    peanuts_native_bindings: tuple[tuple[str, str], ...] = ()
    jksv_enabled: bool = True
    eden_enabled: bool = True
    romm_enabled: bool = True
    aerofoil_enabled: bool = True
    sync_paused: bool = False
    nxsync_device_ids: tuple[str, ...] = ("SWITCH-OLED",)
    web_upload_max_bytes: int = DEFAULT_WEB_UPLOAD_MAX_BYTES

    @classmethod
    def from_env(cls) -> "Config":
        mounts = {
            mount_id: Path(
                os.environ.get(
                    f"SJ_SWITCHSAVE_{mount_id.upper()}_ROOT", DEFAULT_ROOTS[mount_id]
                )
            )
            for mount_id in MOUNT_ORDER
        }
        if switch_exports_root := os.environ.get("SJ_SWITCHSAVE_SWITCH_EXPORTS_ROOT"):
            mounts["switch_exports"] = Path(switch_exports_root)
        if peanuts_root := os.environ.get("SJ_SWITCHSAVE_PEANUTS_NATIVE_ROOT"):
            mounts["peanuts_native"] = Path(peanuts_root)
        peanuts_bindings = {}
        if bindings := os.environ.get("SJ_SWITCHSAVE_PEANUTS_NATIVE_BINDINGS"):
            from .store import _validate_identity

            if "peanuts_native" not in mounts:
                raise ValueError("Peanuts Native bindings require SJ_SWITCHSAVE_PEANUTS_NATIVE_ROOT")
            for binding in bindings.split(","):
                title, separator, profile = binding.strip().partition(":")
                if not separator:
                    raise ValueError("Peanuts Native bindings must use TITLE:profile")
                title, profile = _validate_identity(title, profile)
                if title in peanuts_bindings:
                    raise ValueError(f"duplicate Peanuts Native title binding: {title}")
                peanuts_bindings[title] = profile
        if nxsync_root := os.environ.get("SJ_SWITCHSAVE_NXSYNC_ROOT"):
            mounts["nxsync"] = Path(nxsync_root)
        relative_mounts = [mount_id for mount_id, root in mounts.items() if not root.is_absolute()]
        if relative_mounts:
            raise ValueError(f"mount roots must be absolute: {', '.join(relative_mounts)}")
        flags = {}
        for flag in ("jksv", "eden", "romm", "aerofoil"):
            key = f"SJ_SWITCHSAVE_{flag.upper()}_ENABLED"
            value = (os.environ.get(key) or "true").lower()
            if value not in {"1", "0", "true", "false", "yes", "no"}:
                raise ValueError(f"{key} must be true or false")
            flags[f"{flag}_enabled"] = value in {"1", "true", "yes"}
        romm_token, romm_ref = (
            _read_secret("ROMM_API_TOKEN", "ROMM_API_TOKEN_FILE")
            if flags["romm_enabled"] else (None, "missing")
        )
        aerofoil_password, aerofoil_password_ref = (
            _read_secret("AEROFOIL_PASSWORD", "AEROFOIL_PASSWORD_FILE")
            if flags["aerofoil_enabled"] else (None, "missing")
        )
        password, password_ref = _read_secret(
            "SJ_SWITCHSAVE_WEB_PASSWORD", "SJ_SWITCHSAVE_WEB_PASSWORD_FILE"
        )
        romm_url = (os.environ.get("ROMM_URL") or None) if flags["romm_enabled"] else None
        if romm_url:
            parsed = urllib.parse.urlsplit(romm_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("ROMM_URL must be an http(s) URL")
            if parsed.username or parsed.password:
                raise ValueError("ROMM_URL must not contain credentials")
            romm_url = romm_url.rstrip("/")
        aerofoil_url = (os.environ.get("AEROFOIL_URL") or None) if flags["aerofoil_enabled"] else None
        if aerofoil_url:
            parsed = urllib.parse.urlsplit(aerofoil_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("AEROFOIL_URL must be an http(s) URL")
            if parsed.username or parsed.password:
                raise ValueError("AEROFOIL_URL must not contain credentials")
            aerofoil_url = aerofoil_url.rstrip("/")
        try:
            min_free = int(os.environ.get("SJ_SWITCHSAVE_MIN_FREE_BYTES", 1024**3))
        except ValueError as exc:
            raise ValueError("SJ_SWITCHSAVE_MIN_FREE_BYTES must be an integer") from exc
        try:
            platform_ids = tuple(
                int(value.strip())
                for value in (os.environ.get("ROMM_PLATFORM_IDS", "") if flags["romm_enabled"] else "").split(",")
                if value.strip()
            )
        except ValueError as exc:
            raise ValueError("ROMM_PLATFORM_IDS must be comma-separated integers") from exc
        sync_enabled_text = os.environ.get("SJ_SWITCHSAVE_SYNC_ENABLED", "true").lower()
        if sync_enabled_text not in {"1", "0", "true", "false", "yes", "no"}:
            raise ValueError("SJ_SWITCHSAVE_SYNC_ENABLED must be true or false")
        try:
            file_interval = int(os.environ.get("SJ_SWITCHSAVE_FILE_INTERVAL_SECONDS", "60"))
        except ValueError as exc:
            raise ValueError("SJ_SWITCHSAVE_FILE_INTERVAL_SECONDS must be an integer") from exc
        default_profile_id = os.environ.get(
            "SJ_SWITCHSAVE_DEFAULT_PROFILE_ID", "switch-default"
        )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", default_profile_id):
            raise ValueError("SJ_SWITCHSAVE_DEFAULT_PROFILE_ID has an invalid format")
        aerofoil_username = (os.environ.get("AEROFOIL_USERNAME") or None) if flags["aerofoil_enabled"] else None
        aerofoil_profile_id = os.environ.get(
            "AEROFOIL_PROFILE_ID", default_profile_id
        )
        if flags["aerofoil_enabled"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", aerofoil_profile_id):
            raise ValueError("AEROFOIL_PROFILE_ID has an invalid format")
        configured_aerofoil = (aerofoil_url, aerofoil_username, aerofoil_password)
        if any(configured_aerofoil) and not all(configured_aerofoil):
            raise ValueError(
                "AEROFOIL_URL, AEROFOIL_USERNAME, and an AeroFoil password source must be configured together"
            )
        paused = os.environ.get("SJ_SWITCHSAVE_SYNC_PAUSED", "false").lower()
        if paused not in {"1", "0", "true", "false", "yes", "no"}:
            raise ValueError("SJ_SWITCHSAVE_SYNC_PAUSED must be true or false")
        devices = tuple(value.strip() for value in (os.environ.get("SJ_SWITCHSAVE_NXSYNC_DEVICE_IDS") or "SWITCH-OLED").split(",") if value.strip())
        if not devices or len(set(devices)) != len(devices) or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) or value == "GAMEVAULTOPS"
            for value in devices
        ):
            raise ValueError("SJ_SWITCHSAVE_NXSYNC_DEVICE_IDS must contain unique safe console device IDs")
        try:
            upload_max = int(os.environ.get("SJ_SWITCHSAVE_WEB_UPLOAD_MAX_BYTES", DEFAULT_WEB_UPLOAD_MAX_BYTES))
            if upload_max < 1:
                raise ValueError
        except ValueError as exc:
            raise ValueError("SJ_SWITCHSAVE_WEB_UPLOAD_MAX_BYTES must be a positive integer") from exc
        return cls(
            sync_paused=paused in {"1", "true", "yes"},
            nxsync_device_ids=devices,
            web_upload_max_bytes=upload_max,
            peanuts_native_bindings=tuple(peanuts_bindings.items()),
            **flags,
            mounts=mounts,
            romm_url=romm_url,
            romm_token=romm_token,
            romm_token_reference=romm_ref,
            web_username=os.environ.get("SJ_SWITCHSAVE_WEB_USERNAME", "admin"),
            web_password=password,
            web_password_reference=password_ref,
            min_free_bytes=max(0, min_free),
            romm_platform_ids=platform_ids,
            sync_enabled_default=sync_enabled_text in {"1", "true", "yes"},
            file_interval_seconds_default=min(86_400, max(15, file_interval)),
            default_profile_id=default_profile_id,
            romm_device_name=os.environ.get("SJ_SWITCHSAVE_ROMM_DEVICE_NAME", "SJ SwitchSave"),
            aerofoil_url=aerofoil_url,
            aerofoil_username=aerofoil_username,
            aerofoil_password=aerofoil_password,
            aerofoil_password_reference=aerofoil_password_ref,
            aerofoil_profile_id=aerofoil_profile_id,
        )


def _relative_ref(mount_id: str, root: Path, path: Path) -> dict[str, str]:
    return {"mount_id": mount_id, "relative_path": path.relative_to(root).as_posix()}


def _mount_snapshot(mount_id: str, root: Path, min_free_bytes: int) -> dict[str, Any]:
    observed_at = utc_now()
    item: dict[str, Any] = {
        "mount_id": mount_id,
        "label": MOUNT_LABELS[mount_id],
        "resolved_root": str(root.resolve(strict=False)),
        "observed_at": observed_at,
        "exists": root.exists(),
        "is_directory": root.is_dir(),
        "readable": False,
        "future_write": "unconfirmed",
        "free_bytes": None,
        "free_percent": None,
        "mount_flags": [],
        "overlap_with": [],
        "status": "missing",
        "consequence": "The path does not exist; dependent features are disabled.",
    }
    if not root.is_dir():
        return item
    item["readable"] = os.access(root, os.R_OK | os.X_OK)
    writable_evidence = os.access(root, os.W_OK | os.X_OK)
    try:
        statvfs = os.statvfs(root)
        if hasattr(os, "ST_RDONLY") and statvfs.f_flag & os.ST_RDONLY:
            item["mount_flags"].append("read_only")
            writable_evidence = False
    except OSError:
        item["mount_flags"].append("stat_unavailable")
    try:
        usage = shutil.disk_usage(root)
        item["free_bytes"] = usage.free
        item["free_percent"] = round((usage.free / usage.total) * 100, 1) if usage.total else 0
    except OSError:
        pass
    item["future_write"] = "available" if writable_evidence else "disabled"
    if not item["readable"]:
        item["status"] = "incomplete"
        item["consequence"] = "The directory is not readable; dependent features are disabled."
    elif not writable_evidence:
        item["status"] = "read_only"
        item["consequence"] = "The directory is read-only; writes are disabled, but inventory remains available."
    elif item["free_bytes"] is not None and item["free_bytes"] < min_free_bytes:
        item["status"] = "low_space"
        item["future_write"] = "disabled"
        item["consequence"] = "Free space is below the configured threshold; writes are disabled."
    else:
        item["status"] = "available"
        item["consequence"] = "The directory is readable and writable."
    return item


def _apply_overlap_checks(mounts: list[dict[str, Any]]) -> None:
    for left_index, left in enumerate(mounts):
        left_path = Path(left["resolved_root"])
        for right in mounts[left_index + 1 :]:
            right_path = Path(right["resolved_root"])
            try:
                overlaps = left_path == right_path or left_path in right_path.parents or right_path in left_path.parents
            except RuntimeError:
                overlaps = False
            if not overlaps:
                continue
            left["overlap_with"].append(right["mount_id"])
            right["overlap_with"].append(left["mount_id"])
    for item in mounts:
        if item["overlap_with"]:
            item["status"] = "path_conflict"
            item["future_write"] = "disabled"
            item["consequence"] = "This logical mount overlaps another mount; writes are disabled."


def _walk_limited(root: Path):
    count = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not Path(current, d).is_symlink())
        for name in sorted(files):
            count += 1
            if count > MAX_WALK_ENTRIES:
                return
            path = Path(current, name)
            if not path.is_symlink():
                yield path


def inspect_jksv(root: Path) -> dict[str, Any]:
    observed_at = utc_now()
    result: dict[str, Any] = {
        "endpoint": "jksv",
        "observed_at": observed_at,
        "status": "unavailable",
        "confidence": "unavailable",
        "application_id_layout": "not_observed",
        "application_id_directories": [],
        "current_backup_count": 0,
        "legacy_backup_count": 0,
        "stable_metadata_sample_count": 0,
        "remote_delivery": "not_observed",
    }
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        return result
    try:
        app_dirs = [
            path
            for path in root.iterdir()
            if not path.is_symlink() and path.is_dir() and TITLE_ID_RE.fullmatch(path.name)
        ]
    except OSError:
        result["confidence"] = "unavailable"
        return result
    result["application_id_directories"] = [
        _relative_ref("jksv", root, path) for path in sorted(app_dirs)
    ]
    result["application_id_layout"] = "observed" if app_dirs else "not_observed"
    for path in _walk_limited(root):
        if path.suffix.lower() == ".zip":
            result["current_backup_count"] += 1
            try:
                with zipfile.ZipFile(path) as archive:
                    if any(Path(name).name == ".nx_save_meta.bin" for name in archive.namelist()):
                        result["stable_metadata_sample_count"] += 1
            except (OSError, zipfile.BadZipFile):
                continue
    for app_dir in app_dirs:
        result["legacy_backup_count"] += sum(1 for child in app_dir.iterdir() if child.is_dir())
    result["status"] = "complete" if app_dirs else "incomplete"
    result["confidence"] = "confirmed" if app_dirs else "missing"
    return result


def inspect_eden(root: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "endpoint": "eden",
        "observed_at": utc_now(),
        "status": "unavailable",
        "confidence": "unavailable",
        "platform_evidence": sys.platform,
        "process_evidence": "not_observed",
        "layouts": [],
        "profile_ids": [],
        "remote_delivery": "not_observed",
    }
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        return result
    profiles: set[str] = set()
    legacy_root = root / "user" / "save" / "0000000000000000"
    account_root = root / "user" / "save" / "account"
    device_root = root / "user" / "save" / "device"
    if legacy_root.is_dir():
        result["layouts"].append("legacy")
        profiles.update(
            p.name
            for p in legacy_root.iterdir()
            if not p.is_symlink() and p.is_dir() and PROFILE_UUID_RE.fullmatch(p.name)
        )
    if account_root.is_dir():
        result["layouts"].append("account")
        profiles.update(
            p.name
            for p in account_root.iterdir()
            if not p.is_symlink() and p.is_dir() and PROFILE_UUID_RE.fullmatch(p.name)
        )
    if device_root.is_dir():
        result["layouts"].append("device")
    result["profile_ids"] = sorted(profiles)
    if not result["layouts"]:
        result["status"] = "incomplete"
        result["confidence"] = "missing"
    elif len(result["layouts"]) > 1:
        result["status"] = "incomplete"
        result["confidence"] = "ambiguous"
    else:
        result["status"] = "complete"
        result["confidence"] = "confirmed"
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def inspect_romm(config: Config) -> dict[str, Any]:
    result: dict[str, Any] = {
        "endpoint": "romm",
        "observed_at": utc_now(),
        "status": "unavailable",
        "confidence": "unavailable",
        "api_readable": False,
        "title_id_mapping_count": 0,
        "title_ids": [],
        "title_names": {},
        "api_version": None,
        "credential_reference": config.romm_token_reference,
        "sync_confirmation": "not_executed",
    }
    if not config.romm_url:
        result["confidence"] = "missing"
        return result
    headers = {"Accept": "application/json", "User-Agent": f"SJ SwitchSave/{__version__}"}
    if config.romm_token:
        headers["Authorization"] = f"Bearer {config.romm_token}"
    query: dict[str, str] = {
        "limit": "10000",
        "with_files": "false",
        "with_char_index": "false",
        "with_filter_values": "false",
        "with_rom_id_index": "false",
    }
    if config.romm_platform_ids:
        query["platform_ids"] = ",".join(str(value) for value in config.romm_platform_ids)
    url = f"{config.romm_url}/api/roms?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        handlers: list[Any] = [_NoRedirect()]
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=8) as response:
            payload = response.read(MAX_ROMM_RESPONSE + 1)
            if len(payload) > MAX_ROMM_RESPONSE:
                raise ValueError("response_too_large")
            data = json.loads(payload)
            items = data.get("items", []) if isinstance(data, dict) else []
            title_ids = set()
            title_names: dict[str, str] = {}
            for rom in items:
                if not isinstance(rom, dict):
                    continue
                candidate = " ".join(str(rom.get(key) or "") for key in ("fs_name", "full_path", "name"))
                match = TITLE_ID_RE.search(candidate)
                if match:
                    title_id = match.group(0).upper()
                    title_ids.add(title_id)
                    display_name = str(rom.get("name") or "").strip()
                    if display_name:
                        title_names.setdefault(title_id, display_name)
            result.update(
                status="complete",
                confidence="confirmed",
                api_readable=True,
                title_id_mapping_count=len(title_ids),
                title_ids=sorted(title_ids),
                title_names=title_names,
                api_version=response.headers.get("X-RomM-Version"),
            )
    except urllib.error.HTTPError as exc:
        result["error"] = f"http_{exc.code}"
    except (urllib.error.URLError, TimeoutError):
        result["error"] = "connection_failed"
    except (json.JSONDecodeError, ValueError):
        result["error"] = "invalid_response"
    return result


def inspect_aerofoil(config: Config) -> dict[str, Any]:
    result: dict[str, Any] = {
        "endpoint": "aerofoil",
        "observed_at": utc_now(),
        "status": "unavailable",
        "confidence": "unavailable",
        "api_readable": False,
        "save_count": 0,
        "title_count": 0,
        "profile_id": config.aerofoil_profile_id,
        "credential_reference": config.aerofoil_password_reference,
    }
    if not config.aerofoil_url:
        result["confidence"] = "missing"
        return result
    credentials = base64.b64encode(
        f"{config.aerofoil_username}:{config.aerofoil_password}".encode("utf-8")
    ).decode("ascii")
    request = urllib.request.Request(
        f"{config.aerofoil_url}/api/saves/list",
        headers={
            "Accept": "application/json",
            "Authorization": f"Basic {credentials}",
            "User-Agent": f"SJ SwitchSave/{__version__}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = response.read(MAX_ROMM_RESPONSE + 1)
            if len(payload) > MAX_ROMM_RESPONSE:
                raise ValueError("response_too_large")
            data = json.loads(payload)
        saves = data.get("saves", []) if isinstance(data, dict) else []
        title_ids = {
            str(item.get("title_id") or item.get("titleId") or "").upper()
            for item in saves
            if isinstance(item, dict)
        }
        title_ids = {value for value in title_ids if TITLE_ID_RE.fullmatch(value)}
        result.update(
            status="complete",
            confidence="confirmed",
            api_readable=True,
            save_count=len(saves),
            title_count=len(title_ids),
        )
    except urllib.error.HTTPError as exc:
        result["error"] = f"http_{exc.code}"
    except (urllib.error.URLError, TimeoutError):
        result["error"] = "connection_failed"
    except (json.JSONDecodeError, ValueError):
        result["error"] = "invalid_response"
    return result


def build_inventory(config: Config) -> dict[str, Any]:
    observed_at = utc_now()
    mounts = [
        _mount_snapshot(mount_id, config.mounts[mount_id], config.min_free_bytes)
        for mount_id in MOUNT_ORDER
    ]
    _apply_overlap_checks(mounts)
    endpoints = [
        inspect_aerofoil(config),
        inspect_jksv(config.mounts["jksv"]),
        inspect_eden(config.mounts["emulator"]),
        inspect_romm(config),
    ]
    healthy_mounts = sum(item["status"] == "available" for item in mounts)
    mount_faults = len(mounts) - healthy_mounts
    endpoints_scanned = sum(item["status"] in {"complete", "incomplete"} for item in endpoints)
    uncertain = sum(item["confidence"] != "confirmed" for item in endpoints)
    status = "confirmed" if mount_faults == 0 and uncertain == 0 else "attention"
    return {
        "schema_version": 1,
        "service_version": __version__,
        "mode": "read_only_inventory",
        "observed_at": observed_at,
        "status": status,
        "summary": {
            "healthy_mounts": healthy_mounts,
            "mount_faults": mount_faults,
            "endpoints_scanned": endpoints_scanned,
            "uncertain_endpoints": uncertain,
        },
        "mounts": mounts,
        "endpoints": endpoints,
        "safety_boundary": [
            "no_save_upload_or_publish",
            "no_source_overwrite_rename_or_delete",
            "no_endpoint_configuration_changes",
            "no_write_probe_files",
            "no_plaintext_credentials_in_snapshot",
        ],
    }


def _database_path(config: Config) -> Path:
    return config.mounts["state"] / "sj-switchsave.sqlite3"


def save_inventory(config: Config, inventory: dict[str, Any]) -> None:
    state_root = config.mounts["state"]
    if not state_root.is_dir():
        raise RuntimeError("state mount is missing or not a directory")
    database = _database_path(config)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS inventory_snapshots ("
            "id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, payload_json TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO inventory_snapshots(observed_at, payload_json) VALUES (?, ?)",
            (inventory["observed_at"], json.dumps(inventory, ensure_ascii=False, sort_keys=True)),
        )
        connection.execute(
            "DELETE FROM inventory_snapshots WHERE id NOT IN "
            "(SELECT id FROM inventory_snapshots ORDER BY id DESC LIMIT 50)"
        )
        connection.commit()


def load_latest_inventory(config: Config) -> dict[str, Any] | None:
    database = _database_path(config)
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_snapshots'"
        ).fetchone():
            return None
        row = connection.execute(
            "SELECT payload_json FROM inventory_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return json.loads(row[0]) if row else None


def _format_bytes(value: int | None) -> str:
    if value is None:
        return "Unavailable"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    number = float(value)
    for unit in units:
        if number < 1024 or unit == units[-1]:
            return f"{number:.1f} {unit}"
        number /= 1024
    return str(value)


def _status_text(status: str) -> str:
    return {
        "available": "Available",
        "missing": "Missing",
        "read_only": "Read-only",
        "low_space": "Low disk space",
        "path_conflict": "Path conflict",
        "incomplete": "Incomplete",
        "complete": "Inventory complete",
        "unavailable": "Unavailable",
    }.get(status, "Not inventoried")


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "Unavailable"
    days, seconds = divmod(max(0, seconds), 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _grouped_status_counts(
    connection: sqlite3.Connection, table: str, column: str
) -> dict[str, int] | None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return None
    try:
        return {
            str(row[0]): int(row[1])
            for row in connection.execute(
                f'SELECT "{column}", COUNT(*) FROM "{table}" GROUP BY "{column}"'
            )
        }
    except sqlite3.DatabaseError:
        return None


def build_service_status(
    config: Config,
    inventory: dict[str, Any] | None,
    games: list[dict[str, Any]],
    server: "InventoryServer | None" = None,
) -> dict[str, Any]:
    from .sync import sync_status

    database = config.mounts["state"] / "sj-switchsave.sqlite3"
    database_status: dict[str, Any] = {
        "status": "not_created",
        "logical_path": {"mount_id": "state", "relative_path": "sj-switchsave.sqlite3"},
        "size_bytes": None,
        "quick_check": None,
    }
    revision_count = 0
    pending = failed = conflicts = paused = None
    if database.is_file():
        database_status["size_bytes"] = database.stat().st_size
        try:
            with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
                database_status["quick_check"] = connection.execute("PRAGMA quick_check").fetchone()[0]
                database_status["status"] = (
                    "healthy" if database_status["quick_check"] == "ok" else "fault"
                )
                if database_status["status"] == "healthy":
                    pending = failed = conflicts = 0
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='revisions'"
                ).fetchone():
                    revision_count = connection.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
                replica_states = _grouped_status_counts(connection, "replicas", "state")
                if replica_states is not None:
                    pending = sum(replica_states.get(key, 0) for key in ("pending", "waiting"))
                    failed = sum(replica_states.get(key, 0) for key in ("failed", "missing"))
                jobs = _grouped_status_counts(connection, "sync_jobs", "status")
                if jobs is not None:
                    pending = (pending or 0) + sum(
                        jobs.get(key, 0) for key in ("pending", "waiting", "retry")
                    )
                    failed = (failed or 0) + jobs.get("failed", 0)
                    paused = jobs.get("paused", 0)
                conflict_rows = _grouped_status_counts(connection, "conflicts", "status")
                if conflict_rows is not None:
                    conflicts = sum(
                        count
                        for status, count in conflict_rows.items()
                        if status not in {"resolved", "dismissed"}
                    )
        except (OSError, sqlite3.DatabaseError):
            database_status["status"] = "fault"
            database_status["quick_check"] = "unavailable"
    quarantine = config.mounts["common_switch"] / "quarantine"
    try:
        quarantine_count = (
            sum(1 for _ in quarantine.iterdir())
            if quarantine.is_dir() and os.access(quarantine, os.R_OK)
            else 0
        )
    except OSError:
        quarantine_count = 0
    scan = {
        "status": "idle",
        "started_at": None,
        "completed_at": inventory.get("observed_at") if inventory else None,
        "result": inventory.get("status") if inventory else "never_run",
    }
    if server is not None:
        scan.update(
            status=server.last_scan_status,
            started_at=server.last_scan_started_at,
            completed_at=server.last_scan_completed_at or scan["completed_at"],
            result=server.last_scan_result or scan["result"],
        )
    romm = next(
        (
            endpoint
            for endpoint in (inventory or {}).get("endpoints", [])
            if endpoint.get("endpoint") == "romm"
        ),
        None,
    )
    romm_inventory_available = bool(romm and romm.get("api_readable"))
    romm_title_ids = set(romm.get("title_ids", [])) if romm_inventory_available else set()
    romm_titles = romm.get("title_names", {}) if romm_inventory_available else {}
    waiting_for_romm = [
        {
            "title_id": game["title_id"],
            "profile_id": game["profile_id"],
            "head_revision_id": game["head_revision_id"],
            "state": "waiting_for_romm",
            "reason": "RomM does not contain a game with this Title ID; the central save is safely retained.",
        }
        for game in games
        if romm_inventory_available and game["title_id"] not in romm_title_ids
    ]
    if romm_inventory_available:
        pending = (pending or 0) + len(waiting_for_romm)
    synchronization = sync_status(config)
    latest_run = synchronization["last_run"]
    worker_status = "running" if server and server.sync_lock.locked() else (
        "enabled" if synchronization["settings"]["sync_enabled"] else "disabled"
    )
    return {
        "service": {
            "status": "running",
            "version": __version__,
            "started_at": server.started_at if server else None,
            "uptime_seconds": int(time.monotonic() - server.started_monotonic)
            if server
            else None,
        },
        "database": database_status,
        "scan": scan,
        "worker": {
            "status": worker_status,
            "description": (
                f"AeroFoil, RomM, and file channels are checked every {synchronization['settings']['file_interval_seconds']} seconds."
            ),
            "settings": synchronization["settings"],
            "last_run": latest_run,
        },
        "romm_buffer": {
            "status": "available" if romm_inventory_available else "inventory_unavailable",
            "waiting_count": len(waiting_for_romm) if romm_inventory_available else None,
            "items": waiting_for_romm,
            "description": "The Common Store buffers saves until RomM contains a matching game, then the next sync cycle clears the wait state.",
        },
        "romm_titles": romm_titles,
        "counts": {
            "games": len(games),
            "revisions": revision_count,
            "pending": pending,
            "failed": failed,
            "conflicts": conflicts,
            "quarantine": quarantine_count,
            "paused": paused,
        },
    }


def render_page(
    inventory: dict[str, Any] | None,
    csrf_token: str,
    games: list[dict[str, Any]] | None = None,
    monitor: dict[str, Any] | None = None,
) -> bytes:
    from .files import connection_endpoints, identity_path, render_endpoints

    games = games or []
    monitor = monitor or {
        "service": {"status": "running", "version": __version__, "started_at": None, "uptime_seconds": None},
        "database": {"status": "not_created", "logical_path": {"mount_id": "state", "relative_path": "sj-switchsave.sqlite3"}, "size_bytes": None},
        "scan": {"status": "idle", "started_at": None, "completed_at": None, "result": "never_run"},
        "worker": {"status": "disabled", "description": "Background synchronization has not started.", "settings": {"sync_enabled": False, "file_interval_seconds": 60}, "last_run": None},
        "counts": {"games": len(games), "revisions": 0, "pending": None, "failed": None, "conflicts": None, "quarantine": 0, "paused": None},
    }
    if inventory:
        summary = inventory["summary"]
        heading = "Environment inventory confirmed" if inventory["status"] == "confirmed" else "Environment needs attention"
        body = "Inventory completed successfully." if inventory["status"] == "confirmed" else "Writes remain disabled for affected mounts, and cached results are not marked as synchronized."
        observed = html.escape(inventory["observed_at"])
        mount_cards = "".join(
            f"""<article class=\"card\"><h3>{html.escape(item['label'])}</h3>
            <p class=\"badge\">{_status_text(item['status'])}</p>
            <dl><dt>Last observed</dt><dd>{html.escape(item['observed_at'])}</dd>
            <dt>Read access</dt><dd>{'Available' if item['readable'] else 'Disabled'}</dd>
            <dt>Write access</dt><dd>{'Available' if item['future_write'] == 'available' else 'Disabled'}</dd>
            <dt>Free space</dt><dd>{_format_bytes(item['free_bytes'])}{' · ' + str(item['free_percent']) + '%' if item['free_percent'] is not None else ''}</dd></dl>
            <p>{html.escape(item['consequence'])}</p>
            <details><summary>Technical details</summary><code>{html.escape(item['mount_id'])} · {html.escape(item['resolved_root'])}</code><p>Mount flags: {html.escape(', '.join(item['mount_flags']) or 'Not observed')}</p><p>Path conflicts: {html.escape(', '.join(item['overlap_with']) or 'None')}</p></details></article>"""
            for item in inventory["mounts"]
        )
        endpoint_cards = "".join(_render_endpoint(item, monitor.get("worker", {}).get("last_run")) for item in inventory["endpoints"])
        counts = f"""<div class=\"counts\"><span>Healthy mounts <strong>{summary['healthy_mounts']}</strong></span><span>Mount issues <strong>{summary['mount_faults']}</strong></span><span>Endpoints inventoried <strong>{summary['endpoints_scanned']}</strong></span><span>Uncertain endpoints <strong>{summary['uncertain_endpoints']}</strong></span></div>"""
    else:
        heading = "No environment inventory yet"
        body = "Run an inventory to inspect mounts and endpoints. The inventory itself does not modify saves or endpoint data."
        observed = "Never"
        mount_cards = "".join(
            f'<article class="card"><h3>{label}</h3><p class="badge">Not inventoried</p></article>'
            for label in MOUNT_LABELS.values()
        )
        endpoint_cards = "".join(
            f'<article class="card"><h3>{label}</h3><p class="badge">Not inventoried</p></article>'
            for label in ("AeroFoil", "JKSV", "Eden", "RomM")
        )
        counts = '<div class="counts"><span>Healthy mounts <strong>0</strong></span><span>Mount issues <strong>0</strong></span><span>Endpoints inventoried <strong>0</strong></span><span>Uncertain endpoints <strong>0</strong></span></div>'
    waiting_keys = {
        (item["title_id"], item["profile_id"])
        for item in monitor.get("romm_buffer", {}).get("items", [])
    }
    romm_inventory_available = monitor.get("romm_buffer", {}).get("status") == "available"
    def game_name(game: dict[str, Any]) -> str:
        mapped = monitor.get("romm_titles", {}).get(game["title_id"])
        if mapped:
            return str(mapped)
        relative = game.get("jksv", {}).get("relative_path") or ""
        parent = PurePosixPath(relative).parent.name if relative else ""
        return parent if parent and not TITLE_ID_RE.fullmatch(parent.upper()) else "Name unavailable"

    def aerofoil_status(game: dict[str, Any]) -> str:
        save_id = game.get("aerofoil", {}).get("save_id")
        return str(save_id) if save_id else "Not published"

    def emulator_status(game: dict[str, Any]) -> str:
        relative = game.get("emulator", {}).get("relative_path")
        return str(relative) if relative else "Not observed"

    def jksv_status(game: dict[str, Any]) -> str:
        relative = game.get("jksv", {}).get("relative_path")
        return str(relative) if relative else "Not observed"

    game_rows = "".join(
        f"""<tr><td><strong>{html.escape(game_name(game))}</strong><small>{html.escape(game['title_id'])} · {html.escape(game['profile_id'])}</small></td>
        <td>{html.escape(game['source_time'] or 'Unknown')}<small>{html.escape(game['source_time_kind'])}</small></td>
        <td><code>{html.escape(game['head_revision_id'] or 'Not selected')}</code><small><a href="{identity_path(game['title_id'], game['profile_id'])}">Revision history</a></small></td>
        <td>{html.escape(jksv_status(game))}<small>Primary Switch backup channel</small></td>
        <td>{html.escape(aerofoil_status(game))}<small>Available to CyberFoil after refresh</small></td>
        <td>{html.escape(emulator_status(game))}<small>Transported externally by Syncthing</small></td>
        <td>{'Waiting for this game to be added to RomM' if (game['title_id'], game['profile_id']) in waiting_keys else ('Matching RomM game found' if romm_inventory_available else 'RomM game inventory unavailable')}</td></tr>"""
        for game in games
    ) or '<tr><td colspan="7">No central saves yet. Upload a JKSV backup, upload through CyberFoil/AeroFoil, or synchronize an Eden save folder, then run a sync cycle.</td></tr>'
    game_list = f"""<section class=\"card table-card\"><div class=\"table-wrap\"><table><thead><tr><th>Game / profile</th><th>Latest source time</th><th>Central head</th><th>JKSV</th><th>AeroFoil</th><th>Eden</th><th>RomM</th></tr></thead><tbody>{game_rows}</tbody></table></div></section>"""
    service = monitor["service"]
    database = monitor["database"]
    scan = monitor["scan"]
    db_status = {"healthy": "Healthy", "not_created": "Not created", "fault": "Fault"}.get(database["status"], "Unknown")
    scan_status = {"idle": "Idle", "running": "Inventory running", "complete": "Inventory complete", "partial": "Inventory needs attention", "failed": "Inventory failed"}.get(scan["status"], "Never run")
    scan_result = {"confirmed": "Environment confirmed", "attention": "Needs attention", "never_run": "Never run", "failed": "Failed"}.get(scan["result"], str(scan["result"]))
    worker = monitor["worker"]
    worker_badge = {"running": "Synchronizing", "enabled": "Automatic sync enabled", "disabled": "Automatic sync disabled"}.get(worker["status"], worker["status"])
    refresh_meta = '<meta http-equiv="refresh" content="5">'
    last_sync = worker.get("last_run")
    last_sync_text = "Never" if not last_sync else f"{last_sync.get('status')} · {last_sync.get('completed_at') or last_sync.get('started_at')}"
    count_value = lambda value: "Unavailable" if value is None else str(value)
    service_cards = f"""<article class=\"card\"><h3>Service</h3><p class=\"badge\">Running</p><dl><dt>Version</dt><dd>{html.escape(service['version'])}</dd><dt>Started</dt><dd>{html.escape(service['started_at'] or 'Unavailable')}</dd><dt>Uptime</dt><dd>{_format_duration(service['uptime_seconds'])}</dd></dl></article>
    <article class=\"card\"><h3>SQLite</h3><p class=\"badge\">{db_status}</p><dl><dt>Location</dt><dd>state + sj-switchsave.sqlite3</dd><dt>Size</dt><dd>{_format_bytes(database['size_bytes'])}</dd></dl></article>
    <article class=\"card\"><h3>Inventory job</h3><p class=\"badge\">{scan_status}</p><dl><dt>Last completed</dt><dd>{html.escape(scan['completed_at'] or 'Never')}</dd><dt>Result</dt><dd>{html.escape(scan_result)}</dd></dl></article>
    <article class=\"card\"><h3>Background sync</h3><p class=\"badge\">{html.escape(worker_badge)}</p><p>{html.escape(worker['description'])}</p><dl><dt>Last run</dt><dd>{html.escape(last_sync_text)}</dd></dl></article>"""
    metrics = "".join(
        f"<span>{label} <strong>{count_value(monitor['counts'][key])}</strong></span>"
        for key, label in (("games", "Games"), ("revisions", "Revisions"), ("pending", "Pending"), ("failed", "Failed"), ("conflicts", "Conflicts"), ("quarantine", "Quarantined"), ("paused", "Paused"))
    )
    document = f"""<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">{refresh_meta}<title>SJ SwitchSave · Service monitor</title><style>
    :root{{--bg:#f5f7fa;--card:#fff;--text:#172033;--muted:#667085;--line:#d8dee9;--accent:#2563eb}}*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,sans-serif}}main{{max-width:1120px;margin:auto;padding:32px 24px 64px}}header{{display:flex;justify-content:space-between;gap:24px;align-items:flex-start}}h1{{font-size:32px;margin:0}}h2{{font-size:24px;margin:32px 0 16px}}h3{{font-size:18px;margin:0 0 8px}}.mode,.badge{{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:4px 8px;color:var(--muted)}}button{{min-height:44px;background:var(--accent);color:#fff;border:0;border-radius:8px;padding:0 18px;font-weight:600}}button:focus,summary:focus{{outline:2px solid var(--accent);outline-offset:2px}}.support{{font-size:14px;color:var(--muted);max-width:360px}}.summary,.card,.boundary{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px}}.counts,.metrics,.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:16px}}.metrics{{grid-template-columns:repeat(7,1fr);margin-top:16px}}.metrics span{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}}.grid.endpoints{{grid-template-columns:repeat(4,1fr)}}dt{{color:var(--muted);font-size:14px}}dd{{margin:0 0 8px;overflow-wrap:anywhere}}code{{overflow-wrap:anywhere}}.boundary li{{margin:8px 0}}.table-card{{padding:0;overflow:hidden}}.table-wrap{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;text-align:left}}th,td{{padding:14px 16px;border-bottom:1px solid var(--line);vertical-align:top}}th{{color:var(--muted);font-size:13px;background:#f8fafc;white-space:nowrap}}tbody tr:last-child td{{border-bottom:0}}td small{{display:block;color:var(--muted);margin-top:4px}}td code{{font-size:12px}}@media(max-width:768px){{header{{display:block}}header form{{margin-top:16px}}.counts,.metrics,.grid,.grid.endpoints{{grid-template-columns:1fr}}table{{min-width:820px}}}}
    </style></head><body><main><header><div><strong>SJ SwitchSave</strong><h1>Service monitor</h1><span class=\"mode\">Running · {__version__}</span><p>Environment observed at: {observed}</p><p class=\"support\">This page refreshes every 5 seconds.</p></div><div><form method=\"post\" action=\"/api/sync-now\"><input type=\"hidden\" name=\"csrf_token\" value=\"{html.escape(csrf_token)}\"><button type=\"submit\">Sync now</button></form><form method=\"post\" action=\"/api/rescan\" style=\"margin-top:8px\"><input type=\"hidden\" name=\"csrf_token\" value=\"{html.escape(csrf_token)}\"><button type=\"submit\">Run inventory</button></form></div></header>
    <h2>System status</h2><section class=\"grid\">{service_cards}</section><section class=\"metrics\">{metrics}</section>
    <h2>Sync settings</h2><section class=\"card\"><form method=\"post\" action=\"/api/settings\"><input type=\"hidden\" name=\"csrf_token\" value=\"{html.escape(csrf_token)}\"><label><input type=\"checkbox\" name=\"sync_enabled\" value=\"1\" {'checked' if worker['settings']['sync_enabled'] else ''}> Enable automatic sync</label><label style=\"margin-left:24px\">Sync interval (seconds) <input type=\"number\" name=\"file_interval_seconds\" min=\"15\" max=\"86400\" value=\"{worker['settings']['file_interval_seconds']}\"></label><button type=\"submit\" style=\"margin-left:16px\">Save settings</button><p class=\"support\">Each cycle reconciles the primary JKSV channel, AeroFoil and RomM APIs, and the Eden folder.</p></form></section>
    <h2>Environment and safety</h2>
    <section class=\"summary\" aria-live=\"polite\"><h2 tabindex=\"-1\">{heading}</h2><p>{body}</p>{counts}</section>
    <h2>Storage mounts</h2><section class=\"grid\">{mount_cards}</section>
    <h2>Endpoint inventory</h2><section class=\"grid endpoints\">{endpoint_cards}</section>
    <h2>Central saves</h2>{game_list}
    {render_endpoints(connection_endpoints())}
    <h2>Safety boundaries</h2><section class=\"boundary\"><ul><li>Central saves use immutable revisions; historical revisions are retained</li><li>Different content with similar timestamps becomes a conflict instead of being overwritten silently</li><li>Files must become stable before they are imported</li><li>The UI and database never display or store plaintext credentials</li></ul></section></main></body></html>"""
    return document.encode("utf-8")


def _render_endpoint(item: dict[str, Any], last_sync: dict[str, Any] | None = None) -> str:
    name = {"aerofoil": "AeroFoil", "jksv": "JKSV", "eden": "Eden", "romm": "RomM"}[item["endpoint"]]
    confidence = {"confirmed": "Confirmed", "ambiguous": "Ambiguous", "missing": "Missing", "unavailable": "Unavailable"}.get(item["confidence"], "Unconfirmed")
    if item["endpoint"] == "aerofoil":
        facts = f"API readable: {'Yes' if item['api_readable'] else 'No'}; save versions: {item['save_count']}; titles: {item['title_count']}; profile: {item['profile_id']}"
        boundary = "Switch delivery is handled by CyberFoil restore"
    elif item["endpoint"] == "jksv":
        facts = f"Application ID layout: {item['application_id_layout']}; current backups: {item['current_backup_count']}; legacy backups: {item['legacy_backup_count']}; metadata samples: {item['stable_metadata_sample_count']}"
        boundary = "Remote Switch delivery: not observed"
    elif item["endpoint"] == "eden":
        facts = f"Layouts: {', '.join(item['layouts']) or 'Not observed'}; profiles: {len(item['profile_ids'])}; platform evidence: {item['platform_evidence']}"
        boundary = "Remote emulator delivery: not observed"
    else:
        facts = f"RomM API readable: {'Yes' if item['api_readable'] else 'No'}; Title ID mappings: {item['title_id_mapping_count']}"
        if last_sync:
            boundary = f"API sync confirmation: {last_sync.get('status')} · {last_sync.get('completed_at') or last_sync.get('started_at')}"
        else:
            boundary = "API sync confirmation: never run"
    return f"""<article class=\"card\"><h3>{name}</h3><p class=\"badge\">{_status_text(item['status'])}</p><p>{html.escape(facts)}</p><p>Evidence confidence: {confidence}</p><p>Last observed: {html.escape(item['observed_at'])}</p><strong>{boundary}</strong></article>"""


class InventoryServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], config: Config):
        super().__init__(address, InventoryHandler)
        self.config = config
        self.csrf_token = secrets.token_urlsafe(32)
        self.started_at = utc_now()
        self.started_monotonic = time.monotonic()
        self.scan_lock = threading.Lock()
        self.sync_lock = threading.Lock()
        self.upload_lock = threading.Lock()
        self.sync_requests: queue.Queue[str] = queue.Queue(maxsize=1)
        self.sync_wakeup = threading.Event()
        self.sync_stop = threading.Event()
        self.sync_settings_changed = threading.Event()
        self.switch_export_changed = threading.Event()
        self.switch_export_watch = None
        self.peanuts_native_watch = None
        self.eden_watch = None
        self.sync_thread: threading.Thread | None = None
        self.last_scan_status = "idle"
        self.last_scan_started_at: str | None = None
        self.last_scan_completed_at: str | None = None
        self.last_scan_result: str | None = None

    def _run_sync_once(self, trigger_kind: str) -> bool:
        if not self.sync_lock.acquire(blocking=False):
            return False
        try:
            from .sync import run_sync

            run_sync(self.config, trigger_kind)
        finally:
            self.sync_lock.release()
        return True

    def request_sync(self, trigger_kind: str = "manual") -> bool:
        if self.config.sync_paused or self.sync_stop.is_set() or self.sync_lock.locked():
            return False
        try:
            self.sync_requests.put_nowait(trigger_kind)
        except queue.Full:
            return False
        self.sync_wakeup.set()
        return True

    def _notice_switch_export_change(self) -> None:
        self.switch_export_changed.set()
        self.sync_wakeup.set()

    def start_sync_worker(self) -> None:
        if self.config.sync_paused or self.sync_thread:
            return
        from .sync import ensure_sync_schema, get_settings

        ensure_sync_schema(self.config)
        if root := self.config.mounts.get("switch_exports"):
            try:
                from .switch_watch import watch_switch_exports

                self.switch_export_watch = watch_switch_exports(root, self._notice_switch_export_change)
                self._notice_switch_export_change()
            except (ImportError, OSError) as exc:
                print(json.dumps({"event": "switch_export_watch_unavailable", "error": str(exc)}),
                      file=sys.stderr)

        root = self.config.mounts.get("peanuts_native")
        if root and self.config.peanuts_native_bindings:
            try:
                from .switch_watch import watch_switch_exports

                self.peanuts_native_watch = watch_switch_exports(
                    root, self._notice_switch_export_change,
                    native_titles={title for title, _ in self.config.peanuts_native_bindings},
                )
                self._notice_switch_export_change()
            except (ImportError, OSError) as exc:
                print(json.dumps({"event": "peanuts_native_watch_unavailable", "error": str(exc)}),
                      file=sys.stderr)
        root = self.config.mounts.get("emulator")
        if self.config.eden_enabled and root and root.is_dir():
            try:
                from .switch_watch import watch_switch_exports

                self.eden_watch = watch_switch_exports(root, self._notice_switch_export_change, eden=True)
            except (ImportError, OSError) as exc:
                print(json.dumps({"event": "eden_watch_unavailable", "error": str(exc)}),
                      file=sys.stderr)

        def worker() -> None:
            first = True
            scheduled_at = time.monotonic()
            switch_at = float("inf")
            switch_checks = 0
            while not self.sync_stop.is_set():
                self.sync_wakeup.clear()
                settings = get_settings(self.config)
                now = time.monotonic()
                try:
                    requested = self.sync_requests.get_nowait()
                except queue.Empty:
                    requested = None
                if requested:
                    self._run_sync_once(requested)
                    continue
                if self.sync_settings_changed.is_set():
                    self.sync_settings_changed.clear()
                    scheduled_at = now
                if self.switch_export_changed.is_set():
                    self.switch_export_changed.clear()
                    switch_checks = 2
                    switch_at = now + SWITCH_EXPORT_SETTLE_SECONDS
                if now >= scheduled_at:
                    if settings["sync_enabled"]:
                        self._run_sync_once("startup" if first else "scheduled")
                    first = False
                    scheduled_at = time.monotonic() + settings["file_interval_seconds"]
                    continue
                if now >= switch_at:
                    if not settings["sync_enabled"]:
                        switch_checks = 0
                    elif self._run_sync_once("switch_export_event"):
                        switch_checks -= 1
                    switch_at = (time.monotonic() + SWITCH_EXPORT_SETTLE_SECONDS
                                 if switch_checks else float("inf"))
                    continue
                self.sync_wakeup.wait(min(scheduled_at, switch_at) - now)

        self.sync_thread = threading.Thread(target=worker, name="sj-switchsave-sync", daemon=True)
        self.sync_thread.start()

    def server_close(self) -> None:
        self.sync_stop.set()
        self.sync_wakeup.set()
        for watcher in (self.switch_export_watch, self.peanuts_native_watch, self.eden_watch):
            if watcher is not None:
                watcher.stop()
                watcher.join(timeout=5)
        if self.sync_thread and self.sync_thread is not threading.current_thread():
            self.sync_thread.join(timeout=30)
        super().server_close()


class InventoryHandler(BaseHTTPRequestHandler):
    server: InventoryServer

    def log_message(self, fmt: str, *args: Any) -> None:
        print(json.dumps({"event": "http", "message": fmt % args}, ensure_ascii=False))

    def _authenticated(self) -> bool:
        expected_password = self.server.config.web_password
        if not expected_password:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(username, self.server.config.web_username) and hmac.compare_digest(password, expected_password)

    def _security_headers(self, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")

    def _require_auth(self) -> bool:
        if self._authenticated():
            return True
        body = b"authentication required"
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="SJ SwitchSave", charset="UTF-8"')
        self._security_headers("text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_GET(self) -> None:
        from . import files

        if self.path == "/healthz":
            body = json.dumps({"status": "ok", "version": __version__}).encode()
            self.send_response(HTTPStatus.OK)
            self._security_headers("application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self._require_auth():
            return
        save_route = re.fullmatch(r"(/api)?/saves/([^/]+)/([^/]+)(?:/([^/]+)\.zip)?", self.path)
        if save_route:
            api, title, profile, revision = save_route.groups()
            self._serve_save(bool(api), title, profile, revision)
            return
        if self.path == "/api/endpoints":
            body = json.dumps({"items": files.connection_endpoints()}).encode()
            content_type = "application/json; charset=utf-8"
        elif self.path == "/saves/upload":
            from .upload import render_upload_page

            body = render_upload_page(self.server.config, self.server.csrf_token)
            content_type = "text/html; charset=utf-8"
        elif self.path == "/saves/upload.js":
            from .upload import UPLOAD_SCRIPT

            body = UPLOAD_SCRIPT
            content_type = "text/javascript; charset=utf-8"
        elif self.path == "/":
            from .store import list_games

            inventory = load_latest_inventory(self.server.config)
            games = list_games(self.server.config)
            body = render_page(
                inventory,
                self.server.csrf_token,
                games,
                build_service_status(self.server.config, inventory, games, self.server),
            )
            content_type = "text/html; charset=utf-8"
        elif self.path == "/api/inventory":
            body = json.dumps(load_latest_inventory(self.server.config), ensure_ascii=False).encode()
            content_type = "application/json; charset=utf-8"
        elif self.path == "/api/games":
            from .store import list_games

            body = json.dumps({"items": list_games(self.server.config)}, ensure_ascii=False).encode()
            content_type = "application/json; charset=utf-8"
        elif self.path == "/api/status":
            from .store import list_games

            inventory = load_latest_inventory(self.server.config)
            games = list_games(self.server.config)
            body = json.dumps(
                build_service_status(self.server.config, inventory, games, self.server),
                ensure_ascii=False,
            ).encode()
            content_type = "application/json; charset=utf-8"
        else:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self._security_headers(content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_save(self, api: bool, title: str, profile: str, revision: str | None) -> None:
        from . import files

        mounts = self.server.config.mounts
        title, profile = urllib.parse.unquote(title), urllib.parse.unquote(profile)
        if revision is None:
            try:
                history = files.revision_history(mounts["state"], mounts["common_switch"], title, profile)
            except ValueError:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if not history["revisions"]:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            payload = json.dumps(history).encode() if api else files.render_history(history)
            self.send_response(HTTPStatus.OK)
            self._security_headers("application/json" if api else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        with tempfile.TemporaryFile() as output:
            try:
                filename = files.write_revision_zip(mounts["state"], mounts["common_switch"], title, profile, revision, output)
            except (ValueError, FileNotFoundError):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                self.send_error(HTTPStatus.INSUFFICIENT_STORAGE)
                return
            self.send_response(HTTPStatus.OK)
            self._security_headers("application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(output.tell()))
            self.end_headers()
            output.seek(0)
            try:
                shutil.copyfileobj(output, self.wfile, 1024 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _serve_upload(self) -> None:
        from .upload import UploadError, receive_upload

        try:
            items = receive_upload(self)
            result = {"items": items}
            status = HTTPStatus.OK if all(item["deduplicated"] for item in items) else HTTPStatus.CREATED
        except UploadError as exc:
            result = {"error": str(exc)}
            status = exc.status
        payload = json.dumps(result).encode()
        self.send_response(status)
        self._security_headers("application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:
        if not self._require_auth():
            return
        if self.path == "/api/save-upload":
            self._serve_upload()
            return
        if self.path not in {"/api/rescan", "/api/sync-now", "/api/settings"}:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > 4096:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "strict"))
        supplied = form.get("csrf_token", [""])[0]
        if not hmac.compare_digest(supplied, self.server.csrf_token):
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.server.config.sync_paused:
            self.send_error(HTTPStatus.CONFLICT, "The service is paused")
            return
        if self.path == "/api/sync-now":
            if not self.server.request_sync("manual"):
                body = "Synchronization is already running.".encode("utf-8")
                self.send_response(HTTPStatus.CONFLICT)
                self._security_headers("text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self._security_headers("text/plain; charset=utf-8")
            self.end_headers()
            return
        if self.path == "/api/settings":
            from .sync import update_settings

            try:
                interval = int(form.get("file_interval_seconds", ["60"])[0])
                update_settings(
                    self.server.config,
                    sync_enabled=form.get("sync_enabled", [""])[0] == "1",
                    file_interval_seconds=interval,
                )
            except (ValueError, RuntimeError, OSError, sqlite3.DatabaseError):
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            self.server.sync_settings_changed.set()
            self.server.sync_wakeup.set()
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self._security_headers("text/plain; charset=utf-8")
            self.end_headers()
            return
        if not self.server.scan_lock.acquire(blocking=False):
            body = "An inventory is already running.".encode("utf-8")
            self.send_response(HTTPStatus.CONFLICT)
            self._security_headers("text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.server.last_scan_status = "running"
        self.server.last_scan_started_at = utc_now()
        try:
            inventory = build_inventory(self.server.config)
            save_inventory(self.server.config, inventory)
            self.server.last_scan_completed_at = inventory["observed_at"]
            self.server.last_scan_result = inventory["status"]
            self.server.last_scan_status = (
                "complete" if inventory["status"] == "confirmed" else "partial"
            )
        except (ValueError, RuntimeError, OSError, sqlite3.DatabaseError):
            self.server.last_scan_completed_at = utc_now()
            self.server.last_scan_result = "failed"
            self.server.last_scan_status = "failed"
            body = "Inventory failed; the previous result was kept unchanged.".encode("utf-8")
            self.send_response(HTTPStatus.INTERNAL_SERVER_ERROR)
            self._security_headers("text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        finally:
            self.server.scan_lock.release()
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/")
        self._security_headers("text/plain; charset=utf-8")
        self.end_headers()


def _inventory_command(config: Config, args: argparse.Namespace) -> int:
    inventory = build_inventory(config)
    if not args.no_store:
        save_inventory(config, inventory)
    print(json.dumps(inventory, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0 if inventory["status"] == "confirmed" else 2


def _serve_command(config: Config, args: argparse.Namespace) -> int:
    from .dav import JKSVDAV
    from .nxsync_dav import NXSyncDAV

    if not config.mounts["state"].is_dir():
        raise SystemExit("configured state mount is missing")
    cert = os.environ.get("SJ_SWITCHSAVE_WEB_TLS_CERT_FILE")
    key = os.environ.get("SJ_SWITCHSAVE_WEB_TLS_KEY_FILE")
    if bool(cert) != bool(key):
        raise ValueError("dashboard TLS requires both a certificate and a key")
    with ExitStack() as stack:
        for channel, listener in (
            ("jksv", JKSVDAV.from_environment(config.mounts.get("jksv"))),
            ("nxsync", NXSyncDAV.from_environment(config.mounts.get("nxsync"))),
        ):
            if listener is not None:
                stack.enter_context(listener)
                print(json.dumps({"event": "dav_listening", "channel": channel, "port": listener.port}))
        server = stack.enter_context(InventoryServer((args.host, args.port), config))
        if cert and key:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.start_sync_worker()
        print(json.dumps({"event": "listening", "host": args.host, "port": args.port, "mode": "synchronization"}))

        def terminate(_signal, _frame):
            raise KeyboardInterrupt

        if threading.current_thread() is threading.main_thread():
            stack.callback(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, terminate))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def _jksv_import_command(config: Config, args: argparse.Namespace) -> int:
    from .store import import_jksv_backup

    result = import_jksv_backup(config, args.backup_path, args.profile_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _jksv_export_command(config: Config, args: argparse.Namespace) -> int:
    from .store import export_jksv_zip

    result = export_jksv_zip(
        config, args.title_id, args.profile_id, args.output_name, args.revision_id
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _select_head_command(config: Config, args: argparse.Namespace) -> int:
    from .store import select_head

    select_head(config, args.title_id, args.profile_id, args.revision_id)
    print(json.dumps({"selected": args.revision_id}, ensure_ascii=False))
    return 0


def _list_games_command(config: Config, _args: argparse.Namespace) -> int:
    from .store import list_games

    print(json.dumps({"items": list_games(config)}, ensure_ascii=False, indent=2))
    return 0


def _jksv_golden_command(config: Config, args: argparse.Namespace) -> int:
    from .sync import promote_jksv_golden

    result = promote_jksv_golden(config, args.backup_paths)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not result["failures"] and not result["publish_failures"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sj-switchsave")
    parser.add_argument("--version", action="version", version=__version__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    inventory = subcommands.add_parser("inventory", help="run one read-only inventory")
    inventory.add_argument("--no-store", action="store_true", help="do not write even to the state database")
    inventory.add_argument("--pretty", action="store_true")
    inventory.set_defaults(handler=_inventory_command)
    serve = subcommands.add_parser("serve", help="serve the authenticated inventory page")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.set_defaults(handler=_serve_command)
    jksv_import = subcommands.add_parser(
        "jksv-import", help="import one current JKSV ZIP or directory into Common"
    )
    jksv_import.add_argument("backup_path", type=Path)
    jksv_import.add_argument("--profile-id", required=True)
    jksv_import.set_defaults(handler=_jksv_import_command)
    jksv_export = subcommands.add_parser("jksv-export", help="export a Common revision as a JKSV ZIP")
    jksv_export.add_argument("title_id")
    jksv_export.add_argument("--profile-id", required=True)
    jksv_export.add_argument("--revision-id", default="head")
    jksv_export.add_argument("--output-name", required=True)
    jksv_export.set_defaults(handler=_jksv_export_command)
    select = subcommands.add_parser("select-head", help="select an existing Common revision")
    select.add_argument("title_id")
    select.add_argument("revision_id")
    select.add_argument("--profile-id", required=True)
    select.set_defaults(handler=_select_head_command)
    games = subcommands.add_parser("list-games", help="show imported game/profile heads")
    games.set_defaults(handler=_list_games_command)
    golden = subcommands.add_parser(
        "jksv-golden",
        help="one time only: make selected JKSV backups the baseline, then resume newest-wins",
    )
    golden.add_argument("backup_paths", nargs="+", type=Path)
    golden.set_defaults(handler=_jksv_golden_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = Config.from_env()
        return args.handler(config, args)
    except (ValueError, RuntimeError, OSError, sqlite3.DatabaseError, zipfile.BadZipFile) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
