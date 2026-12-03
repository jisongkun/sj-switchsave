# SJ SwitchSave

Back up and sync Nintendo Switch saves between your console, emulators, and native ports. Run SJ SwitchSave on your own NAS or Docker host.

It keeps a history of your saves, so you can download an older copy if you need it. Saves for different players stay separate. If two devices change the same save, SJ SwitchSave keeps both copies and shows the conflict in the dashboard.

## What you can connect

- **Syncthing** syncs saves both ways for Eden and supported native ports, including GU Native and Peanuts Native. Use a send-and-receive folder on your Docker host. SJ SwitchSave picks up changes from that folder and writes updates back for Syncthing to send to your devices.
- **JKSV and NXSync** connect directly to the built-in WebDAV service for console backups and restores. JKSV supports backup folders and ZIP files. NXSync uses its own HTTPS endpoint.
- **RomM and AeroFoil** are optional. Use RomM to sync with your library, or connect AeroFoil for CyberFoil save sync.

## Get started

You’ll need Docker and Docker Compose. From this checkout, copy the example configuration:

```sh
cp .env.example .env
```

In `.env`, choose host folders for the central save library, JKSV, and Eden. Create those folders and make sure the container can write to them. Then start SJ SwitchSave:

```sh
docker compose up -d --build --wait
```

On the Docker host, open [the dashboard](http://127.0.0.1:8765). Follow the [client setup guide](docs/setup.md) for the sync method you use. Connect one device or send one backup to start.

Open **Revision history** for a game to see saved versions and download a ZIP. Use **Sync now** to check for changes immediately. Before switching devices, close the game and wait for your sync client to finish.

## Documentation

- [Docker deployment and client setup](docs/setup.md)
- [Supported clients and what’s been tested](docs/compatibility.md)
- [Moving from GameVaultOps and rolling back](docs/migration.md)
- [Release notes](CHANGELOG.md)

SJ SwitchSave is open source under the [MIT license](LICENSE).
