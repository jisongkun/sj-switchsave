# SJ SwitchSave

SJ SwitchSave synchronizes Nintendo Switch saves through one Common Store and one worker. It identifies saves by platform, Title ID and logical profile, retains immutable revisions and a selected head, and records divergent versions. SQLite holds bindings, replica links, observations and sync history. Save payloads live in Common.

| Channel | How files reach SJ SwitchSave |
| --- | --- |
| JKSV | The Compose image serves the JKSV workspace over its built-in WebDAV listener. It ingests ZIPs and backup directories and writes new restore ZIPs into the observed game directory. |
| NXSync | A separate HTTPS WebDAV listener serves the NXSync workspace and implements the verified upload extension. The worker checks account and device identity, revision ancestry and the archive and payload digests. |
| Eden and native ports | Syncthing delivers files to the configured mounts. The worker observes stable files, records conflicts and checks the existing replica before publishing. |
| RomM | The worker uses the Client API with the configured token, registered device, matched game and logical save slot. |
| AeroFoil and CyberFoil | The optional adapter uses an AeroFoil account and its configured logical profile. |

## Run in Docker Compose

Prepare writable directories for Common, JKSV and Eden, and any optional workspaces you enable. Give the configured `PUID` and `PGID` the necessary access. Use separate mount roots and keep Common and SQLite outside any client-writable DAV or Syncthing share.

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
```

Set the host mount paths in [`.env.example`](.env.example) for your deployment. Compose uses a named volume for SQLite unless you provide an absolute `SJ_SWITCHSAVE_STATE_HOST_PATH`. The bundled dashboard listens on loopback by default at `http://127.0.0.1:8765`. To open it elsewhere, set the dashboard bind address, password file, and TLS certificate and key files in `.env`. Both TLS files must be supplied together. Manage the secret directory independently from the workspace and keep it readable by the container UID/GID.

The dashboard shows configured public DAV addresses, current heads, revision links and conflicts. Choose **Revision history** to download any stored ZIP. These downloads read Common and bypass the JKSV delivery directory. ZIPs include the stored JKSV metadata when that revision has it. Only ZIPs exported with a valid metadata template are guaranteed to have JKSV restore metadata. The download is staged on temporary storage. Size `SJ_SWITCHSAVE_TMP_SIZE` for the expected archive size.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/endpoints` | Configured DAV addresses with no credentials |
| `GET /api/games` | Central title and profile list |
| `GET /saves/<TITLE>/<PROFILE>` | Browser revision history |
| `GET /api/saves/<TITLE>/<PROFILE>` | Revision ancestry and conflicts in JSON |
| `GET /saves/<TITLE>/<PROFILE>/<REVISION>.zip` | Download an immutable revision, or use `head.zip` |
| `GET /api/inventory` and `GET /api/status` | Workspace, worker and service status |
| `GET /healthz` | Application heartbeat |

Dashboard authentication also covers file access and operator APIs. Use **Sync now** to request one cycle, or configure the periodic interval. A persisted dashboard setting takes precedence over the initial interval and enable defaults. Set `SJ_SWITCHSAVE_SYNC_PAUSED=true` to override automatic and manual reconciliation without changing saved settings. DAV listeners are controlled separately.

## Set up client channels

### JKSV over built-in WebDAV

1. Create a directory under the mounted secrets directory. Provide `tls.crt`, `tls.key` and a bcrypt `webdav-users` file. For example, run `htpasswd -cB secrets/jksv/webdav-users jksv` and enter the password at the prompt. Give the container user read access to the files.
2. Set `SJ_SWITCHSAVE_JKSV_DAV_PORT=8766`, the credential directory inside the container, the account, the allowed connection CIDR, and the host bind address and port. Set `SJ_SWITCHSAVE_JKSV_DAV_PUBLIC_URL` to the complete client URL ending in the configured DAV prefix.
3. Set JKSV's `sd:/config/JKSV/webdav.json` to the corresponding origin, prefix and account. For example:

```json
{
  "origin": "https://saves.example.test:8766",
  "basepath": "/jksv",
  "username": "jksv",
  "password": "replace-on-device"
}
```

Use JKSV ZIP remote backups. Upload a real backup for a new account so its embedded metadata can establish the AccountUid and save type. Fully reopen JKSV to refresh its remote listing after SJ SwitchSave publishes `SJ-SwitchSave-latest-<revision>.zip`. To stop JKSV reconciliation set `SJ_SWITCHSAVE_JKSV_ENABLED=false`. To stop serving WebDAV, clear the DAV port. Explicit `SJ_SWITCHSAVE_JKSV_DAV_ALLOW_HTTP=true` is available for an isolated test network.

### NXSync over built-in HTTPS WebDAV

Use the [pinned NXSync release](clients/nxsync/README.md). Set `SJ_SWITCHSAVE_NXSYNC_ROOT=/mnt/saves/nxsync`, its host mount, and `SJ_SWITCHSAVE_NXSYNC_DAV_PORT=9443`. Set the NXSync-specific TLS and bcrypt credential directory, account and allowed CIDR. The listener path defaults to `/remote.php/dav/files/<account>` and can be overridden to preserve an existing client path. Configure the full public URL separately so the dashboard can show it. Use a certificate the Switch trusts.

Set `SJ_SWITCHSAVE_NXSYNC_DEVICE_IDS` to the enrolled device IDs from the client configuration. `SWITCH-OLED` is the GameVaultOps compatibility default. Keep the client's `remote_root=NXSync`. A matching nonzero AccountUid must already be bound through JKSV. Existing clients keep their configured device IDs and the `GAMEVAULTOPS` publication branch. A stale or unrelated device head produces a conflict. Clear the root and DAV port to stop this channel.

For both listeners the allowed CIDR is evaluated against the TCP peer seen by the application. Some Docker hosts and proxies present a gateway address for every client. Restrict the published interface or firewall to the intended network, and test the observed peer and denied paths before allowing device traffic. The default host bind is loopback and the default DAV ports are dormant until configured.

### Syncthing, Eden and native layouts

Point a Syncthing send/receive share to the host directory mounted for each channel. For Eden use `user/save/account/<account>/<TITLE>/0` or the existing legacy account layout. The first observed Eden account maps to the configured default logical profile. Additional account directories receive distinct profiles. Existing device and account mappings take precedence. The primary default should refer to the same player across clients. Set `SJ_SWITCHSAVE_EDEN_ENABLED=false` to disable Eden.

For portable native exports set `SJ_SWITCHSAVE_SWITCH_EXPORTS_ROOT=/mnt/saves/switch-exports` and arrange files as `<TITLE>/<logical-profile>/<game files>`. For Peanuts Native configure its dedicated root and `SJ_SWITCHSAVE_PEANUTS_NATIVE_BINDINGS` as comma-separated `TITLE:profile` entries. Keep native control files in place. In the Syncthing folder's ignore preferences, exclude `.gamevaultops-publish-*`, `.sj-switchsave-publish-*` and `.sj-switchsave-previous-*` so peer devices receive the active save paths. Close the game normally before uploading or restoring. Active save locks, unfinished transactions and conflict copies defer publication. These workspaces trigger event checks as well as periodic scans.

### RomM and AeroFoil

Set `ROMM_URL`, `ROMM_API_TOKEN_FILE` and the real Nintendo Switch `ROMM_PLATFORM_IDS` for your library. The token account owns the remote saves. An existing RomM registration and verified Title ID, ROM and slot mappings carry over from the migrated database. If a Title ID maps to multiple ROM records and no existing mapping identifies one, the worker skips it.

Set `AEROFOIL_URL`, `AEROFOIL_USERNAME`, `AEROFOIL_PASSWORD_FILE` and `AEROFOIL_PROFILE_ID` to enable the AeroFoil adapter. The optional Compose profile `bundled-aerofoil` is available for a separate AeroFoil container using `http://aerofoil:8465` from the app. Use an explicit `AEROFOIL_IMAGE` tag for a repeatable deployment. Set `SJ_SWITCHSAVE_ROMM_ENABLED=false` or `SJ_SWITCHSAVE_AEROFOIL_ENABLED=false` to disable either adapter while retaining its configuration.

## Migration, validation and release

- [Preview, migrate, cut over and roll back](docs/migration.md)
- [Protocol compatibility, upstream candidates and verification](docs/compatibility.md)
- [Release notes](CHANGELOG.md)
