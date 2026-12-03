# SJ SwitchSave

Back up and sync Nintendo Switch saves between your console, emulators, and native ports. Run SJ SwitchSave on your own NAS or Docker host.

It keeps a history of your saves, so you can download an older copy if you need it. Saves for different players stay separate. If two devices change the same save, SJ SwitchSave keeps both copies and shows the conflict in the dashboard.

## What you can connect

- **Syncthing** syncs saves both ways for Eden and supported native ports, including GU Native and Peanuts Native. Use a send-and-receive folder on your Docker host. SJ SwitchSave picks up changes from that folder and writes updates back for Syncthing to send to your devices.
- **JKSV and NXSync** connect directly to the built-in WebDAV service for console backups and restores. JKSV supports backup folders and ZIP files. NXSync uses its own HTTPS endpoint.
- **RomM and AeroFoil** are optional. Use RomM to sync with your library, or connect AeroFoil for CyberFoil save sync.

## How a save moves between devices

Say you finish playing on an Android handheld and want to continue on another device:

1. **Send the save.** Close the game so it finishes writing. Syncthing sends the files to the shared folder on your Docker host. A Switch can send a backup through JKSV or NXSync instead.
2. **Store a version.** SJ SwitchSave matches the game and player. It waits for two matching checks of incoming Syncthing files and checks the identity and integrity of console backups. It keeps older versions and reuses an existing version when the contents match.
3. **Send it to the next device.** When the new version becomes current, SJ SwitchSave can write it back to a paired folder, prepare a JKSV restore ZIP, or publish it through another enabled channel. Syncthing sends folder updates to its peers. On a Switch, use your backup client to restore the offered version.
4. **Keep both copies when progress diverges.** Before writing back, SJ SwitchSave checks the receiving copy for changes. If both sides have different progress and the service cannot safely advance one from the other, it records a conflict and preserves both versions for review.

```text
Save on device A → Shared folder or backup upload → Game and player match
                                                        ↓
Play on device B ← Sync download or restore ZIP ← Current save version
                                                        ↓
                                            Older versions stay in history
```

## Get started

You'll need Docker and Docker Compose. The [Docker Hub image](https://hub.docker.com/r/jisongkun/sj-switchsave) supports Linux amd64 and arm64. From this checkout, copy the example configuration:

```sh
cp .env.example .env
```

In `.env`, choose host folders for the central save library, JKSV, and Eden. Create those folders and make sure the container can write to them. Set `SJ_SWITCHSAVE_IMAGE=jisongkun/sj-switchsave:0.2.0`, then pull the image and start the service:

```sh
docker compose pull app
docker compose up -d --no-build --wait
```

On the Docker host, open [the dashboard](http://127.0.0.1:8765). Follow the [client setup guide](docs/setup.md) for the sync method you use. Connect one device or send one backup to start.

Open **Revision history** for a game to see saved versions and download a ZIP. Use **Sync now** to check for changes immediately. Before switching devices, close the game and wait for your sync client to finish.

## What to set in `.env`

Use [the commented template](.env.example) for exact variable names. Start with your storage and the one sync method you want to use.

| Setting | What to choose |
| --- | --- |
| Save history | Pick a host folder for the central save library. Keep this separate from folders that devices can write to. |
| Working folders | Point each enabled file channel at its own host folder. For Syncthing, use the same folder you configured on the Docker host. |
| Dashboard and WebDAV | The dashboard starts on loopback. Choose a bind address and port for each endpoint you need to reach from another device. For console backups, set the full URL shown to clients. |
| Credentials and TLS | Use mounted files for passwords, tokens, and certificates. NXSync needs an HTTPS certificate it trusts. |
| Optional channels | Enable only the channels you use. For RomM or AeroFoil, enter your server URL and account credentials. |

## Documentation

- [Docker deployment and client setup](docs/setup.md)
- [Supported clients and what’s been tested](docs/compatibility.md)
- [Moving from GameVaultOps and rolling back](docs/migration.md)
- [Release notes](CHANGELOG.md)

SJ SwitchSave is open source under the [MIT license](LICENSE).
