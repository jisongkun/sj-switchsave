# Compatibility and verification

The server baseline is GameVaultOps `0.1.06` at `0be599ebce19a19631b917998523166127adc6d2`. Acceptance tests use temporary accounts and mounts. Checks against production formats use private read-only copies with networking disabled in the staging application.

## Channels

| Channel | Version or contract | Evidence for SJ SwitchSave 0.2.0 | Remaining device checks |
| --- | --- | --- | --- |
| Built-in JKSV WebDAV | JKSV [12.02.2025](https://github.com/J-D-K/JKSV/releases/tag/12%2F02%2F2025), WsgiDAV 4.4.1, Cheroot 11.1.2 | HTTPS, Basic auth, `PROPFIND`, `MKCOL`, upload, GET, HEAD, MOVE, DELETE, incomplete uploads and persistence. Checked 21 real JKSV inputs and generated 21 validated restore ZIPs from an isolated migrated copy. | A new real JKSV client upload and in-game restore against SJ SwitchSave. |
| Built-in NXSync HTTPS WebDAV | [NXSync v0.30.12-rc2](https://github.com/Daedalus9/NXSync/releases/tag/v0.30.12-rc2), [pinned client code](https://github.com/Daedalus9/NXSync/blob/v0.30.12-rc2/source/nextcloud_client.cpp) | Replayed the exact checksum request over HTTPS and verified the response against saved bytes. Tests cover conditional writes, incorrect and incomplete uploads, authentic account binding, stock ZIP layout, conflicting parents and a stale valid head. One real NXSync ZIP and its mutable and immutable indices passed CRC, archive and payload SHA-256, identity and AccountUid checks. | A new full Switch-console backup and restore against this version of SJ SwitchSave. Stock hardware acceptance on the old service is recorded in [the client pin](../clients/nxsync/README.md). |
| Syncthing and native exports | [Syncthing 2.1.7](https://github.com/syncthing/syncthing/releases/tag/v2.1.7) | Two Linux Docker peers round-tripped save bytes from the device-side directory into Common and back. Tests cover two stable observations, active lease, file conflicts, transaction recovery, event wakeups and Peanuts-specific layouts. | Port-specific gameplay restore for each Android device. |
| Eden folder | Existing account and legacy directory layouts | Tests cover per-account identity, stable scan, different saves in the same title, unpublished local changes and guarded writeback. | Play and restore on the installed Eden build. |
| RomM Client API | [RomM 5.4.1](https://github.com/rommapp/romm/releases/tag/5.4.1) | Tests verify registration reuse, scoped negotiation, first synchronization, files, slot and ROM mappings, deduplication, HTTP 409 and isolation from other local channels when RomM is unavailable. Migrated rows were checked against the real snapshot. The pinned server source verifies the conditional save and cleanup flags. | An upload and download using a disposable account on the deployment's RomM instance. |
| AeroFoil / CyberFoil | Existing SJ SwitchSave save endpoints | Adapter tests cover upload, download, profile configuration and repeated synchronization. The adapter can be disabled. | End-to-end validation against the chosen AeroFoil and CyberFoil builds. |

NXSync sends `OC-Checksum: SHA256:<digest>`, `OC-Total-Length` and `X-Hash: sha256`. The server calculates the hash of the staged data, refuses a mismatch before publishing the file and returns `X-Hash-SHA256` with 201 or 204. A 2xx status alone cannot satisfy this client. The revision written by the Switch is checked against the archive and against the previous accepted ancestry. Account UIDs come from actual JKSV metadata. Indices and SHA-256 validate identity and integrity within the authenticated workspace.

## Browser imports in this checkout

Automated checks cover JKSV ZIP and copied-folder identity, uploads of multiple games in a supported emulator save tree, re-importing renamed dashboard downloads, duplicate files across repeated uploads, and rejection of unrecognized or oversized inputs. Chrome testing used disposable ZIPs and folders plus history navigation and download. The supported folder layouts are listed in the [setup guide](setup.md#upload-a-save-from-your-browser).

## Open-source components and alternatives

| Project | License and version checked | Read, write and integrity findings | Decision |
| --- | --- | --- | --- |
| [WsgiDAV](https://github.com/mar10/wsgidav/releases/tag/v4.4.1) and [Cheroot](https://github.com/cherrypy/cheroot) | MIT 4.4.1 and BSD-3-Clause 11.1.2 | Filesystem provider supports standard DAV methods. Cheroot provides TLS. The service adds isolated Basic/bcrypt authentication, atomic file writes and the independently computed NXSync header. Tested with actual HTTP requests. | Bundled. |
| [rclone serve webdav](https://rclone.org/commands/rclone_serve_webdav/) | MIT [1.76.0](https://github.com/rclone/rclone/releases/tag/v1.76.0) | Supports user/password, htpasswd, TLS and a base path. In disposable Docker an authenticated NXSync-shaped PUT returned 201 without `X-Hash-SHA256`. | Suitable as a general transport, excluded from the NXSync path. |
| [Nextcloud](https://github.com/nextcloud/server/releases/tag/v35.0.3) | AGPL-3.0 35.0.3 | Earlier isolated integration verified the SHA-256 response with both user storage and local external storage. Its [DAV API](https://docs.nextcloud.com/server/latest/developer_manual/client_apis/WebDAV/basic.html) supports authenticated listing and file I/O. | Compatible candidate. Deployment uses built-in DAV to avoid another server. |
| [Syncthing](https://github.com/syncthing/syncthing) | MPL-2.0 2.1.7 | Peer identities, authenticated REST configuration, bidirectional folders and [conflict copies](https://docs.syncthing.net/users/syncing.html). The real peer transfer and Common publication were checked with isolated folders. | Retain as file transport. |
| [RomM](https://github.com/rommapp/romm) | AGPL-3.0 5.4.1 | Authenticated Client API negotiates device/ROM/slot operations and supplies server hashes and conditional write protection. The [pinned save endpoint](https://github.com/rommapp/romm/blob/5.4.1/backend/endpoints/saves.py) also controls server retention. | Retain as optional API adapter. |
| [rommsync-nx](https://github.com/armaatus/rommsync-nx/tree/v1.0.0-rc2) | MIT v1.0.0-rc2 | Its [interop notes](https://github.com/armaatus/rommsync-nx/blob/v1.0.0-rc2/docs/INTEROP.md) describe RomM-backed emulator file sync. Review only. | No independent protocol adapter in this release. |

## Reproduce the checks

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests
python scripts/compose-smoke.py
PYTHONPATH=. python scripts/syncthing-smoke.py
```

The Compose smoke test builds a named disposable project, starts with both DAV listeners off, enables them individually and together, tests HTTPS and authentication, verifies a stable JKSV import and ZIP download, then restarts the service and reads back the persisted files and head. The build and automation were exercised on arm64 Docker Desktop. The linux/amd64 image and its Python suite were tested through emulation.

The real GameVaultOps copy contained 78 immutable revisions, 3 profile bindings, 62 replica records, 50 RomM links and 2,086 sync runs. Preview, apply and repeat verification passed. Recovery checked 20 missing JKSV templates against the registered backups and added 20 detached metadata files. Original database rows and Common files were compared against the source. In disconnected containers, the original and migrated images both read the same 57 title/profile heads. A simulated interrupted publication left the source intact and allowed a retry. The test copied the complete Common Store and database, the 21 registered JKSV inputs and one NXSync archive plus its indexes. Full live workspace capture, production cutover and console-side revalidation are separate checks.
