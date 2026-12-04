# Deployment and client setup

## Docker Compose
Prepare writable directories for Common, JKSV and Eden, and any optional workspaces you enable. Give the configured `PUID` and `PGID` the necessary access. Use separate mount roots and keep Common and SQLite outside any client-writable DAV or Syncthing share.

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
```

Set the host mount paths in [`.env.example`](../.env.example) for your deployment. Compose uses a named volume for SQLite unless you provide an absolute `SJ_SWITCHSAVE_STATE_HOST_PATH`. The bundled dashboard listens on loopback by default at `http://127.0.0.1:8765`. To open it elsewhere, set the dashboard bind address, password file, and TLS certificate and key files in `.env`. Both TLS files must be supplied together. Manage the secret directory independently from the workspace and keep it readable by the container UID/GID.

The dashboard shows configured public DAV addresses, current heads, revision links and conflicts. Choose **Revision history** to download any stored ZIP. These downloads read Common and bypass the JKSV delivery directory. ZIPs include the stored JKSV metadata when that revision has it. Only ZIPs exported with a valid metadata template are guaranteed to have JKSV restore metadata. The download is staged on temporary storage. Size `SJ_SWITCHSAVE_TMP_SIZE` for the expected archive size.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/endpoints` | Configured DAV addresses with no credentials |
| `GET /api/games` | Central title and profile list |
| `GET /saves/<TITLE>/<PROFILE>` | Browser revision history |
| `GET /api/saves/<TITLE>/<PROFILE>` | Revision ancestry and conflicts in JSON |
| `GET /saves/<TITLE>/<PROFILE>/<REVISION>.zip` | Download an immutable revision, or use `head.zip` |
| `GET /saves/upload` | Open the manual ZIP upload form |
| `POST /api/save-upload` | Identify and import saves from a ZIP or folder and return history links |
| `GET /api/inventory` and `GET /api/status` | Workspace, worker and service status |
| `GET /healthz` | Application heartbeat |

Dashboard authentication also covers file access and operator APIs. Use **Sync now** to request one cycle, or configure the periodic interval. A persisted dashboard setting takes precedence over the initial interval and enable defaults. Set `SJ_SWITCHSAVE_SYNC_PAUSED=true` to override automatic and manual reconciliation without changing saved settings. DAV listeners are controlled separately.

The dashboard uses an offline English name catalogue indexed by Switch Title ID. Where there is no English name, it can display the Title ID. To add a regional release or a homebrew title, mount a JSON object such as `{"0100123412341234":"Example Game"}` and set `SJ_SWITCHSAVE_ENGLISH_TITLES_FILE` to the container path in `.env`. Restart the app after editing the file. Display names have no effect on RomM or save matching.

The bundled catalogue uses the US and UK English files from [TitleDB at d424690](https://github.com/blawar/titledb/tree/d424690446eec6f4484209b9a1c067c7f7511398). To rebuild it, run `python scripts/update-english-titles.py /path/to/titledb`. The data's [MIT license](../sj_switchsave/TITLEDB-LICENSE) is included.

## Upload a save from your browser

For the upload feature, keep the local image name from `.env.example` and start this checkout with `docker compose up -d --build --wait`. Select **Upload save** under **File access**, then choose a ZIP or a save folder. The dashboard identifies the game and player for every recognized save and links to its history. A game can be imported before you add it to RomM or connect a device.

- JKSV ZIPs and backup folders identify the game and player from their embedded metadata. Keep the hidden `.nx_save_meta.bin` file when copying a folder from the SD card.
- ZIPs downloaded from this checkout carry a game and player identifier even after you rename them. Older dashboard ZIPs can be recognized by their original download filename.
- For an emulator SD card, keep the original save layout when selecting or zipping the folder. Supported layouts include Eden's `save/account/<account>/<TITLE>/0` and `save/0000000000000000/<account>/<TITLE>`. The portable layout is `switch-exports/<TITLE>/<profile>/<game files>`. When selecting just a Title ID folder, the service also recognizes a profile subfolder already registered in the service. A save with just a Title ID uses the default profile.

Files that lack a recognizable game or save layout show an error. Choose the actual backup or save folder from the SD card so the game and player information is included. A first upload for that game and player creates a current version. Later uploads add to history. Identical saves reuse the same version.

Set `SJ_SWITCHSAVE_WEB_UPLOAD_MAX_BYTES` in `.env` to change the 256 MiB limit for the folder, the ZIP and its expanded save files. The dashboard shows the effective limit. Uploads are blocked while the service is paused.

The upload form posts to `/api/save-upload`. Use `application/zip` for a raw ZIP body, with an optional URL-encoded original filename in `X-Save-Filename`. The browser sends a folder as `application/vnd.sj-switchsave.folder` with a four-byte big-endian index length, a UTF-8 JSON array of `[relative path, size in bytes]` pairs and the file bytes in index order. Both forms use dashboard authentication when configured, a `Content-Length` header, and the current form token from `GET /saves/upload` in `X-CSRF-Token`. The JSON response has an `items` list of game identities, versions and history links. HTTP 201 means at least one new version was created. HTTP 200 means all saves already existed.

## Connect your clients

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

Use the [pinned NXSync release](../clients/nxsync/README.md). Set `SJ_SWITCHSAVE_NXSYNC_ROOT=/mnt/saves/nxsync`, its host mount, and `SJ_SWITCHSAVE_NXSYNC_DAV_PORT=9443`. Set the NXSync-specific TLS and bcrypt credential directory, account and allowed CIDR. The listener path defaults to `/remote.php/dav/files/<account>` and can be overridden to preserve an existing client path. Configure the full public URL separately so the dashboard can show it. Use a certificate the Switch trusts.

Set `SJ_SWITCHSAVE_NXSYNC_DEVICE_IDS` to the enrolled device IDs from the client configuration. `SWITCH-OLED` is the GameVaultOps compatibility default. Keep the client's `remote_root=NXSync`. A matching nonzero AccountUid must already be bound through JKSV. Existing clients keep their configured device IDs and the `GAMEVAULTOPS` publication branch. A stale or unrelated device head produces a conflict. Clear the root and DAV port to stop this channel.

For both listeners the allowed CIDR is evaluated against the TCP peer seen by the application. Some Docker hosts and proxies present a gateway address for every client. Restrict the published interface or firewall to the intended network, and test the observed peer and denied paths before allowing device traffic. The default host bind is loopback and the default DAV ports are dormant until configured.

### Syncthing, Eden and native layouts

Point a Syncthing send/receive share to the host directory mounted for each channel. For Eden use `user/save/account/<account>/<TITLE>/0` or the existing legacy account layout. The first observed Eden account maps to the configured default logical profile. Additional account directories receive distinct profiles. Existing device and account mappings take precedence. The primary default should refer to the same player across clients. Set `SJ_SWITCHSAVE_EDEN_ENABLED=false` to disable Eden.

On a Mac, add the emulator's writable save folder to Syncthing and share it with the Docker host's Syncthing peer. Set both peers' folders to **Send & Receive** so they can send your progress to the host and receive a newer save from the host. If the emulator uses a different layout, share a portable export folder and restore the downloaded save from within the emulator.

On Android, check that Syncthing can open and update the emulator's actual save folder. If Android restricts access, check whether the emulator offers a user-accessible save location or an export folder. An emulator with a different layout can use the portable export folder described below if it can export compatible raw save files. A backup in an export folder may still need to be restored through the emulator.

For portable native exports set `SJ_SWITCHSAVE_SWITCH_EXPORTS_ROOT=/mnt/saves/switch-exports` and arrange files as `<TITLE>/<logical-profile>/<game files>`. For Peanuts Native configure its dedicated root and `SJ_SWITCHSAVE_PEANUTS_NATIVE_BINDINGS` as comma-separated `TITLE:profile` entries. Keep native control files in place. In the Syncthing folder's ignore preferences, exclude `.gamevaultops-publish-*`, `.sj-switchsave-publish-*` and `.sj-switchsave-previous-*` so peer devices receive the active save paths. Close the game normally before uploading or restoring. Active save locks, unfinished transactions and conflict copies defer publication. These workspaces trigger event checks as well as periodic scans.

### Import from iCloud Drive

If an emulator or native port on your iPhone, iPad, or Mac puts its saves in iCloud Drive, configure an [Rclone iCloud Drive remote](https://rclone.org/iclouddrive/) and copy that folder to your Docker host. Run Rclone separately from SJ SwitchSave.

```sh
rclone copy "icloud:Your Save Folder" ./icloud-import
```

Use the downloaded files in an existing SJ SwitchSave workspace with the matching layout. For example, put compatible raw save files in the portable export layout `<TITLE>/<logical-profile>/<game files>`. The copy is a read-only operation on iCloud Drive.

### RomM and AeroFoil

Set `ROMM_URL`, `ROMM_API_TOKEN_FILE` and the real Nintendo Switch `ROMM_PLATFORM_IDS` for your library. The token account owns the remote saves. An existing RomM registration and verified Title ID, ROM and slot mappings carry over from the migrated database. If a Title ID maps to multiple ROM records and no existing mapping identifies one, the worker skips it.

On the device, enable save sync in a RomM client that supports the chosen emulator and can access its saves. Match the RomM account, game, and slot used by SJ SwitchSave. A fresh setup uses `autosave` for the default profile and `autosave-<profile>` for other profiles. Existing mappings take precedence. You can check the Android emulator and save-folder requirements in the [Argosy save sync guide](https://github.com/rommapp/argosy-launcher/wiki/Save-Sync).

Set `AEROFOIL_URL`, `AEROFOIL_USERNAME`, `AEROFOIL_PASSWORD_FILE` and `AEROFOIL_PROFILE_ID` to enable the AeroFoil adapter. The optional Compose profile `bundled-aerofoil` is available for a separate AeroFoil container using `http://aerofoil:8465` from the app. Use an explicit `AEROFOIL_IMAGE` tag for a repeatable deployment. Set `SJ_SWITCHSAVE_ROMM_ENABLED=false` or `SJ_SWITCHSAVE_AEROFOIL_ENABLED=false` to disable either adapter while retaining its configuration.
