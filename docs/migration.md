# GameVaultOps 0.1.06 migration

The source baseline is GameVaultOps `0.1.06` at `0be599ebce19a19631b917998523166127adc6d2`. The migrator installs one source snapshot into an empty destination.

## Rehearse with offline copies

Collect a consistent offline copy of the SQLite state, Common Store, and each client workspace from the same backup point. Use filesystem snapshots or briefly quiesce every writer during backup. Retain the original Compose inputs, deployment configuration, TLS and credential references, and device and service mappings with that backup. Use read-only copies as migration input and separate test credentials for network checks.

```sh
python -m sj_switchsave.migrate \
  --source-is-offline-snapshot \
  --source-state /srv/backup/gamevaultops/state \
  --source-common /srv/backup/gamevaultops/common \
  --workspace jksv=/srv/backup/gamevaultops/jksv \
  --workspace emulator=/srv/backup/gamevaultops/eden \
  --workspace nxsync=/srv/backup/gamevaultops/nxsync \
  --destination /srv/migrations/switchsave
```

The command defaults to preview. Rerun with `--apply` to install the verified output. Include any native workspace with another `--workspace NAME=PATH`. The destination parent must already exist. Linux and macOS use an atomic no-replace rename to publish the validated output. Select a new destination when validating a new backup or after serving traffic from a prior output.

If preview reports missing legacy JKSV format files, supply the offline JKSV workspace and repeat with `--recover-jksv-templates`. Recovery reads each registered backup, checks its Title ID and AccountUid against the existing binding, and adds the missing format sidecar in the output. The receipt lists the SHA-256 of each recovered sidecar. A missing or mismatched backup still blocks recovery. Apply the same option during preview, apply and repeated verification.

The result includes `state/sj-switchsave.sqlite3`, `common/`, `workspaces/<NAME>/` and `migration.json`. The tool compares the full logical SQLite rows and copied file hashes, checks SQLite integrity and validates Common payload hashes, references, replica links and JKSV metadata. It rejects a missing head, inconsistent bindings and changed input. The legacy content hash domain is recorded in SQLite so existing revisions and hashes remain valid. Rerunning against the same unchanged output verifies it instead of replacing it. An interrupted process before publication leaves the destination untouched. Power-loss durability remains unverified.

After verifying the receipt, give the runtime UID/GID write access to the copied runtime directories. Point host mount variables at the resulting directories. Recreate any configured mount ID's original relative layout, including saved RomM and NXSync mappings. Keep DAV and other clients disconnected for the first launch and set `SJ_SWITCHSAVE_SYNC_PAUSED=true`. Confirm heads and history in the dashboard and download a test revision. Enable the networking on isolated workspaces one channel at a time and compare the imported files and round-tripped archives before taking over.

## Production cutover

1. Prepare the image, configuration and acceptance checklist. Record the old and new service versions, endpoint URLs, mount identities and account mappings.
2. Pause the old worker and prevent old DAV, Syncthing and other writers from updating the dataset. Confirm no write is active. Take and verify the final consistent backup. Preserve the stopped service and its data for rollback.
3. Run a fresh preview and apply from that backup to an unused destination. Use the same device ID and token account or an explicitly verified equivalent when reconnecting RomM. Start the new stack paused, with remote writes blocked, and verify the data, certificate and path configuration.
4. Switch clients and expose only the new writer. Enable the worker after confirming that the old writer is inactive. Verify health, one no-op cycle, one test backup and restore, and document status for each enabled channel.
5. Retire the old service after acceptance and operator authorization. Keep its recovery materials through the rollback window.

## Rollback

Stop the new writer and close its client ingress before reopening the old service. Snapshot the new data if it accepted any writes. Restore the old Compose inputs, credentials and endpoints against the preserved old data. Verify SQLite, the selected heads and representative ZIPs before enabling synchronization. Reconcile saves created after the cutover as a separate import from the new snapshot. Leave the old backup protected until that comparison is complete.

## Select or export an existing revision

Use the history page to identify the revision. Pause the scheduled worker before manual head changes, then use the shell in the application container.

```sh
docker compose exec app python -m sj_switchsave select-head 0100123412341234 \
  '<revision-id>' --profile-id switch-default
docker compose exec app python -m sj_switchsave jksv-export 0100123412341234 \
  --profile-id switch-default --revision-id head --output-name rollback-verified.zip
```

The old revision remains in Common after selection. Verify the ZIP and review outstanding conflicts before resuming remote writes.
