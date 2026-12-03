"""Immutable Common Store and JKSV ZIP roundtrip."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .app import Config, TITLE_ID_RE, utc_now


SAVE_META = struct.Struct("<IBQ16sQBBHQQIqqQB")
SAVE_META_MAGIC = 0x56534B4A
SAVE_META_REVISION = 1
ACCOUNT_SAVE_TYPE = 1
DEVICE_SAVE_TYPE = 3
SUPPORTED_SAVE_TYPES = {ACCOUNT_SAVE_TYPE, DEVICE_SAVE_TYPE}
PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REVISION_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{12}Z-[0-9a-f]{10}$")
HASH_CHUNK = 1024 * 1024
MAX_ZIP_FILES = 100_000
MAX_ZIP_BYTES = 16 * 1024 * 1024 * 1024


@dataclass(frozen=True)
class SaveMetadata:
    magic: int
    revision: int
    application_id: str
    account_uid: str
    system_save_id: int
    save_data_type: int
    save_data_rank: int
    save_data_index: int
    owner_id: int
    timestamp: int
    flags: int
    save_data_size: int
    journal_size: int
    commit_id: int
    save_data_space_id: int


def parse_save_metadata(raw: bytes) -> SaveMetadata:
    if len(raw) != SAVE_META.size:
        raise ValueError(f"invalid JKSV metadata size: expected {SAVE_META.size}, got {len(raw)}")
    values = SAVE_META.unpack(raw)
    metadata = SaveMetadata(
        magic=values[0],
        revision=values[1],
        application_id=f"{values[2]:016X}",
        account_uid=values[3].hex(),
        system_save_id=values[4],
        save_data_type=values[5],
        save_data_rank=values[6],
        save_data_index=values[7],
        owner_id=values[8],
        timestamp=values[9],
        flags=values[10],
        save_data_size=values[11],
        journal_size=values[12],
        commit_id=values[13],
        save_data_space_id=values[14],
    )
    if metadata.magic != SAVE_META_MAGIC:
        raise ValueError("invalid JKSV metadata magic")
    if metadata.revision != SAVE_META_REVISION:
        raise ValueError(f"unsupported JKSV metadata revision: {metadata.revision}")
    return metadata


def _validate_identity(title_id: str, profile_id: str) -> tuple[str, str]:
    title_id = title_id.upper()
    if not TITLE_ID_RE.fullmatch(title_id):
        raise ValueError("title_id must be a 16-character Switch Application ID starting with 0100")
    if not PROFILE_ID_RE.fullmatch(profile_id):
        raise ValueError("profile_id must use 1-64 letters, digits, dot, underscore, or hyphen")
    return title_id, profile_id


def _safe_member(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    if "\\" in name or "\x00" in name:
        raise ValueError(f"unsafe ZIP path: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"unsafe ZIP path: {name!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        raise ValueError(f"ZIP symlink is not allowed: {name!r}")
    return path


def inspect_jksv_zip(zip_path: Path, expected_title_id: str | None = None) -> tuple[SaveMetadata, bytes, list[tuple[zipfile.ZipInfo, PurePosixPath]]]:
    seen: set[str] = set()
    payload: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    metadata_raw: bytes | None = None
    total_bytes = 0
    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError("JKSV ZIP contains too many entries")
        for info in infos:
            path = _safe_member(info)
            normalized = path.as_posix().rstrip("/")
            if normalized in seen:
                raise ValueError(f"duplicate ZIP path: {normalized}")
            seen.add(normalized)
            total_bytes += info.file_size
            if total_bytes > MAX_ZIP_BYTES:
                raise ValueError("JKSV ZIP uncompressed size exceeds limit")
            if normalized == ".nx_save_meta.bin":
                if info.is_dir():
                    raise ValueError("JKSV metadata entry is a directory")
                metadata_raw = archive.read(info)
            else:
                payload.append((info, path))
    if metadata_raw is None:
        raise ValueError("current JKSV ZIP is missing .nx_save_meta.bin")
    metadata = parse_save_metadata(metadata_raw)
    if expected_title_id and metadata.application_id != expected_title_id.upper():
        raise ValueError("JKSV metadata Application ID does not match its parent directory")
    if metadata.save_data_type not in SUPPORTED_SAVE_TYPES:
        raise ValueError(
            f"unsupported save data type: {metadata.save_data_type}; "
            "0.1.01 accepts Account and Device saves"
        )
    if not any(not info.is_dir() for info, _ in payload):
        raise ValueError("JKSV ZIP payload is empty")
    return metadata, metadata_raw, payload


def inspect_jksv_directory(
    directory: Path, expected_title_id: str | None = None
) -> tuple[SaveMetadata, bytes, list[Path]]:
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("JKSV directory input must be a real directory")
    metadata_path = directory / ".nx_save_meta.bin"
    if not metadata_path.is_file() or metadata_path.is_symlink():
        raise ValueError("current JKSV directory is missing .nx_save_meta.bin")
    metadata_raw = metadata_path.read_bytes()
    metadata = parse_save_metadata(metadata_raw)
    if expected_title_id and metadata.application_id != expected_title_id.upper():
        raise ValueError("JKSV metadata Application ID does not match its parent directory")
    if metadata.save_data_type not in SUPPORTED_SAVE_TYPES:
        raise ValueError(
            f"unsupported save data type: {metadata.save_data_type}; "
            "0.1.01 accepts Account and Device saves"
        )
    payload: list[Path] = []
    total_bytes = 0
    for path in sorted(
        directory.rglob("*"), key=lambda item: item.relative_to(directory).as_posix()
    ):
        if path.is_symlink():
            raise ValueError("JKSV directory symlink is not allowed")
        relative = path.relative_to(directory)
        if relative.as_posix() == ".nx_save_meta.bin":
            continue
        if not path.is_dir() and not path.is_file():
            raise ValueError("JKSV directory contains a non-regular file")
        payload.append(relative)
        if len(payload) > MAX_ZIP_FILES:
            raise ValueError("JKSV directory contains too many entries")
        if path.is_file():
            total_bytes += path.stat().st_size
            if total_bytes > MAX_ZIP_BYTES:
                raise ValueError("JKSV directory size exceeds limit")
    if not any((directory / relative).is_file() for relative in payload):
        raise ValueError("JKSV directory payload is empty")
    return metadata, metadata_raw, payload


def tree_hash_domain(config: Config) -> str:
    database = config.mounts["state"] / "sj-switchsave.sqlite3"
    if not database.exists():
        return "sj-switchsave-tree-v1"
    connection = sqlite3.connect(database)
    try:
        try:
            row = connection.execute("SELECT value FROM service_state WHERE key='content_tree_hash_domain'").fetchone()
        except sqlite3.OperationalError:
            return "sj-switchsave-tree-v1"
        return row[0] if row else "sj-switchsave-tree-v1"
    finally:
        connection.close()


def content_tree_hash(data_root: Path, *, paths: list[Path] | None = None, domain: str = "sj-switchsave-tree-v1") -> tuple[str, int, int, str | None]:
    if domain not in {"sj-switchsave-tree-v1", "gamevaultops-tree-v1"}:
        raise ValueError("unknown content tree hash domain")
    digest = hashlib.sha256(domain.encode("ascii") + b"\0")
    file_count = 0
    size_bytes = 0
    latest_mtime: float | None = None
    for path in sorted(paths if paths is not None else data_root.rglob("*"), key=lambda item: item.relative_to(data_root).as_posix()):
        if path.is_symlink():
            raise ValueError("payload symlink is not allowed")
        relative = path.relative_to(data_root).as_posix().encode("utf-8")
        digest.update(struct.pack("<I", len(relative)))
        digest.update(relative)
        if path.is_dir():
            digest.update(b"D")
            continue
        if not path.is_file():
            raise ValueError("payload contains a non-regular file")
        digest.update(b"F")
        size = path.stat().st_size
        digest.update(struct.pack("<Q", size))
        with path.open("rb") as source:
            while chunk := source.read(HASH_CHUNK):
                digest.update(chunk)
        file_count += 1
        size_bytes += size
        mtime = path.stat().st_mtime
        latest_mtime = mtime if latest_mtime is None else max(latest_mtime, mtime)
    mtime_text = dt.datetime.fromtimestamp(latest_mtime, dt.timezone.utc).isoformat() if latest_mtime is not None else None
    return f"sha256:{digest.hexdigest()}", file_count, size_bytes, mtime_text


def _connect(config: Config) -> sqlite3.Connection:
    state_root = config.mounts["state"]
    if not state_root.is_dir():
        raise RuntimeError("state mount is missing or not a directory")
    connection = sqlite3.connect(state_root / "sj-switchsave.sqlite3")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS profile_bindings (
          platform TEXT NOT NULL, profile_id TEXT NOT NULL, endpoint TEXT NOT NULL,
          endpoint_user_id TEXT NOT NULL,
          PRIMARY KEY(platform, profile_id, endpoint),
          UNIQUE(platform, endpoint, endpoint_user_id)
        );
        CREATE TABLE IF NOT EXISTS revisions (
          revision_id TEXT PRIMARY KEY, platform TEXT NOT NULL, title_id TEXT NOT NULL,
          profile_id TEXT NOT NULL, content_hash TEXT NOT NULL, source_time TEXT,
          source_time_kind TEXT NOT NULL, ingested_at TEXT NOT NULL, source_kind TEXT NOT NULL,
          source_mount_id TEXT NOT NULL, source_relative_path TEXT NOT NULL,
          common_relative_path TEXT NOT NULL, file_count INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
          UNIQUE(platform, title_id, profile_id, content_hash)
        );
        CREATE TABLE IF NOT EXISTS metadata_templates (
          platform TEXT NOT NULL, title_id TEXT NOT NULL, profile_id TEXT NOT NULL,
          account_uid TEXT NOT NULL, common_relative_path TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY(platform, title_id, profile_id)
        );
        CREATE TABLE IF NOT EXISTS replicas (
          platform TEXT NOT NULL, title_id TEXT NOT NULL, profile_id TEXT NOT NULL,
          endpoint TEXT NOT NULL, revision_id TEXT NOT NULL, mount_id TEXT,
          relative_path TEXT, state TEXT NOT NULL, observed_at TEXT NOT NULL,
          PRIMARY KEY(platform, title_id, profile_id, endpoint)
        );
        """
    )
    return connection


def _require_safe_writes(config: Config, required: tuple[str, ...]) -> None:
    resolved = {mount_id: root.resolve() for mount_id, root in config.mounts.items()}
    for left_index, left_id in enumerate(resolved):
        for right_id in list(resolved)[left_index + 1 :]:
            left = resolved[left_id]
            right = resolved[right_id]
            if left == right or left in right.parents or right in left.parents:
                raise RuntimeError(f"logical mounts overlap: {left_id} and {right_id}")
    for mount_id in required:
        root = resolved[mount_id]
        if not root.is_dir() or not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise RuntimeError(f"required write mount is unavailable: {mount_id}")
        statvfs = os.statvfs(root)
        if hasattr(os, "ST_RDONLY") and statvfs.f_flag & os.ST_RDONLY:
            raise RuntimeError(f"required write mount is read-only: {mount_id}")
        if shutil.disk_usage(root).free < config.min_free_bytes:
            raise RuntimeError(f"required write mount has insufficient free space: {mount_id}")


def _source_time(metadata: SaveMetadata, fallback_mtime: str | None) -> tuple[str | None, str]:
    if metadata.timestamp:
        try:
            timestamp = dt.datetime.fromtimestamp(metadata.timestamp, dt.timezone.utc)
            if dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc) <= timestamp <= dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2):
                return timestamp.isoformat(), "jksv_save_timestamp"
        except (OverflowError, OSError, ValueError):
            pass
    return fallback_mtime, "payload_mtime"


def _revision_id() -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{secrets.token_hex(5)}"


def _find_manifest(common_root: Path, title_id: str, profile_id: str, content_hash: str) -> tuple[str, str] | None:
    revisions_root = common_root / title_id / profile_id / "revisions"
    if not revisions_root.is_dir():
        return None
    for manifest_path in revisions_root.glob("*/manifest.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest_path.parent.name.startswith("."):
            continue
        if manifest.get("content_hash") == content_hash:
            revision_root = manifest_path.parent
            return manifest["revision_id"], revision_root.relative_to(common_root).as_posix()
    return None


def _bind_profile(
    connection: sqlite3.Connection,
    profile_id: str,
    account_uid: str,
    *,
    persist: bool,
) -> None:
    existing = connection.execute(
        "SELECT endpoint_user_id FROM profile_bindings WHERE platform='switch' AND profile_id=? AND endpoint='jksv'",
        (profile_id,),
    ).fetchone()
    if existing and existing["endpoint_user_id"] != account_uid:
        raise ValueError("logical profile is already bound to a different Switch AccountUid")
    other = connection.execute(
        "SELECT profile_id FROM profile_bindings WHERE platform='switch' AND endpoint='jksv' AND endpoint_user_id=?",
        (account_uid,),
    ).fetchone()
    if other and other["profile_id"] != profile_id:
        raise ValueError("Switch AccountUid is already bound to a different logical profile")
    if persist:
        connection.execute(
            "INSERT OR IGNORE INTO profile_bindings(platform, profile_id, endpoint, endpoint_user_id) VALUES ('switch', ?, 'jksv', ?)",
            (profile_id, account_uid),
        )


def detached_jksv_metadata(common: Path, revision_relative: Path) -> Path:
    title, profile, collection, revision = revision_relative.parts
    _validate_identity(title, profile)
    if collection != "revisions" or revision in {"", ".", ".."}:
        raise ValueError("Invalid JKSV template revision path")
    return common / ".formats" / "jksv" / title / profile / revision / ".nx_save_meta.bin"


def save_detached_jksv_metadata(common: Path, revision_relative: Path, metadata: bytes) -> Path:
    target = detached_jksv_metadata(common, revision_relative)
    if target.resolve() != target:
        raise ValueError("Unsafe detached JKSV template path")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(metadata)
            stream.flush()
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    return target


def jksv_metadata_path(common: Path, relative: str) -> Path:
    reference = Path(relative)
    target = common / reference
    if target.resolve() != target or common not in target.parents:
        raise ValueError("Unsafe JKSV template path")
    if not target.is_file():
        if reference.parts[-2:] != ("format", ".nx_save_meta.bin"):
            raise ValueError("Invalid JKSV template path")
        target = detached_jksv_metadata(common, reference.parent.parent)
    if target.resolve() != target or not target.is_file():
        raise FileNotFoundError("JKSV metadata template")
    return target


def import_jksv_backup(
    config: Config, backup_path: Path, profile_id: str, *, uploaded: bool = False
) -> dict[str, Any]:
    if backup_path.is_symlink() or not (backup_path.is_file() or backup_path.is_dir()):
        raise ValueError("JKSV input must be a regular ZIP file or directory")
    mount_id = "state" if uploaded else "jksv"
    source_kind = "manual_upload" if uploaded else "jksv_file"
    source_root = config.mounts[mount_id].resolve()
    source = backup_path.resolve()
    if source != source_root and source_root not in source.parents:
        raise ValueError(f"JKSV input is outside the configured {mount_id} mount")
    source_relative = source.relative_to(source_root).as_posix()
    parent_title = source.parent.name.upper()
    expected_title = parent_title if TITLE_ID_RE.fullmatch(parent_title) else None
    if source.is_file():
        metadata, metadata_raw, members = inspect_jksv_zip(source, expected_title)
        source_format = "zip"
    else:
        metadata, metadata_raw, members = inspect_jksv_directory(source, expected_title)
        source_format = "directory"
    title_id, profile_id = _validate_identity(metadata.application_id, profile_id)
    _require_safe_writes(config, ("common_switch", "state"))
    common_root = config.mounts["common_switch"].resolve()
    if not common_root.is_dir():
        raise RuntimeError("common_switch mount is missing")
    connection = _connect(config)
    try:
        _bind_profile(connection, profile_id, metadata.account_uid, persist=False)
        revisions_root = common_root / title_id / profile_id / "revisions"
        revisions_root.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".sj-switchsave-import-", dir=revisions_root))
        try:
            data_root = stage / "data"
            data_root.mkdir()
            if source_format == "zip":
                with zipfile.ZipFile(source) as archive:
                    for info, member in members:
                        target = data_root.joinpath(*member.parts)
                        if info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(info) as source_file, target.open("xb") as target_file:
                            shutil.copyfileobj(source_file, target_file, HASH_CHUNK)
                        try:
                            modified = dt.datetime(*info.date_time, tzinfo=dt.timezone.utc).timestamp()
                            os.utime(target, (modified, modified))
                        except (OSError, ValueError, OverflowError):
                            pass
            else:
                for member in members:
                    source_member = source / member
                    target = data_root.joinpath(*member.parts)
                    if source_member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_member, target)
            content_hash, file_count, size_bytes, max_mtime = content_tree_hash(data_root, domain=tree_hash_domain(config))
            existing = _find_manifest(common_root, title_id, profile_id, content_hash)
            if existing:
                shutil.rmtree(stage)
                stage = None
                revision_id, common_relative_path = existing
                deduplicated = True
            else:
                revision_id = _revision_id()
                final_root = revisions_root / revision_id
                source_time, source_time_kind = _source_time(metadata, max_mtime)
                manifest = {
                    "schema_version": 1,
                    "platform": "switch",
                    "title_id": title_id,
                    "profile_id": profile_id,
                    "save_type": "device" if metadata.save_data_type == DEVICE_SAVE_TYPE else "account",
                    "revision_id": revision_id,
                    "parent_revision_ids": [],
                    "content_hash": content_hash,
                    "source_time": source_time,
                    "source_time_kind": source_time_kind,
                    "source_file_mtime_max": max_mtime,
                    "ingested_at": utc_now(),
                    "source": {
                        "kind": source_kind,
                        "mount_id": mount_id,
                        "relative_path": source_relative,
                        "source_name": source.name,
                        "source_format": source_format,
                    },
                    "switch_save_metadata": asdict(metadata),
                    "payload": {"format": "directory", "root": "data", "file_count": file_count, "size_bytes": size_bytes},
                    "format_metadata_path": "format/.nx_save_meta.bin",
                }
                format_root = stage / "format"
                format_root.mkdir()
                (format_root / ".nx_save_meta.bin").write_bytes(metadata_raw)
                (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                stage.rename(final_root)
                stage = None
                common_relative_path = final_root.relative_to(common_root).as_posix()
                deduplicated = False
            manifest = json.loads((common_root / common_relative_path / "manifest.json").read_text(encoding="utf-8"))
            template_relative = f"{common_relative_path}/format/.nx_save_meta.bin"
            if not (common_root / template_relative).is_file():
                save_detached_jksv_metadata(common_root, Path(common_relative_path), metadata_raw)
            with connection:
                _bind_profile(connection, profile_id, metadata.account_uid, persist=True)
                connection.execute(
                    "INSERT OR IGNORE INTO revisions(revision_id, platform, title_id, profile_id, content_hash, source_time, source_time_kind, ingested_at, source_kind, source_mount_id, source_relative_path, common_relative_path, file_count, size_bytes) VALUES (?, 'switch', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (revision_id, title_id, profile_id, content_hash, manifest.get("source_time"), manifest["source_time_kind"], manifest["ingested_at"], source_kind, mount_id, source_relative, common_relative_path, manifest["payload"]["file_count"], manifest["payload"]["size_bytes"]),
                )
                connection.execute(
                    "INSERT INTO metadata_templates(platform, title_id, profile_id, account_uid, common_relative_path, updated_at) VALUES ('switch', ?, ?, ?, ?, ?) ON CONFLICT(platform, title_id, profile_id) DO UPDATE SET account_uid=excluded.account_uid, common_relative_path=excluded.common_relative_path, updated_at=excluded.updated_at",
                    (title_id, profile_id, metadata.account_uid, template_relative, utc_now()),
                )
                if not uploaded:
                    connection.execute(
                        "INSERT INTO replicas(platform, title_id, profile_id, endpoint, revision_id, mount_id, relative_path, state, observed_at) VALUES ('switch', ?, ?, 'jksv', ?, 'jksv', ?, 'observed', ?) ON CONFLICT(platform, title_id, profile_id, endpoint) DO UPDATE SET revision_id=excluded.revision_id, relative_path=excluded.relative_path, state=excluded.state, observed_at=excluded.observed_at",
                        (title_id, profile_id, revision_id, source_relative, utc_now()),
                    )
            refs_root = common_root / title_id / profile_id / "refs"
            refs_root.mkdir(parents=True, exist_ok=True)
            head_path = refs_root / "head.json"
            if not head_path.exists():
                temporary = refs_root / f".head-{secrets.token_hex(5)}.tmp"
                temporary.write_text(json.dumps({"revision_id": revision_id}, indent=2) + "\n", encoding="utf-8")
                try:
                    os.link(temporary, head_path)
                except FileExistsError:
                    pass
                finally:
                    temporary.unlink(missing_ok=True)
            return {"revision_id": revision_id, "content_hash": content_hash, "deduplicated": deduplicated, "common": {"mount_id": "common_switch", "relative_path": common_relative_path}, "profile_id": profile_id, "title_id": title_id, "source_format": source_format}
        finally:
            if stage is not None and stage.exists():
                shutil.rmtree(stage)
    finally:
        connection.close()


def import_jksv_zip(config: Config, zip_path: Path, profile_id: str) -> dict[str, Any]:
    """Compatibility wrapper for callers that still use the original ZIP-only name."""
    return import_jksv_backup(config, zip_path, profile_id)


def select_head(config: Config, title_id: str, profile_id: str, revision_id: str) -> None:
    title_id, profile_id = _validate_identity(title_id, profile_id)
    if not REVISION_ID_RE.fullmatch(revision_id):
        raise ValueError("invalid revision_id")
    _require_safe_writes(config, ("common_switch",))
    common_root = config.mounts["common_switch"].resolve()
    revision_root = common_root / title_id / profile_id / "revisions" / revision_id
    if not (revision_root / "manifest.json").is_file():
        raise ValueError("revision does not exist for this game/profile")
    refs_root = common_root / title_id / profile_id / "refs"
    refs_root.mkdir(parents=True, exist_ok=True)
    temporary = refs_root / f".head-{secrets.token_hex(5)}.tmp"
    temporary.write_text(json.dumps({"revision_id": revision_id}, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, refs_root / "head.json")


def export_jksv_zip(config: Config, title_id: str, profile_id: str, output_name: str, revision_id: str = "head") -> dict[str, Any]:
    title_id, profile_id = _validate_identity(title_id, profile_id)
    _require_safe_writes(config, ("jksv", "state"))
    if PurePosixPath(output_name).name != output_name or not output_name.lower().endswith(".zip"):
        raise ValueError("output_name must be a plain .zip filename")
    common_root = config.mounts["common_switch"].resolve()
    if revision_id == "head":
        head_path = common_root / title_id / profile_id / "refs" / "head.json"
        revision_id = json.loads(head_path.read_text(encoding="utf-8"))["revision_id"]
    if not REVISION_ID_RE.fullmatch(revision_id):
        raise ValueError("invalid revision_id")
    revision_root = common_root / title_id / profile_id / "revisions" / revision_id
    manifest = json.loads((revision_root / "manifest.json").read_text(encoding="utf-8"))
    connection = _connect(config)
    try:
        binding = connection.execute("SELECT endpoint_user_id FROM profile_bindings WHERE platform='switch' AND profile_id=? AND endpoint='jksv'", (profile_id,)).fetchone()
        template = connection.execute("SELECT account_uid, common_relative_path FROM metadata_templates WHERE platform='switch' AND title_id=? AND profile_id=?", (title_id, profile_id)).fetchone()
        if not binding or not template:
            raise ValueError("a real JKSV metadata template is required for this game/profile")
        try:
            metadata_path = jksv_metadata_path(common_root, template["common_relative_path"])
        except FileNotFoundError as exc:
            raise ValueError("metadata template is missing or unsafe") from exc
        metadata = parse_save_metadata(metadata_path.read_bytes())
        if metadata.application_id != title_id:
            raise ValueError("metadata template Application ID mismatch")
        if binding["endpoint_user_id"] != metadata.account_uid or template["account_uid"] != metadata.account_uid:
            raise ValueError("metadata template AccountUid does not match logical profile binding")
        replica = connection.execute(
            "SELECT relative_path FROM replicas WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint='jksv'",
            (title_id, profile_id),
        ).fetchone()
    finally:
        connection.close()
    data_root = revision_root / "data"
    content_hash, _, _, _ = content_tree_hash(data_root, domain=tree_hash_domain(config))
    if content_hash != manifest["content_hash"]:
        raise ValueError("Common revision payload hash mismatch")
    jksv_root = config.mounts["jksv"].resolve()
    target_relative = PurePosixPath(title_id)
    if replica and replica["relative_path"]:
        observed = PurePosixPath(replica["relative_path"])
        if (
            not observed.is_absolute()
            and observed.parts
            and not any(part in {"", ".", ".."} for part in observed.parts)
            and observed.parent != PurePosixPath(".")
        ):
            target_relative = observed.parent
    target_dir = jksv_root.joinpath(*target_relative.parts).resolve()
    if target_dir != jksv_root and jksv_root not in target_dir.parents:
        raise ValueError("observed JKSV directory escapes configured mount")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / output_name
    temporary = target_dir / f".sj-switchsave-export-{secrets.token_hex(6)}.tmp"
    try:
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            archive.writestr(".nx_save_meta.bin", metadata_path.read_bytes())
            for path in sorted(data_root.rglob("*"), key=lambda item: item.relative_to(data_root).as_posix()):
                if path.is_symlink():
                    raise ValueError("Common revision contains a symlink")
                relative = path.relative_to(data_root).as_posix()
                if path.is_dir():
                    archive.writestr(relative.rstrip("/") + "/", b"")
                elif path.is_file():
                    archive.write(path, relative)
        os.link(temporary, target)
    except FileExistsError as exc:
        raise ValueError("JKSV export target already exists; existing backups are never overwritten") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return {"revision_id": revision_id, "jksv": {"mount_id": "jksv", "relative_path": target.relative_to(jksv_root).as_posix()}, "remote_switch_delivery": "not_observed"}


def list_games(config: Config) -> list[dict[str, Any]]:
    database = config.mounts["state"] / "sj-switchsave.sqlite3"
    if not database.is_file():
        return []
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT r.*, p.relative_path AS jksv_relative_path, p.state AS jksv_state FROM revisions r LEFT JOIN replicas p ON p.platform=r.platform AND p.title_id=r.title_id AND p.profile_id=r.profile_id AND p.endpoint='jksv' ORDER BY r.ingested_at DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        connection.close()
        return []
    common_root = config.mounts["common_switch"].resolve()
    games: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row["title_id"], row["profile_id"])
        if key in seen:
            continue
        seen.add(key)
        head_path = common_root / row["title_id"] / row["profile_id"] / "refs" / "head.json"
        try:
            head = json.loads(head_path.read_text(encoding="utf-8"))["revision_id"]
        except (OSError, json.JSONDecodeError, KeyError):
            head = None
        try:
            aerofoil = connection.execute(
                "SELECT save_id,server_created_at FROM aerofoil_links WHERE profile_id=? AND title_id=? AND revision_id=? ORDER BY observed_at DESC LIMIT 1",
                (row["profile_id"], row["title_id"], head),
            ).fetchone()
            emulator = connection.execute(
                "SELECT relative_path,state FROM replicas WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint='emulator'",
                (row["title_id"], row["profile_id"]),
            ).fetchone()
        except sqlite3.OperationalError:
            aerofoil = emulator = None
        games.append({"title_id": row["title_id"], "profile_id": row["profile_id"], "head_revision_id": head, "latest_observed_revision_id": row["revision_id"], "content_hash": row["content_hash"], "source_time": row["source_time"], "source_time_kind": row["source_time_kind"], "ingested_at": row["ingested_at"], "common": {"mount_id": "common_switch", "relative_path": row["common_relative_path"]}, "aerofoil": {"save_id": aerofoil["save_id"] if aerofoil else None, "created_at": aerofoil["server_created_at"] if aerofoil else None}, "emulator": {"relative_path": emulator["relative_path"] if emulator else None, "state": emulator["state"] if emulator else None}, "jksv": {"mount_id": "jksv", "relative_path": row["jksv_relative_path"], "state": row["jksv_state"], "remote_delivery": "not_observed"}})
    connection.close()
    return games
