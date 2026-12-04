"""Read-only dashboard access to connection details and Common Store revisions."""

from __future__ import annotations

import html
import json
import os
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import store
from .titles import english_name

NXSYNC_RELEASE = "https://github.com/Daedalus9/NXSync/releases/tag/v0.30.12-rc2"
SAVE_ZIP_IDENTITY = b"SJ SwitchSave ZIP v1\n"


def connection_endpoints() -> list[dict[str, str | None]]:
    endpoints = []
    for label, key in (("JKSV WebDAV", "JKSV"), ("NXSync HTTPS WebDAV", "NXSYNC")):
        prefix = f"SJ_SWITCHSAVE_{key}_DAV"
        if not os.environ.get(f"{prefix}_PORT"):
            continue
        public_url = os.environ.get(f"{prefix}_PUBLIC_URL", "")
        try:
            parsed = urlsplit(public_url)
        except ValueError:
            public_url = ""
            parsed = urlsplit(public_url)
        safe_url = (
            parsed.scheme in ({"https"} if key == "NXSYNC" else {"http", "https"})
            and parsed.hostname
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
        )
        endpoints.append({"label": label, "url": public_url if safe_url else None})
    return endpoints


def render_endpoints(endpoints: list[dict[str, str | None]]) -> str:
    entries = []
    for endpoint in endpoints:
        label = html.escape(endpoint["label"] or "")
        address = endpoint["url"]
        value = f"<code>{html.escape(address)}</code>" if address else "Set the public URL in .env"
        entries.append(f"<dt>{label}</dt><dd>{value}</dd>")
    configured = "<dl>" + "".join(entries) + "</dl>" if entries else ""
    return (
        '<section class="card"><h2>File access</h2>'
        + configured
        + '<p><a href="/saves/upload">Upload save</a> · <a href="/api/endpoints">Endpoint details</a> · '
        + f'<a href="{NXSYNC_RELEASE}">NXSync v0.30.12-rc2</a></p></section>'
    )


def identity_path(title: str, profile: str) -> str:
    return f"/saves/{quote(title, safe='')}/{quote(profile, safe='')}"


def _head(common: Path, title: str, profile: str) -> str | None:
    reference = common / title / profile / "refs" / "head.json"
    try:
        if reference.resolve() != reference:
            return None
        return json.loads(reference.read_text(encoding="utf-8"))["revision_id"]
    except (OSError, ValueError, KeyError):
        return None


def _open_existing(state: Path) -> sqlite3.Connection:
    db = sqlite3.connect((state / "sj-switchsave.sqlite3").absolute().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def revision_history(state: Path, common: Path, title: str, profile: str) -> dict:
    title, profile = store._validate_identity(title, profile)
    common = common.resolve()
    revisions = []
    conflicts = []
    if (state / "sj-switchsave.sqlite3").is_file():
        with closing(_open_existing(state)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "revisions" in tables:
                revisions = [dict(row) for row in db.execute(
                    "SELECT revision_id,source_kind,source_time,ingested_at,content_hash FROM revisions "
                    "WHERE platform='switch' AND title_id=? AND profile_id=? ORDER BY ingested_at DESC, revision_id DESC",
                    (title, profile),
                )]
            if "conflicts" in tables:
                conflicts = [dict(row) for row in db.execute(
                    "SELECT left_revision_id,right_revision_id,reason,status,observed_at FROM conflicts "
                    "WHERE platform='switch' AND title_id=? AND profile_id=? ORDER BY observed_at DESC, id DESC",
                    (title, profile),
                )]
    for revision in revisions:
        revision_id = revision["revision_id"]
        manifest = common / title / profile / "revisions" / revision_id / "manifest.json"
        try:
            record = json.loads(manifest.read_text(encoding="utf-8")) if (
                store.REVISION_ID_RE.fullmatch(revision_id) and manifest.resolve() == manifest
            ) else {}
        except (OSError, ValueError):
            record = {}
        parents = record.get("parent_revision_ids", []) if isinstance(record, dict) else []
        revision["parent_revision_ids"] = (
            [parent for parent in parents if isinstance(parent, str)] if isinstance(parents, list) else []
        )
    return {
        "platform": "switch",
        "title_id": title,
        "profile_id": profile,
        "head_revision_id": _head(common, title, profile),
        "revisions": revisions,
        "conflicts": conflicts,
    }


def render_history(history: dict) -> bytes:
    title = html.escape(history["title_id"])
    name = html.escape(english_name(history["title_id"]))
    profile = html.escape(history["profile_id"])
    path = identity_path(history["title_id"], history["profile_id"])
    rows = []
    for revision in history["revisions"]:
        revision_id = revision["revision_id"]
        selected = " · Current" if revision_id == history["head_revision_id"] else ""
        link = f"{path}/{quote(revision_id, safe='')}.zip"
        rows.append(
            f'<li><a href="{html.escape(link, quote=True)}">Download ZIP</a> '
            f'<code>{html.escape(revision_id)}</code>{selected} · '
            f'{html.escape(revision["source_kind"])} · {html.escape(revision["ingested_at"])}'
            + (" · Parents " + html.escape(", ".join(revision["parent_revision_ids"])) if revision["parent_revision_ids"] else "")
            + "</li>"
        )
    conflicts = "".join(
        f'<li>{html.escape(item["reason"])} · {html.escape(item["status"])} · '
        f'{html.escape(item["left_revision_id"] or "Unknown")} / '
        f'{html.escape(item["right_revision_id"] or "Unknown")}</li>'
        for item in history["conflicts"]
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>Save history · {name}</title><main><a href="/">Dashboard</a>'
        f'<h1>Save history</h1><p><strong>{name}</strong> · {title} · {profile}</p>'
        f'<p><a href="/api{path}">Revision and conflict data</a></p>'
        f'<h2>Revisions</h2><ul>{"".join(rows)}</ul>'
        f'<h2>Conflicts</h2>{"<ul>" + conflicts + "</ul>" if conflicts else "<p>No recorded conflicts</p>"}'
        '</main></html>'
    ).encode()


def write_revision_zip(state: Path, common: Path, title: str, profile: str, revision_id: str, output) -> str:
    title, profile = store._validate_identity(title, profile)
    common = common.resolve()
    if revision_id == "head":
        revision_id = _head(common, title, profile) or ""
    if not store.REVISION_ID_RE.fullmatch(revision_id):
        raise FileNotFoundError("revision")
    relative = Path(title, profile, "revisions", revision_id)
    if not (state / "sj-switchsave.sqlite3").is_file():
        raise FileNotFoundError("revision")
    with closing(_open_existing(state)) as db:
        row = db.execute(
            "SELECT common_relative_path FROM revisions WHERE platform='switch' AND title_id=? AND profile_id=? AND revision_id=?",
            (title, profile, revision_id),
        ).fetchone()
    if row is None:
        raise FileNotFoundError("revision")
    root = common / relative
    if row[0] != relative.as_posix() or root.resolve() != root:
        raise ValueError("Invalid revision path")
    payload = root / "data"
    if not payload.is_dir():
        raise FileNotFoundError("revision payload")
    if payload.is_symlink():
        raise ValueError("Invalid payload path")
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.comment = SAVE_ZIP_IDENTITY + json.dumps({"title_id": title, "profile_id": profile}).encode()
        for item in sorted(payload.rglob("*")):
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise ValueError("Invalid payload entry")
            if item.is_file():
                archive.write(item, item.relative_to(payload).as_posix())
        try:
            metadata = store.jksv_metadata_path(common, (relative / "format" / ".nx_save_meta.bin").as_posix())
        except FileNotFoundError:
            pass
        else:
            archive.write(metadata, metadata.name)
    return f"{title}-{profile}-{revision_id}.zip"
