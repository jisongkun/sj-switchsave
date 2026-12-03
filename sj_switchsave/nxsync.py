"""Exchange NXSync v2 archives through the existing Common Store worker."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from .store import (
    MAX_ZIP_BYTES,
    MAX_ZIP_FILES,
    _connect,
    _require_safe_writes,
    _safe_member,
    select_head,
)

CONSOLE = "SWITCH-OLED"
BRIDGE = "GAMEVAULTOPS"
INDEX_IDENTITY_FIELDS = (
    "title_id", "profile_name", "profile_uid",
    "revision_id", "parent_revision_id", "parent_revision_ids",
    "payload_sha256", "created_utc", "file_count", "uncompressed_bytes",
)
INDEX_DISPLAY_FIELDS = ("title_name", "game_version")
TITLE = re.compile(r"0100[0-9A-F]{12}")
UID = re.compile(r"[0-9A-F]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")


def _file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _payload(path: Path):
    files = []
    digest = hashlib.sha256()
    total = 0
    for member in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
        if member.is_symlink():
            raise ValueError("NXSync payload contains a symlink")
        if not member.is_file():
            continue
        relative = member.relative_to(path).as_posix()
        name = relative.encode("utf-8")
        size = member.stat().st_size
        digest.update(b"F" + struct.pack(">I", len(name)) + name + struct.pack(">Q", size))
        digest.update(bytes.fromhex(_file_hash(member)))
        files.append((relative, member))
        total += size
    if not files or len(files) > MAX_ZIP_FILES - 1 or total > MAX_ZIP_BYTES:
        raise ValueError("NXSync payload size or file count out of bounds")
    return digest.hexdigest(), files, total


def _read_index(path: Path):
    if path.is_symlink():
        raise ValueError("NXSync index is a symlink")
    with path.open("rb") as stream:
        raw = stream.read(131073)
    if len(raw) > 131072:
        raise ValueError("NXSync index is too large")
    item = json.loads(raw)
    if not isinstance(item, dict):
        raise ValueError("Invalid NXSync index")
    return item


def _index_paths(root, title, uid, device, revision):
    index = root / "_index"
    return (
        index / "titles" / title / f"{device}_{uid}.json",
        index / "revisions" / title / f"{revision}.json",
    )


def _validate_head(head):
    if (head.get("schema") != "nxsync-cloud-head" or head.get("index_version") != 1
            or not TITLE.fullmatch(str(head.get("title_id")))
            or not UID.fullmatch(str(head.get("profile_uid")))
            or int(head["profile_uid"], 16) == 0
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(head.get("device_id")))
            or not all(SHA256.fullmatch(str(head.get(k)))
                       for k in ("revision_id", "payload_sha256", "archive_sha256"))):
        raise ValueError("Invalid NXSync index identity")
    parents = head.get("parent_revision_ids")
    if (not isinstance(parents, list) or len(parents) > 16
            or not all(SHA256.fullmatch(str(p)) for p in parents)
            or head["revision_id"] in parents or len(parents) != len(set(parents))
            or head.get("parent_revision_id") != (parents[0] if parents else None)):
        raise ValueError("Invalid NXSync parents")
    try:
        timestamp = dt.datetime.fromisoformat(head["created_utc"])
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("Invalid NXSync timestamp") from exc
    if timestamp.tzinfo is None or timestamp > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5):
        raise ValueError("Invalid NXSync timestamp")


def inspect_archive(root: Path, head: dict, destination: Path):
    _validate_head(head)
    root = root.resolve()
    path = PurePosixPath(str(head.get("archive_remote_path")))
    prefix = ("/", root.name, head["device_id"], f"profile-{head['profile_uid']}", head["title_id"])
    name_match = re.fullmatch(r"[^/]+_([0-9a-f]{12,64})\.zip", path.name)
    if (path.parts[:-1] != prefix or "\\" in path.name or ":" in path.name
            or not name_match or not head["archive_sha256"].startswith(name_match[1])):
        raise ValueError("Invalid NXSync archive path/checksum")
    archive_path = root / Path(*path.parts[2:])
    if archive_path.resolve() != archive_path.absolute() or not archive_path.is_file():
        raise ValueError("NXSync archive is missing or points outside the archive directory")
    size = archive_path.stat().st_size
    if size != head.get("archive_size") or size > MAX_ZIP_BYTES or _file_hash(archive_path) != head["archive_sha256"]:
        raise ValueError("NXSync archive checksum mismatch")
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_FILES or sum(m.file_size for m in members) > MAX_ZIP_BYTES:
            raise ValueError("NXSync archive exceeds size limits")
        metadata = archive.getinfo("nxsync-metadata.json")
        if metadata.file_size > 131072:
            raise ValueError("NXSync manifest is too large")
        manifest = json.loads(archive.read(metadata))
        if (not isinstance(manifest, dict) or manifest.get("schema") != "nxsync-backup"
                or manifest.get("format_version") != 2
                or manifest.get("payload_hash_algorithm") != "sha256-tree-v1"
                or manifest.get("device_id") != head["device_id"]
                or any(manifest.get(k) != head.get(k) for k in INDEX_IDENTITY_FIELDS)):
            raise ValueError("NXSync manifest/index identity differs")
        # Headless backup and upload resolve display metadata separately.
        if any(not isinstance(manifest.get(k, ""), str) for k in INDEX_DISPLAY_FIELDS):
            raise ValueError("Invalid NXSync manifest display metadata")
        seen = set()
        for entry in members:
            member = _safe_member(entry)
            if member in seen:
                raise ValueError("Duplicate NXSync ZIP member")
            seen.add(member)
            if member.as_posix() == "nxsync-metadata.json":
                continue
            if member.parts[0] != "save" or (len(member.parts) == 1 and not entry.is_dir()):
                raise ValueError("NXSync ZIP member is outside save/")
            target = destination.joinpath(*member.parts[1:])
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
    tree, files, total = _payload(destination)
    if (tree, len(files), total) != (head["payload_sha256"], head.get("file_count"), head.get("uncompressed_bytes")):
        raise ValueError("NXSync payload checksum mismatch")
    return manifest


def _write_index(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".nxsync-", delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(json.dumps(value, ensure_ascii=False, indent=2).encode() + b"\n")
            output.flush()
            os.fsync(output.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def publish_archive(root: Path, source: Path, manifest: dict, parent: str, created: str, common_id: str):
    payload_hash, files, total = _payload(source)
    title, uid = manifest["title_id"], manifest["profile_uid"]
    if not TITLE.fullmatch(title) or not UID.fullmatch(uid) or int(uid, 16) == 0 or not SHA256.fullmatch(parent):
        raise ValueError("Invalid NXSync publish identity")
    revision = hashlib.sha256(f"{BRIDGE}/{title}/{uid}/{parent}/{common_id}/{payload_hash}".encode()).hexdigest()
    timestamp = dt.datetime.fromisoformat(created).astimezone(dt.timezone.utc)
    nxsync_time = timestamp.strftime("%Y-%m-%dT%H%M%SZ")
    entry = {
        **manifest, "schema": "nxsync-backup", "format_version": 2,
        "device_id": BRIDGE, "revision_id": revision, "parent_revision_id": parent,
        "parent_revision_ids": [parent], "payload_hash_algorithm": "sha256-tree-v1",
        "payload_sha256": payload_hash, "created_utc": nxsync_time, "clock_source": "gamevaultops",
        "file_count": len(files), "uncompressed_bytes": total,
    }
    ref, revision_path = _index_paths(root, title, uid, BRIDGE, revision)
    if revision_path.exists():
        existing = _read_index(revision_path)
        _validate_head(existing)
        if existing["payload_sha256"] != payload_hash:
            raise ValueError("NXSync immutable revision collision")
        _write_index(ref, existing)
        return existing
    folder = root / BRIDGE / f"profile-{uid}" / title
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".nxsync-", delete=False) as scratch:
        temp = Path(scratch.name)
    try:
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for relative, member in files:
                archive.write(member, f"save/{relative}")
            archive.writestr("nxsync-metadata.json", json.dumps(entry, ensure_ascii=False, indent=2) + "\n")
        archive_hash = _file_hash(temp)
        destination = folder / f"{nxsync_time}_{archive_hash[:12]}.zip"
        os.replace(temp, destination)
        head = {
            **{name: entry[name] for name in INDEX_IDENTITY_FIELDS},
            **{name: entry.get(name, "") for name in INDEX_DISPLAY_FIELDS},
            "schema": "nxsync-cloud-head",
            "index_version": 1, "device_id": BRIDGE, "archive_sha256": archive_hash,
            "archive_remote_path": f"/{root.name}/{destination.relative_to(root).as_posix()}",
            "archive_size": destination.stat().st_size,
        }
        _write_index(revision_path, head)
        _write_index(ref, head)
        return head
    finally:
        temp.unlink(missing_ok=True)


def _remember(config, title, profile, endpoint, revision, console_revision):
    from .app import utc_now

    connection = _connect(config)
    try:
        with connection:
            connection.execute(
                """INSERT INTO replicas(platform,title_id,profile_id,endpoint,revision_id,mount_id,relative_path,state,observed_at)
                VALUES ('switch',?,?,?,?,'nxsync',?,'observed',?)
                ON CONFLICT(platform,title_id,profile_id,endpoint) DO UPDATE SET
                revision_id=excluded.revision_id,relative_path=excluded.relative_path,observed_at=excluded.observed_at""",
                (title, profile, endpoint, revision, console_revision, utc_now()),
            )
    finally:
        connection.close()


def _descends_from(root: Path, index: dict, ancestor: dict) -> bool:
    seen = set()
    pending = list(index["parent_revision_ids"])
    while pending and len(seen) < 256:
        revision = pending.pop()
        if revision in seen:
            continue
        if revision == ancestor["revision_id"]:
            return True
        seen.add(revision)
        _, path = _index_paths(root, index["title_id"], index["profile_uid"], CONSOLE, revision)
        if path.is_file():
            parent = _read_index(path)
            _validate_head(parent)
            if (parent["title_id"], parent["profile_uid"], parent["revision_id"]) != (
                index["title_id"], index["profile_uid"], revision
            ):
                raise ValueError("Invalid NXSync ancestor identity")
            pending.extend(parent["parent_revision_ids"])
    return False


def _followed_published_head(config, root, head, common):
    bridge, _ = _index_paths(root, head["title_id"], head["profile_uid"], BRIDGE, head["revision_id"])
    if not bridge.is_file():
        return False
    ancestor = _read_index(bridge)
    _validate_head(ancestor)
    if not _descends_from(root, head, ancestor):
        return False
    data = config.mounts["common_switch"] / common["common_relative_path"] / "data"
    return _payload(data)[0] == ancestor["payload_sha256"]


def scan(config, counts):
    """Import authenticated console heads and keep simultaneous edits as conflicts."""
    from .sync import _head_revision, _import_payload_directory, _promote_if_newer, _record_conflict

    if "nxsync" not in config.mounts:
        return []
    _require_safe_writes(config, ("state", "nxsync"))
    root = config.mounts["nxsync"].resolve() / "NXSync"
    connected = []
    paths = [path for device in config.nxsync_device_ids
             for path in (root / "_index/titles").glob(f"*/{device}_*.json")]
    for path in sorted(paths):
        try:
            head = _read_index(path)
            _validate_head(head)
            title, uid, revision = head["title_id"], head["profile_uid"], head["revision_id"]
            device = head["device_id"]
            ref, expected_record = _index_paths(root, title, uid, device, revision)
            if path != ref or device not in config.nxsync_device_ids or head != _read_index(expected_record):
                raise ValueError("NXSync head does not match its immutable revision")
            endpoint = "nxsync" if device == CONSOLE else f"nxsync:{device}"
            account = bytes.fromhex(uid)[::-1].hex()
            connection = _connect(config)
            try:
                binding = connection.execute(
                    "SELECT profile_id FROM profile_bindings WHERE platform='switch' AND endpoint='jksv' AND endpoint_user_id=?",
                    (account,),
                ).fetchone()
                if binding is None:
                    continue
                profile = binding["profile_id"]
                last = connection.execute(
                    "SELECT revision_id,relative_path FROM replicas WHERE platform='switch' AND title_id=? AND profile_id=? AND endpoint=?",
                    (title, profile, endpoint),
                ).fetchone()
            finally:
                connection.close()
            counts["files_seen"] += 1
            common = _head_revision(config, title, profile)
            if last and revision == last["relative_path"]:
                accepted = last["revision_id"]
                # The archived header is still needed as the native restore metadata template.
                if common and common["revision_id"] == accepted:
                    continue
                with tempfile.TemporaryDirectory(prefix="nxsync-", dir=config.mounts["state"]) as stage:
                    manifest = inspect_archive(root, head, Path(stage))
            else:
                descendant = bool(last and _descends_from(root, head, {"revision_id": last["relative_path"]}))
                followed_bridge = bool(descendant and common and _followed_published_head(config, root, head, common))
                parents = ((common["revision_id"],) if followed_bridge else
                           (last["revision_id"],) if descendant else ())
                with tempfile.TemporaryDirectory(prefix="nxsync-", dir=config.mounts["state"]) as stage:
                    manifest = inspect_archive(root, head, Path(stage))
                    incoming = _import_payload_directory(
                        config, Path(stage), title, profile,
                        source_kind="nxsync", source_mount_id="state",
                        source_time=dt.datetime.fromisoformat(head["created_utc"]).isoformat(),
                        track_replica=False, parent_revision_ids=parents,
                    )
                accepted = incoming["revision_id"]
                counts["revisions_ingested"] += not incoming["deduplicated"]
                if not last:
                    if _promote_if_newer(config, incoming) == "conflict":
                        counts["conflicts"] += 1
                        continue
                elif not descendant or (common and common["revision_id"] not in (last["revision_id"], accepted)
                                        and not followed_bridge):
                    reason = ("NXSync head does not descend from the last accepted device revision" if not descendant
                              else "Switch NXSync and Common Store both changed")
                    _record_conflict(config, title, profile, common["revision_id"] if common else last["revision_id"],
                                     accepted, reason)
                    counts["conflicts"] += 1
                    continue
                else:
                    select_head(config, title, profile, accepted)
                _remember(config, title, profile, endpoint, accepted, revision)
            connected.append((title, profile, revision, accepted, manifest))
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            counts["failures"] += 1
    return connected


def publish(config, connected, counts):
    """Publish revisions through a separate device head without editing console files."""
    from .sync import _head_revision

    if not connected:
        return
    root = config.mounts["nxsync"].resolve() / "NXSync"
    for title, profile, parent, accepted, manifest in connected:
        head = _head_revision(config, title, profile)
        if not head or head["revision_id"] == accepted:
            continue
        source = config.mounts["common_switch"] / head["common_relative_path"] / "data"
        try:
            publish_archive(root, source, manifest, parent, head["ingested_at"], head["revision_id"])
        except (ValueError, OSError, zipfile.BadZipFile):
            counts["failures"] += 1
