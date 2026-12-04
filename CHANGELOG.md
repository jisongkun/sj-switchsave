# Changelog

## Unreleased

- Displays English game names by Switch Title ID in the dashboard, revision history and upload results.
- Adds browser uploads that identify JKSV backups, dashboard ZIPs and supported SD card or emulator save folders. New games can be imported directly into save history.
- Documents bidirectional Syncthing folders on macOS and importing Apple device saves from iCloud Drive with Rclone.

## 0.2.0

- Integrates GameVaultOps 0.1.06 Switch exports, Peanuts Native, NXSync revision handling and RomM Client API negotiation into the SJ SwitchSave worker.
- Ships authenticated JKSV WebDAV and a separate NXSync HTTPS WebDAV listener in the Docker image. Select mounts, published URLs, TLS inputs and enabled adapters in `.env`.
- Keeps the existing JKSV directory/ZIP, Eden and AeroFoil/CyberFoil channels. Checks Eden replicas immediately before writeback and isolates secondary Eden accounts.
- Adds dashboard links for file endpoints and ZIP downloads, with revision history and conflicts visible per logical profile.
- Adds a previewable, repeatable offline migration and cutover procedure. Preserves legacy Common hashes, version references, account bindings and RomM mappings. Optional JKSV template recovery validates metadata from the registered backup and preserves existing revision files.
- Pins NXSync v0.30.12-rc2 and the verified installer digest. Records hardware evidence for the optional compatibility build separately.

Review the [compatibility matrix](docs/compatibility.md) before a production cutover.
