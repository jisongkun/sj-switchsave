# SJ SwitchSave consolidation

SJ SwitchSave owns one Common Store and one synchronization worker. The migration source is GameVaultOps 0.1.06 at `0be599ebce19a19631b917998523166127adc6d2`. Preserve the existing SJ SwitchSave clients and the imported GameVaultOps identity, history and slot contracts.

Compose runs the application with its own general DAV listener for JKSV and a separate HTTPS listener for NXSync. Each listener has a dedicated workspace and credential. WsgiDAV handles ordinary methods. NXSync retains its Nextcloud-compatible path, independently hashed PUT/GET, and its version and identity checks in the worker. Reusing a separate Nextcloud server adds a deployment dependency. Reusing the maintained WsgiDAV stack inside the image keeps the protocol and deployment local to this repository.

Syncthing supplies files through configured roots. RomM and AeroFoil are configured outbound clients. Use environment and mounted secret references for deployment values. Show the import endpoints and read-only revision downloads in the dashboard. Fix the verified NXSync release tag and checksums, and document the evidence for each client build.

Migrate offline into a separate target. Copy the database, Common Store and requested workspaces, validate paths, rows, refs and bytes, and retain old data for rollback. The migrated database selects its original hash domain and RomM identity. Operational values and production backups stay outside the repository.
