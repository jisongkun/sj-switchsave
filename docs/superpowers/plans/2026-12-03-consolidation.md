# SJ SwitchSave consolidation implementation plan

> Execute by Superpowers subagent-driven development with Terra implementation agents.

**Goal** — Run GameVaultOps 0.1.06 and SJ SwitchSave capabilities through the SJ SwitchSave image.

**Architecture** — One Python application and worker, existing SQLite and filesystem storage, independent DAV listeners, and an offline migration CLI.

**Spec** — [Consolidation design](../specs/2026-12-03-consolidation.md)

## Tasks

- [x] Port file synchronization, native layouts, event scans and NXSync reconciliation. Preserve RomM registration, links, slot semantics and version hashes. Exercise real protocol-shaped requests, deduplication, divergence and existing SJ adapters.
- [x] Port the WsgiDAV NXSync extension. Implement the JKSV listener, including MOVE and atomic PUT. Test authentication, trusted HTTPS, SHA-256 mismatch, interrupted writes and endpoint isolation.
- [x] Verify and migrate stopped-state SQLite, Common Store and selected workspace copies. Test preview, repeated apply, changed input, invalid references and rollback using isolated fixtures.
- [x] Build portable Compose and document all mounts, URLs, switches and secret files. Expose connections and revision downloads in the dashboard. Lock the NXSync release and verify the official installer digest.
- [x] Run the complete suite and Compose lifecycle tests in an isolated project. Record exact covered clients, release versions, other candidate projects and any pending device and production-copy checks.
