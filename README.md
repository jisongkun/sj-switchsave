# SJ SwitchSave

SJ SwitchSave is a self-hosted Nintendo Switch save coordinator. It keeps a
versioned central save store synchronized with four independent channels:

- **JKSV + WebDAV** — the primary Switch backup and restore workflow.
- **AeroFoil + CyberFoil** — an optional API-level Switch backup and restore
  workflow.
- **Eden + Syncthing** — file-level emulator synchronization.
- **RomM** — API-level save synchronization and library matching.

The project does not include ROM management, ROM conversion, metadata scraping,
or game downloads. It is an independent save-management service.

> **Status:** `0.1.01` alpha. Back up existing saves before testing restore
> workflows. Automatic deletion propagation is intentionally disabled.

## How it works

```text
JKSV on Switch ── WebDAV ── JKSV folder ───────┐
                                                │
CyberFoil on Switch ── API ── AeroFoil ─────────┤
                                                ▼
                                      SJ SwitchSave
                                      Common Store
                                      immutable revisions
                                      current head + conflicts
                                         │             │
                                         │             │
                                    RomM API      Eden save folder
                                                       │
                                                    Syncthing
```

Syncthing and WebDAV only transport files. SJ SwitchSave decides which content
is new, records immutable revisions, detects conflicts, and publishes the
selected central head to the other channels.

### Synchronization identity

Every save is identified by:

```text
platform + Title ID + logical profile
```

- The platform is currently `switch`.
- Title ID is the 16-character Switch Application ID, such as
  `0100123412341234`.
- A logical profile prevents saves belonging to different Switch users from
  being mixed.

JKSV Account saves are mapped using the real `AccountUid` stored in
`.nx_save_meta.bin`. Device saves use a separate `switch-device` profile.
AeroFoil currently maps one configured AeroFoil account to one logical profile.

## Quick start with Docker Compose

### 1. Prepare host directories

Create three persistent directories on the Docker host:

```bash
mkdir -p /srv/sj-switchsave/common-switch
mkdir -p /srv/sj-switchsave/jksv
mkdir -p /srv/sj-switchsave/eden
```

The container user must be able to read and write these directories. Set
`PUID` and `PGID` in `.env` to the owner IDs used by your NAS or Linux host.

### 2. Create the environment file

```bash
cp .env.example .env
```

At minimum, change these paths:

```dotenv
SJ_SWITCHSAVE_COMMON_SWITCH_HOST_PATH=/srv/sj-switchsave/common-switch
SJ_SWITCHSAVE_JKSV_HOST_PATH=/srv/sj-switchsave/jksv
SJ_SWITCHSAVE_EMULATOR_HOST_PATH=/srv/sj-switchsave/eden
```

Then configure RomM and/or AeroFoil using the sections below. Do not commit the
resulting `.env` file.

### 3. Start the service

When using an existing AeroFoil server:

```bash
docker compose up -d --build
```

To start the optional bundled AeroFoil container as well:

```bash
docker compose --profile bundled-aerofoil up -d --build
```

Open:

- SJ SwitchSave: `http://<docker-host>:8765`
- Bundled AeroFoil: `http://<docker-host>:8465`
- Health check: `http://<docker-host>:8765/healthz`

The page refreshes every five seconds. Use **Sync now** for an immediate cycle
or change the automatic sync interval on the page.

## JKSV setup — primary Switch channel

SJ SwitchSave does not implement WebDAV. Run any WebDAV server that exposes the
host directory configured by `SJ_SWITCHSAVE_JKSV_HOST_PATH`, then configure
JKSV to use that WebDAV location.

A typical JKSV configuration file is:

```text
sd:/config/JKSV/webdav.json
```

Example:

```json
{
  "origin": "https://webdav.example.net",
  "basepath": "/switch-saves",
  "username": "your-webdav-user",
  "password": "your-webdav-password"
}
```

Requirements:

- Enable JKSV ZIP exports for remote backups.
- The WebDAV base path must resolve to the configured JKSV host directory.
- Upload at least one real JKSV backup for each Switch user/game combination.
  Its `.nx_save_meta.bin` supplies the reliable Title ID, AccountUid, save type,
  and restore template.
- After SJ SwitchSave publishes a new restore ZIP, fully exit and reopen JKSV.
  JKSV reads the remote listing at startup and may not show server-side changes
  immediately.

The service supports both current JKSV ZIP files and unpacked JKSV backup
directories. Generated restore files are named
`SJ-SwitchSave-latest-<revision>.zip` and are placed in the real game directory
previously observed from JKSV. Existing backups are never overwritten.

## AeroFoil and CyberFoil setup — optional API channel

CyberFoil Save Sync only works with a compatible AeroFoil server. SJ SwitchSave
uses AeroFoil's native save endpoints instead of replacing or modifying
CyberFoil:

- `GET /api/saves/list`
- `POST /api/saves/upload/<title_id>`
- `GET /api/saves/download/<title_id>/<save_id>.zip`

Configure `.env`:

```dotenv
AEROFOIL_URL=http://aerofoil:8465
AEROFOIL_USERNAME=admin
AEROFOIL_PASSWORD=replace-with-a-strong-password
AEROFOIL_PROFILE_ID=switch-default
```

For an external AeroFoil server, replace `AEROFOIL_URL` with its reachable URL.
The AeroFoil account must have both **Shop** and **Backup** access. The bundled
Compose profile creates or updates the configured account as an AeroFoil admin,
which includes backup access; after initial setup you may create a narrower
dedicated account in AeroFoil and update `.env`.

In CyberFoil, configure the same AeroFoil URL, username, and password. CyberFoil
can upload the selected user's local saves and manually restore any version
published by SJ SwitchSave.

Important current limitation: a CyberFoil save ZIP contains the raw save tree
but does not carry JKSV's `.nx_save_meta.bin`. One SJ SwitchSave instance
therefore maps one configured AeroFoil account to one logical profile. Do not
use the same AeroFoil credentials for multiple Switch users unless they are
intentionally sharing one save profile.

## Eden and Syncthing setup

Syncthing is external to SJ SwitchSave. Synchronize Eden's save root to the host
directory configured by `SJ_SWITCHSAVE_EMULATOR_HOST_PATH`, then mount that
directory into the container.

Supported layouts include:

```text
user/save/account/<profile-id>/<title-id>/0/
user/save/0000000000000000/<profile-id>/<title-id>/
```

SJ SwitchSave waits for the observed directory size and modification time to be
stable across two scans before importing it. This prevents partially received
Syncthing transfers from becoming central revisions.

Do not point Syncthing at the Common Store. Syncthing should transport only the
native Eden directory; the Common Store belongs exclusively to SJ SwitchSave.

## RomM setup

Configure a RomM API token and the numeric RomM platform ID for Nintendo Switch:

```dotenv
ROMM_URL=https://romm.example.net
ROMM_PLATFORM_IDS=2
ROMM_API_TOKEN=replace-with-a-romm-api-token
```

The platform ID is a RomM database ID, not a Switch Title ID. Find it in your
RomM platform list or API output; do not assume it is always `2`.

SJ SwitchSave expects a RomM release that provides the device/save-sync API used
by these endpoints:

```text
POST /api/devices
POST /api/sync/negotiate
GET  /api/saves/<save_id>/content
POST /api/saves
```

RomM games are matched using a 16-character Switch Title ID found in the ROM
record's filename, path, or display name. If RomM does not yet contain a game,
the save remains safely in the Common Store and is shown as waiting. It will be
linked automatically after the game is added to RomM.

## Environment variables

### Host and container

| Variable | Default | Purpose |
| --- | --- | --- |
| `SJ_SWITCHSAVE_COMMON_SWITCH_HOST_PATH` | required | Host directory for immutable central revisions |
| `SJ_SWITCHSAVE_JKSV_HOST_PATH` | required | Host directory exposed to JKSV through WebDAV |
| `SJ_SWITCHSAVE_EMULATOR_HOST_PATH` | required | Host copy of the Eden save root |
| `SJ_SWITCHSAVE_PORT` | `8765` | Published web port |
| `SJ_SWITCHSAVE_IMAGE` | `sj-switchsave:0.1.01` | Local/container image name |
| `PUID` / `PGID` | `1000` / `1000` | Container process ownership |
| `TZ` | `UTC` | Container timezone |
| `SJ_SWITCHSAVE_MIN_FREE_BYTES` | `1073741824` | Disable writes below this free-space threshold |
| `SJ_SWITCHSAVE_SYNC_ENABLED` | `true` | Initial automatic-sync state for a new database |
| `SJ_SWITCHSAVE_FILE_INTERVAL_SECONDS` | `60` | Initial interval, clamped to 15–86400 seconds |
| `SJ_SWITCHSAVE_DEFAULT_PROFILE_ID` | `switch-default` | Default logical Switch profile |

When running without Compose, the in-container roots can be changed with
`SJ_SWITCHSAVE_COMMON_SWITCH_ROOT`, `SJ_SWITCHSAVE_JKSV_ROOT`,
`SJ_SWITCHSAVE_EMULATOR_ROOT`, and `SJ_SWITCHSAVE_STATE_ROOT`.

### Web access

| Variable | Default | Purpose |
| --- | --- | --- |
| `SJ_SWITCHSAVE_WEB_USERNAME` | `admin` | Basic Auth username |
| `SJ_SWITCHSAVE_WEB_PASSWORD` | empty | Basic Auth password |
| `SJ_SWITCHSAVE_WEB_PASSWORD_FILE` | empty | Password secret-file path |

Configure exactly one password source. If neither is configured, the web UI is
anonymous and should only be exposed on a trusted LAN or private overlay
network.

### AeroFoil

| Variable | Default | Purpose |
| --- | --- | --- |
| `AEROFOIL_URL` | empty | AeroFoil base URL |
| `AEROFOIL_USERNAME` | empty | AeroFoil account with Shop and Backup access |
| `AEROFOIL_PASSWORD` | empty | Direct password source |
| `AEROFOIL_PASSWORD_FILE` | empty | Password secret-file path |
| `AEROFOIL_PROFILE_ID` | default profile | Logical profile mapped to this account |
| `AEROFOIL_IMAGE` | `luketanti/aerofoil:latest` | Bundled AeroFoil image |
| `AEROFOIL_PORT` | `8465` | Bundled AeroFoil published port |
| `AEROFOIL_SECRET_KEY` | empty | Persistent AeroFoil Flask session secret |

### RomM

| Variable | Default | Purpose |
| --- | --- | --- |
| `ROMM_URL` | empty | RomM base URL |
| `ROMM_PLATFORM_IDS` | empty | Comma-separated numeric RomM platform IDs |
| `ROMM_API_TOKEN` | empty | Direct token source |
| `ROMM_API_TOKEN_FILE` | empty | Token secret-file path |
| `SJ_SWITCHSAVE_ROMM_DEVICE_NAME` | `SJ SwitchSave` | Device name registered in RomM |

For both passwords and API tokens, secret files are recommended in production.
Configure the direct value or the corresponding `_FILE` variable, never both.

## Conflict and version policy

SJ SwitchSave normalizes every endpoint payload into the same raw directory
tree and calculates a SHA-256 content hash.

- Identical hashes are deduplicated even when ZIP names or timestamps differ.
- A source timestamp more than 120 seconds newer than the current head becomes
  the new head.
- Clearly older content is retained as history but does not replace the head.
- Different content with missing, implausible, or close timestamps becomes an
  explicit conflict; neither side is silently discarded.
- Deleting an endpoint backup does not delete Common Store history and does not
  propagate a delete to other endpoints.

Timestamp sources are endpoint-specific:

- JKSV: metadata timestamp, with payload mtime fallback.
- AeroFoil: server version creation time.
- Eden: newest payload file mtime after Syncthing stability checks.
- RomM: API `updated_at` value.

## Common Store layout

```text
common-switch/
  <title-id>/
    <profile-id>/
      revisions/
        <revision-id>/
          data/
          manifest.json
          format/                 # JKSV metadata template when available
      refs/
        head.json
```

Revision directories are immutable. SQLite stores indexes, endpoint links,
settings, conflicts, and job history; it is not the only copy of save payloads.

## Web UI and API

The web UI displays:

- service, SQLite, inventory, and background-worker health;
- automatic-sync controls and last run status;
- mount and endpoint availability;
- game/profile heads and their JKSV, AeroFoil, Eden, and RomM state;
- pending RomM games, failures, and conflicts.

Available service endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /healthz` | Unauthenticated process health check |
| `GET /` | Service monitor |
| `GET /api/status` | Combined JSON service status |
| `GET /api/inventory` | Latest environment inventory |
| `GET /api/games` | Central game/profile list |
| `POST /api/sync-now` | Start one synchronization cycle |
| `POST /api/rescan` | Refresh environment inventory |
| `POST /api/settings` | Update automatic-sync settings |

All non-health endpoints use Basic Auth when a web password is configured.
State-changing web requests also require the page's CSRF token.

## Command-line operations

Run commands inside the container:

```bash
docker compose exec app python -m sj_switchsave --help
```

Useful commands:

```bash
# Read-only environment inventory; do not store the snapshot
docker compose exec app python -m sj_switchsave inventory --no-store --pretty

# Show central heads
docker compose exec app python -m sj_switchsave list-games

# Import a specific JKSV ZIP or directory
docker compose exec app python -m sj_switchsave jksv-import \
  '/mnt/saves/jksv/<game>/<backup>.zip' \
  --profile-id switch-default

# Export a central head to the observed JKSV game directory
docker compose exec app python -m sj_switchsave jksv-export \
  0100123412341234 \
  --profile-id switch-default \
  --revision-id head \
  --output-name manual-restore.zip
```

`jksv-golden` is a one-time migration command. It makes explicitly selected
JKSV backups the baseline for that operation only, then returns to normal
newest-wins/conflict behavior. Do not use it for routine synchronization.

## Backup and upgrade

Back up both:

1. The Common Store host directory.
2. The `sj-switchsave-state` Docker volume containing SQLite.

The JKSV, Eden, AeroFoil, and RomM copies are endpoint replicas; they are not a
replacement for the Common Store backup.

To update a source checkout:

```bash
git pull --ff-only
docker compose build --pull app
docker compose up -d
```

When using bundled AeroFoil:

```bash
docker compose --profile bundled-aerofoil pull aerofoil
docker compose --profile bundled-aerofoil up -d
```

## Troubleshooting

### CyberFoil does not show the Saves section

- Confirm CyberFoil is connected to AeroFoil, not directly to RomM or SJ
  SwitchSave.
- Confirm the AeroFoil account has both Shop and Backup access.
- Confirm `GET /api/saves/list` succeeds with the same credentials.
- Disable CyberFoil legacy Remote mode.

### A published JKSV backup is not visible

Fully exit and reopen JKSV so that it reloads the WebDAV listing. Confirm that
the game/user has previously uploaded a real backup; without its metadata
template, SJ SwitchSave will not fabricate a restore archive.

### An Eden save never imports

- Confirm Syncthing has completed the transfer.
- Check that the mounted directory begins at Eden's expected `user/save` root.
- Check ownership and free space.
- Resolve Syncthing conflict files before treating either copy as canonical.

### A save is waiting for RomM

The Common Store is working correctly, but no RomM game record contains the
same Title ID. Add or rename the RomM game so the record includes its Title ID,
then run **Sync now**.

### A sync cycle is `partial`

Inspect `/api/status` and the container logs. A partial cycle keeps successful
revisions and reports failed adapters; it does not roll back good endpoint
work.

## Development

The runtime has no third-party Python dependencies. Run the test suite with:

```bash
python3 -m unittest discover -s tests -v
```

Validate the Compose model with:

```bash
cp .env.example .env
docker compose config
```

## License

MIT. See [LICENSE](LICENSE).

CyberFoil, AeroFoil, JKSV, Eden, Syncthing, and RomM are independent projects
and are not bundled except for the optional upstream AeroFoil container image
declared in Docker Compose.

Upstream projects:

- [CyberFoil](https://github.com/luketanti/CyberFoil)
- [AeroFoil](https://github.com/luketanti/AeroFoil)
- [JKSV](https://github.com/J-D-K/JKSV)
- [Syncthing](https://github.com/syncthing/syncthing)
- [RomM](https://github.com/rommapp/romm)
