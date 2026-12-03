# NXSync compatibility pin

Use upstream [NXSync v0.30.12-rc2](https://github.com/Daedalus9/NXSync/releases/tag/v0.30.12-rc2) with installer 0.1.13-rc2. [release.json](release.json) pins the source commit and SHA-256 for the official installer ZIP and its NRO. The release page also provides the corresponding source and third-party license notices. Download and verify the pinned installer locally.

```sh
cd clients/nxsync
gh release download v0.30.12-rc2 --repo Daedalus9/NXSync --pattern 'NXSync-Installer-0.1.13-rc2.zip'
printf '%s  %s\n' '708ee305a1b7c76918ab1eb6c9d2f70df2a12a1194078c5ab38702d7f85be74d' \
  'NXSync-Installer-0.1.13-rc2.zip' | shasum -a 256 -c -
```

The historical hardware run against GameVaultOps 0.1.06 verified a stock NXSync upload, cloud preflight and successful restore into a Switch game. It completed after temporarily pausing SaltyNX. Server-side protocol tests in this repository exercise the pinned request format.

[fps-compat-sha256.json](fps-compat-sha256.json) identifies the previously tested optional build based on the same NXSync release, Atmosphère 1.11.2, SaltyNX 2.1.4 and FPSLocker 3.5.1. Hardware evidence covers boot, one MHGU launch and return, the module handoff, and FPSLocker patch injection. Restore with this exact build, actual FPS, and other games remain unverified. The original build bundle and its corresponding source are identified in the private operational record.
