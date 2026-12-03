"""Offline, non-destructive import of a GameVaultOps snapshot.

Run only against a separately captured snapshot with all writers stopped. The
result is a grouped directory; it is not activated or connected to endpoints.
"""
from __future__ import annotations

import argparse
import ctypes
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import urllib.parse
import zipfile

from .store import (
    inspect_jksv_directory, inspect_jksv_zip, jksv_metadata_path, parse_save_metadata,
    save_detached_jksv_metadata,
)

LEGACY_DOMAIN = 'gamevaultops-tree-v1'
DB_NAME = 'gamevaultops.sqlite3'
TARGET_DB = 'sj-switchsave.sqlite3'
MARKER = 'migration.json'


def _tree(root: Path, excluded: frozenset[str] = frozenset()) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f'expected a directory without symlinks: {root}')
    result = {}
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        if path.is_symlink():
            raise ValueError(f'symlink in snapshot: {path}')
        if path.is_dir():
            result[relative + '/'] = 'directory'
        elif path.is_file():
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            result[relative] = digest.hexdigest()
        else:
            raise ValueError(f'non-regular file in snapshot: {path}')
    return result


def _rows(db: sqlite3.Connection, *, exclude_domain: bool = False) -> dict[str, str]:
    schema = list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"))
    result = {'__schema__': hashlib.sha256(repr(schema).encode('utf-8')).hexdigest()}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        quoted = '"' + name.replace('"', '""') + '"'
        records = list(db.execute(f'SELECT * FROM {quoted}'))
        if exclude_domain and name == 'service_state':
            columns = [col[1] for col in db.execute(f'PRAGMA table_info({quoted})')]
            index = columns.index('key')
            records = [row for row in records if row[index] != 'content_tree_hash_domain']
        digest = hashlib.sha256()
        for row in sorted(repr(row) for row in records):
            digest.update(row.encode('utf-8') + b'\n')
        result[name] = digest.hexdigest()
    return result


def _backup(source: Path, target: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError('source database does not exist or is a symlink')
    uri = 'file:' + urllib.parse.quote(str(source.resolve())) + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def _relative(root: Path, value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or any(part in ('..', '.') for part in path.parts):
        raise ValueError(f'unsafe relative path: {value}')
    candidate = root / path
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise ValueError(f'path escapes snapshot: {value}')
    return candidate


def _validate(db_path: Path, common: Path) -> dict[str, str]:
    # Import only the hashing primitive, never the running service or endpoint code.
    import struct
    common = common.resolve()
    with closing(sqlite3.connect(db_path)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('SQLite integrity check failed')
        cols = {r[1] for r in db.execute('PRAGMA table_info(revisions)')}
        required = {'revision_id', 'platform', 'title_id', 'profile_id', 'content_hash',
                    'common_relative_path', 'file_count', 'size_bytes'}
        if not required <= cols:
            raise ValueError('unknown revisions schema')
        state_cols = {r[1] for r in db.execute('PRAGMA table_info(service_state)')}
        if not {'key', 'value', 'updated_at'} <= state_cols:
            raise ValueError('unknown service_state schema')
        existing = db.execute("SELECT value FROM service_state WHERE key='content_tree_hash_domain'").fetchone()
        if existing and existing[0] != LEGACY_DOMAIN:
            raise ValueError('source has an incompatible hash domain')
        revisions = db.execute('SELECT revision_id,platform,title_id,profile_id,content_hash,common_relative_path,file_count,size_bytes FROM revisions').fetchall()
        known = {}
        for revision_id, platform, title, profile, expected, relative, count, size in revisions:
            root = _relative(common, relative)
            if relative != f'{title}/{profile}/revisions/{revision_id}':
                raise ValueError(f'unexpected revision path: {relative}')
            manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
            expected_fields = {'schema_version': 1, 'revision_id': revision_id, 'platform': platform,
                               'title_id': title, 'profile_id': profile, 'content_hash': expected}
            if any(manifest.get(k) != v for k, v in expected_fields.items()):
                raise ValueError(f'manifest does not match revision: {revision_id}')
            payload = manifest.get('payload', {})
            if payload.get('root') != 'data' or payload.get('file_count') != count or payload.get('size_bytes') != size:
                raise ValueError(f'manifest payload does not match revision: {revision_id}')
            data = root / 'data'
            _tree(data)
            digest = hashlib.sha256((LEGACY_DOMAIN + '\0').encode())
            total = files = 0
            for path in sorted(data.rglob('*'), key=lambda p: p.relative_to(data).as_posix()):
                name = path.relative_to(data).as_posix().encode()
                digest.update(struct.pack('<I', len(name)) + name)
                if path.is_dir():
                    digest.update(b'D')
                else:
                    length = path.stat().st_size
                    digest.update(b'F' + struct.pack('<Q', length))
                    with path.open('rb') as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                            digest.update(chunk)
                    files += 1
                    total += length
            if f'sha256:{digest.hexdigest()}' != expected or (files, total) != (count, size):
                raise ValueError(f'payload hash mismatch: {revision_id}')
            known[(title, profile, revision_id)] = relative
        for root in common.glob('*/*/revisions/*'):
            if not root.is_dir():
                raise ValueError(f'invalid revision entry: {root}')
            if root.name.startswith('.'):
                raise ValueError(f'unfinished revision found: {root}')
            if root.relative_to(common).as_posix() not in known.values():
                raise ValueError(f'unindexed manifest: {root}')
        for title, profile in {(title, profile) for title, profile, _ in known}:
            if not (common / title / profile / 'refs/head.json').is_file():
                raise ValueError(f'missing head for {title}/{profile}; resolve the incomplete source snapshot before migration')
        for head in common.glob('*/*/refs/head.json'):
            title, profile = head.relative_to(common).parts[:2]
            revision_id = json.loads(head.read_text(encoding='utf-8'))['revision_id']
            if (title, profile, revision_id) not in known:
                raise ValueError(f'head references an unknown revision: {head}')
        for platform, title, profile, revision_id in db.execute('SELECT platform,title_id,profile_id,revision_id FROM replicas'):
            if platform != 'switch' or (title, profile, revision_id) not in known:
                raise ValueError(f'replica references an unrelated revision: {title}/{profile}/{revision_id}')
        for platform, title, profile, revision_id in db.execute('SELECT platform,title_id,profile_id,revision_id FROM romm_links'):
            if revision_id is not None and (platform != 'switch' or (title, profile, revision_id) not in known):
                raise ValueError(f'RomM link references an unrelated revision: {title}/{profile}/{revision_id}')
        for platform, title, profile, account_uid, relative in db.execute('SELECT platform,title_id,profile_id,account_uid,common_relative_path FROM metadata_templates'):
            parts = Path(relative).parts
            if (len(parts) != 6 or parts[:3] != (title, profile, 'revisions')
                    or parts[4:] != ('format', '.nx_save_meta.bin')
                    or (title, profile, parts[3]) not in known or platform != 'switch'):
                raise ValueError(f'metadata template references an unrelated revision: {relative}')
            try:
                path = jksv_metadata_path(common, relative)
            except FileNotFoundError as exc:
                raise ValueError(f'missing metadata template: {relative}') from exc
            metadata = parse_save_metadata(path.read_bytes())
            if metadata.application_id != title:
                raise ValueError(f'metadata template title mismatch: {relative}')
            binding = db.execute("SELECT endpoint_user_id FROM profile_bindings WHERE platform=? AND profile_id=? AND endpoint='jksv'", (platform, profile)).fetchone()
            if not binding or binding[0] != metadata.account_uid or account_uid != metadata.account_uid:
                raise ValueError(f'metadata template account binding mismatch: {relative}')
        return _rows(db, exclude_domain=True)


def _recover_jksv_templates(db_path: Path, common: Path, jksv: Path) -> dict[str, str]:
    recovered = {}
    common = common.resolve()
    common.chmod(common.stat().st_mode | 0o200)
    with closing(sqlite3.connect(db_path)) as db:
        records = db.execute("""
            SELECT m.title_id,m.profile_id,m.account_uid,m.common_relative_path,r.relative_path
            FROM metadata_templates m LEFT JOIN replicas r
            ON r.platform=m.platform AND r.title_id=m.title_id AND r.profile_id=m.profile_id
            AND r.endpoint='jksv' AND r.mount_id='jksv'
            WHERE m.platform='switch'
        """)
        for title, profile, account, reference, source in records:
            try:
                jksv_metadata_path(common, reference)
                continue
            except FileNotFoundError:
                pass
            if not source:
                raise ValueError(f'missing registered JKSV input for {title}/{profile}')
            backup = _relative(jksv, source)
            inspect = inspect_jksv_zip if backup.is_file() else inspect_jksv_directory
            metadata, raw, _ = inspect(backup, title)
            if metadata.account_uid != account:
                raise ValueError(f'registered JKSV input has a different account for {title}/{profile}')
            template = save_detached_jksv_metadata(common, Path(reference).parent.parent, raw)
            recovered[template.relative_to(common).as_posix()] = hashlib.sha256(raw).hexdigest()
    return recovered


def _rename_no_replace(source: Path, target: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        result = libc.renamex_np(os.fsencode(source), os.fsencode(target), 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux'):
        result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)  # RENAME_NOREPLACE
    else:
        raise ValueError('atomic no-replace rename is unsupported on this platform')
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def migrate(state: Path, common: Path, destination: Path, workspaces: dict[str, Path], apply: bool,
            recover_jksv: bool = False) -> str:
    state, common, destination = state.absolute(), common.absolute(), destination.absolute()
    sources = {'state': state, 'common': common, **{f'workspace:{k}': v.absolute() for k, v in workspaces.items()}}
    paths = [p.resolve() for p in sources.values()] + [destination.resolve()]
    if any(a == b or a in b.parents or b in a.parents for i, a in enumerate(paths) for b in paths[i + 1:]):
        raise ValueError('source directories and destination must not overlap')
    if not destination.parent.is_dir():
        raise ValueError('destination parent must already exist')
    if recover_jksv and 'jksv' not in workspaces:
        raise ValueError('template recovery requires an offline --workspace jksv=PATH')
    excluded = frozenset({DB_NAME, DB_NAME + '-wal', DB_NAME + '-shm'})
    source_trees = {name: _tree(path, excluded if name == 'state' else frozenset()) for name, path in sources.items()}
    with tempfile.TemporaryDirectory(prefix='.sj-switchsave-migration-', dir=destination.parent if apply else None) as temporary:
        stage = Path(temporary) / 'snapshot'
        (stage / 'state').mkdir(parents=True)
        shutil.copytree(common, stage / 'common', symlinks=True)
        for name, path in workspaces.items():
            shutil.copytree(path, stage / 'workspaces' / name, symlinks=True)
        for path in state.iterdir():
            if path.name in excluded:
                continue
            if path.is_dir():
                shutil.copytree(path, stage / 'state' / path.name, symlinks=True)
            else:
                shutil.copy2(path, stage / 'state' / path.name, follow_symlinks=False)
        _backup(state / DB_NAME, stage / 'state' / TARGET_DB)
        copied_trees = {'state': _tree(stage / 'state', frozenset({TARGET_DB})), 'common': _tree(stage / 'common')}
        copied_trees.update({f'workspace:{name}': _tree(stage / 'workspaces' / name) for name in workspaces})
        if source_trees != copied_trees:
            raise ValueError('copied files differ from source snapshot')
        if source_trees != {name: _tree(path, excluded if name == 'state' else frozenset()) for name, path in sources.items()}:
            raise ValueError('source files changed during migration')
        recovered = {}
        if recover_jksv:
            recovered = _recover_jksv_templates(
                stage / 'state' / TARGET_DB, stage / 'common', stage / 'workspaces' / 'jksv',
            )
            copied_trees['common'] = _tree(stage / 'common')
            if any(copied_trees['common'].get(part) != digest
                   for part, digest in source_trees['common'].items()):
                raise ValueError('JKSV recovery changed existing Common files')
        source_rows = _validate(stage / 'state' / TARGET_DB, stage / 'common')
        second = Path(temporary) / 'verify.sqlite3'
        _backup(state / DB_NAME, second)
        with closing(sqlite3.connect(second)) as check:
            if _rows(check, exclude_domain=True) != source_rows:
                raise ValueError('source database changed during migration')
        with closing(sqlite3.connect(stage / 'state' / TARGET_DB)) as db:
            db.execute("INSERT OR REPLACE INTO service_state(key,value,updated_at) VALUES (?,?,?)", ('content_tree_hash_domain', LEGACY_DOMAIN, dt.datetime.now(dt.timezone.utc).isoformat()))
            db.commit()
        if _validate(stage / 'state' / TARGET_DB, stage / 'common') != source_rows:
            raise ValueError('database rows changed during migration')
        # Stable identity excludes the generated timestamp and SQLite file bytes.
        identity = {'version': 1, 'source_rows': source_rows, 'source_trees': source_trees}
        if recovered:
            identity['recovered_jksv_templates'] = recovered
        recovery_note = f', recovered {len(recovered)} JKSV metadata templates' if recovered else ''
        identity['output_db_sha256'] = _tree(stage / 'state')[TARGET_DB]
        (stage / MARKER).write_text(json.dumps(identity, sort_keys=True, indent=2) + '\n', encoding='utf-8')
        if destination.exists():
            marker = destination / MARKER
            if not marker.is_file():
                raise ValueError('destination already exists without a migration marker')
            previous = json.loads(marker.read_text(encoding='utf-8'))
            if {k: v for k, v in previous.items() if k != 'output_db_sha256'} != {k: v for k, v in identity.items() if k != 'output_db_sha256'}:
                raise ValueError('destination already exists and does not match this snapshot')
            if _tree(destination / 'state').get(TARGET_DB) != previous.get('output_db_sha256'):
                raise ValueError('destination database file changed')
            if _validate(destination / 'state' / TARGET_DB, destination / 'common') != source_rows:
                raise ValueError('destination database rows changed')
            with closing(sqlite3.connect(destination / 'state' / TARGET_DB)) as existing:
                if existing.execute("SELECT value FROM service_state WHERE key='content_tree_hash_domain'").fetchone() != (LEGACY_DOMAIN,):
                    raise ValueError('destination compatibility setting changed')
            actual = {'state': _tree(destination / 'state', frozenset({TARGET_DB})), 'common': _tree(destination / 'common')}
            actual.update({f'workspace:{name}': _tree(destination / 'workspaces' / name) for name in workspaces})
            if workspaces and {p.name for p in (destination / 'workspaces').iterdir()} != set(workspaces):
                raise ValueError('destination has unexpected workspaces')
            if actual != copied_trees:
                raise ValueError('destination files changed')
            allowed = {'state', 'common', MARKER} | ({'workspaces'} if workspaces else set())
            if {p.name for p in destination.iterdir()} != allowed:
                raise ValueError('destination contains unexpected files')
            return 'verified existing snapshot' + recovery_note
        if apply:
            _rename_no_replace(stage, destination)
            return 'installed snapshot' + recovery_note
        return 'preview valid, no destination created' + recovery_note


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-state', required=True, type=Path)
    parser.add_argument('--source-common', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    parser.add_argument('--workspace', action='append', default=[], metavar='NAME=PATH')
    parser.add_argument('--source-is-offline-snapshot', required=True, action='store_true', help='confirm sources are isolated snapshots, not live data')
    parser.add_argument('--apply', action='store_true', help='install after validation; default is preview')
    parser.add_argument('--recover-jksv-templates', action='store_true',
                        help='recover missing metadata from the registered offline JKSV workspace')
    args = parser.parse_args()
    workspaces = {}
    for item in args.workspace:
        name, sep, path = item.partition('=')
        if not sep or not path or not name or name in ('.', '..') or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in name) or name in workspaces:
            parser.error('workspace must be a unique lowercase NAME=PATH')
        workspaces[name] = Path(path)
    try:
        print(migrate(args.source_state, args.source_common, args.destination, workspaces, args.apply,
                      recover_jksv=args.recover_jksv_templates))
    except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile) as exc:
        print(f'migration failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
