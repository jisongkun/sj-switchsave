# SJ SwitchSave

Back up and sync Nintendo Switch saves between your console, emulators, and native ports. Run SJ SwitchSave on your own NAS or Docker host.

It keeps a history of your saves, so you can download an older copy if you need it. Saves for different players stay separate. If two devices change the same save, SJ SwitchSave keeps both copies and shows the conflict in the dashboard.

## Choose a sync route for each device

A device can be a physical Nintendo Switch, a phone, tablet, or computer running a Switch emulator, or a device running a native port of a Switch game. Pick the route that can access the saves where you play.

| Where you play | Which route to use | What happens next |
| --- | --- | --- |
| **Physical Switch with JKSV** | Upload a JKSV backup to the built-in WebDAV endpoint. | Open JKSV and restore the backup ZIP published for that game and user. |
| **Physical Switch with NXSync** | Connect the supported NXSync client to its built-in HTTPS WebDAV endpoint. Seed the Switch user's profile with a JKSV backup first. | Use NXSync to restore the newer save when the client offers it. |
| **iPhone, iPad, or Mac with saves in iCloud Drive** | Use [Rclone](https://rclone.org/iclouddrive/) to copy saves from your iCloud Drive folder into a host folder. Arrange the downloaded files in a supported import layout. | SJ SwitchSave imports the local copies into your save history. This route reads from iCloud Drive. |
| **Android emulator with RomM save sync** | Use a RomM client that supports save sync for that emulator and can access its save folder. For example, check [Argosy's emulator list](https://github.com/rommapp/argosy-launcher/wiki/Save-Sync#which-emulators-sync). Connect both the client and SJ SwitchSave to the same RomM account, game, and save slot. | Let the RomM client download the save before you start the game. |
| **Android, Mac, or PC emulator without RomM save sync** | Set both ends of the Syncthing share to Send & Receive. Share a supported layout, such as Eden's save tree, or a portable export folder. | Wait for Syncthing to finish before opening the game. Restore through the emulator if you shared an export folder. |
| **Supported native port, such as GU Native or Peanuts Native** | Share its supported save layout with Syncthing. | Close the game before switching devices and wait for Syncthing to finish. |

AeroFoil is also available as an optional route for CyberFoil save sync.

## How a save moves between devices

A GU Native save can come in from an Android handheld over Syncthing, then go out through RomM to a second handheld running a compatible Switch emulator. You can also restore the same version on a physical Switch with JKSV once that game and user have a JKSV backup on the server. Progress can travel back along the same routes the next time you switch devices.

```text
Android native port ⇄ Syncthing ⇄ SJ SwitchSave save library ⇄ RomM ⇄ Android emulator
                                              ⇅
                                       JKSV or NXSync
                                              ⇅
                                       Physical Switch
```

Devices can share progress when they use the same Switch Title ID, compatible save files, and the same player profile. SJ SwitchSave waits for two matching checks of incoming Syncthing files, keeps old versions, and checks the receiving copy before writing back. When it detects conflicting progress, it preserves both versions for review in the dashboard.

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

To import a save from your browser, build this checkout locally and choose **Upload save** in the dashboard. Select a JKSV backup, a ZIP downloaded from SJ SwitchSave, or a supported SD card or emulator save folder. The service identifies the game and player automatically, including games you haven't added before. If the files don't contain enough information, the dashboard explains what to upload. See the [browser upload guide](docs/setup.md#upload-a-save-from-your-browser).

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
