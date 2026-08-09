# Session handoff — 2026-08-09

## Current objective

Build a small, centralized Nintendo Switch save manager that keeps the newest
file-level save available to Switch hardware and emulators, while coordinating
RomM through its API.

## Confirmed product decisions

- Product and future repository name: **SJ SwitchSave** / `sj-switchsave`.
- Current version: `0.1.01`.
- JKSV must remain supported and is the user's **primary Switch workflow**.
- AeroFoil/CyberFoil is an optional additional API channel; it does not replace
  JKSV or remove any JKSV behavior.
- Eden uses its native save-directory structure and is expected to reach the
  mounted emulator folder through an external file-sync tool such as Syncthing.
- RomM is a real bidirectional API synchronization endpoint, not merely a copy.
- A versioned Common Store is the source of coordination and history.
- Normal conflict resolution uses the newest reliable source timestamp while
  retaining immutable revisions. The one-time JKSV golden import was not a
  permanent precedence rule.
- Saves whose Title ID is not yet present in RomM remain pending and are linked
  after the game appears in RomM.
- UI and documentation are English and portable. Deployment-specific paths,
  hosts, usernames, and secrets belong in environment variables, not source.
- This repository is save-related only. ROM conversion, ROM metadata, box art,
  and Tianma/RomM library maintenance remain outside this project.

## Implemented channels

1. JKSV/WebDAV: primary import/export channel; supports ZIP and unpacked
   backups, preserves AccountUid-based identity, and never overwrites existing
   backups.
2. AeroFoil/CyberFoil: optional API adapter using the upstream save-list,
   upload, and download endpoints with content-hash deduplication.
3. Eden/Syncthing: file-level adapter over an externally synchronized Eden save
   root.
4. RomM: Title-ID matching and API-level bidirectional save synchronization,
   including a pending queue for games absent from the RomM library.

## Important files

- `README.md`: complete English setup and usage guide.
- `.env.example`: portable configuration template.
- `docker-compose.yml`: main service and optional bundled AeroFoil profile.
- `sj_switchsave/sync.py`: channel adapters and synchronization logic.
- `sj_switchsave/store.py`: versioned Common Store and SQLite state.
- `sj_switchsave/app.py`: web UI, API, configuration, and process entry points.
- `tests/`: unit and fake-AeroFoil integration coverage.

## Verified state

- `python3 -W error::ResourceWarning -m unittest discover -s tests -q` passed
  all 24 tests.
- Docker Compose configuration validation passed.
- Docker image `sj-switchsave:test` built successfully.
- A temporary container returned `{"status":"ok","version":"0.1.01"}` and
  its temporary resources were removed.
- `/Users/shinji/Developer/ChineseRomDAT` has no uncommitted changes from this
  extraction.
- `/Users/shinji/Developer/SJ-SwitchSave` is not yet initialized as a Git
  repository and has not been published to GitHub.

## Safe next steps

1. Review this handoff and `README.md`; do not redesign away the JKSV-primary
   decision.
2. When requested, initialize a new Git repository and publish the public repo
   as `sj-switchsave`.
3. When requested, deploy it to fnOS using generic Docker directories and
   environment variables, then verify every configured channel end to end.
4. For server-specific facts, consult the `sjopswiki` repository. Retrieve
   secrets through the documented secret-manager workflow and never commit or
   echo them.

