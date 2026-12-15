<p align="center">
  <img src="fastlane/metadata/android/en-US/images/icon.png" width="128" alt="Vendroid icon">
</p>

<h1 align="center">Vendroid</h1>

<p align="center">
  Put <a href="https://www.ventoy.net">Ventoy</a> on a USB drive from your Android phone.<br>
  No root. No PC.
</p>

<p align="center">
  <a href="https://github.com/xntsO/Vendroid/releases"><img src="https://img.shields.io/github/v/release/xntsO/Vendroid?include_prereleases&label=release" alt="Latest release"></a>
  <a href="https://github.com/xntsO/Vendroid/actions/workflows/build-test-debug.yml"><img src="https://github.com/xntsO/Vendroid/actions/workflows/build-test-debug.yml/badge.svg?branch=main" alt="Build and test status"></a>
  <a href="#google-play-beta"><img src="https://img.shields.io/badge/Google%20Play-closed%20beta-34a853?logo=googleplay&logoColor=white" alt="Google Play closed beta"></a>
  <img src="https://img.shields.io/badge/Android-6.0%2B-3ddc84?logo=android&logoColor=white" alt="Android 6.0 or newer">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/xntsO/Vendroid" alt="License: GPL-3.0"></a>
</p>

<p align="center">
  <a href="#download-and-install">Download</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#limitations">Limitations</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="https://vendroid.fhas.sa">Website</a>
</p>

---

Your PC will not boot, and the only working computer nearby is your phone. Vendroid turns a
USB drive into a [Ventoy](https://www.ventoy.net) multiboot drive straight from Android.
Install Ventoy once, copy ISO files onto the drive, and pick one from the Ventoy menu when
the computer starts.

> [!WARNING]
> A fresh install and **Clear Ventoy** both erase the selected drive or card.
> Back it up first. Keep it connected and leave the card in its slot until Vendroid finishes.

**[0.2.0](https://github.com/xntsO/Vendroid/releases/tag/v0.2.0) is the current stable release.**
This page describes `main`, which is preparing [0.3.0-beta.1](docs/releases/0.3.0-beta.1.md).
Clear Ventoy, Secure Boot status and USB card slot selection are new in 0.3.0.

## Screenshots

<p align="center">
  <a href="docs/images/home.png"><img src="docs/images/home.png" width="32%" alt="Home screen with the Install Ventoy button"></a>
  <a href="docs/images/install-confirmation.png"><img src="docs/images/install-confirmation.png" width="32%" alt="Confirmation screen with the Ventoy version, the chosen options, and the erase warning"></a>
  <a href="docs/images/install-options.png"><img src="docs/images/install-options.png" width="32%" alt="Advanced options: partition style, volume label, cluster size, reserved space"></a>
</p>

These are real screens from the 0.2.0 beta. The automated tests capture them on a
tablet-sized Android virtual machine with a virtual USB drive. Phones show the same screens
in a portrait layout. See [docs/images](docs/images/README.md) for where they come from.

## Features

- **Install Ventoy** on a USB drive with an exFAT data partition (MBR or GPT).
- **Detect** an existing Ventoy drive and show its version and Secure Boot status when available.
- **Update** an older Ventoy drive. Only the boot parts are replaced, and your files and
  detected Secure Boot setting are kept.
- **Repair** a Ventoy drive that has the same version, again without touching your files.
- **Clear Ventoy** from a recognized drive. Choose one empty exFAT partition or leave the
  drive unallocated. Vendroid refuses to clear a drive with extra partitions.
- **Refuse downgrades.** Vendroid will not replace a newer or unknown Ventoy version with
  its own.
- **Works offline.** The official Ventoy 1.1.18 files are bundled and checked by SHA-256
  before use.
- **Optional online update.** Vendroid can download a newer official Ventoy package from its
  update mirror, verify its SHA-256, and keep it for later offline use.
- **Install options:** partition style (MBR or GPT), volume label, cluster size (automatic
  or 32 to 256 KiB), unallocated space reserved at the end of the drive, smaller USB
  transfers for slower drives, and a Secure Boot toggle (Preview builds). Partitions are
  aligned to 4 KiB.
- **USB card readers.** Pick a card by slot and capacity. Vendroid skips empty slots and
  stops when it detects write protection or a card change.
- **Checks its own work.** Vendroid flushes the drive and reads back what it wrote before it
  reports success.
- **No root.** Vendroid talks to the drive through Android's USB host API after you grant
  USB permission.
- **No ads, accounts, or analytics.** See the [privacy policy](docs/privacy-policy.md).
- English and Arabic, light and dark themes.

Vendroid does not copy ISO files for you. Use a computer, or a file manager on your phone
that can open the drive.

## How it works

1. **Raw USB access.** Android lets an app talk to a USB device directly once you allow it.
   Vendroid uses [libaums](https://github.com/magnusja/libaums) with an adapted SCSI driver
   to read and write the drive's sectors. Android never has to mount the drive, so root is
   not needed.
2. **Ventoy's layout.** Vendroid writes the layout Ventoy expects: a large exFAT partition
   for your files and a 32 MiB `VTOYEFI` partition at the end of the drive. MBR is the
   recommended partition table, and GPT is available too.
3. **Official boot files.** The boot code and the `VTOYEFI` image come from the official
   Ventoy Linux package. The build pins the version, and the app checks each file's SHA-256.
4. **Its own exFAT formatter.** Vendroid formats the data partition itself. CI checks the
   result with `fsck.exfat`.
5. **Flush and verify.** Vendroid asks the drive to flush its cache, then reads the
   partition table and boot files back and compares them.

GitHub Actions uses Android and virtual USB drives to check installation, reconnection,
update, repair, Clear Ventoy and card selection. Boot checks include Alpine Linux under
BIOS and UEFI. A separate probe checks Secure Boot in emulated UEFI with a pre-enrolled
key and verifies what happens without it. See the [validation guide](docs/validation.md).

## Download and install

You need:

- An Android 6.0 or newer device with USB host (OTG) support.
- A USB drive, and a USB-C or micro-USB adapter if the drive does not fit your phone.

### GitHub Releases

1. Open [Releases](https://github.com/xntsO/Vendroid/releases) and download the newest
   `vendroid-v<version>.apk`. Builds marked **Pre-release** are betas.
2. Open the APK on your phone and allow the installation when Android asks.

To check the download, compare it with the `.sha256` file published next to it:

```sh
sha256sum -c vendroid-v<version>.apk.sha256
```

Every release is signed with the same key. `apksigner verify --print-certs` shows this
certificate SHA-256:

```text
b388ad9d2290967480630cbd4a48f4f8c6784305c05da3541ad780821d9fbeb1
```

### Google Play beta

Vendroid is in closed testing on Google Play. To join:

1. Join the [vendroid-beta-testers](https://groups.google.com/g/vendroid-beta-testers)
   Google Group with the Google account you use on your phone.
2. Open the [opt-in page](https://play.google.com/apps/testing/io.github.xntso.vendroid),
   accept, and install Vendroid from Google Play.

Beta and stable are the same app, so the beta replaces a stable installation.

### Use it

1. Connect the USB drive and open Vendroid.
2. Tap **Install Ventoy**, pick the drive and tap **Grant access**. If multiple cards are
   available, choose a slot after the scan. Check the slot number and capacity in the
   warning before you confirm.
3. Check the drive name and partition style. Open **Advanced options** for the label,
   cluster size, reserved space, transfer size or Secure Boot support (beta).
4. Tap **Install**. Vendroid asks you to lay the phone flat so the plug does not move.
   Wait for the success screen.
5. Copy your ISO files to the drive, plug it into the computer, and boot from USB.

If Vendroid detects Ventoy, choose **Update** or **Repair** when offered to keep your files.
To remove Ventoy and all your files, tap **Clear Ventoy**, choose **Format as exFAT** or
**Leave unallocated**, then confirm with **Erase drive**. For a partitioned drive without
Ventoy, use **Force install** only if you intend to erase it.

## Limitations

- **USB drives only.** The phone's built-in SD card slot is not supported.
- **Leave the card in its slot.** Vendroid checks the slot, capacity and a sample of the
  card's contents. Two cards can look identical, especially if both are blank. If the
  selected slot disappears, reinsert the card or choose another slot and check it again.
- **MBR is recommended.** Stable supports both MBR and GPT up to 2 TiB.
  Larger drives require GPT and the beta.
- **512-byte sectors only.** Drives that report another logical sector size are refused.
- **The data partition is exFAT.** FAT32, NTFS, and UDF are not available.
- **Secure Boot support is on by default.** Only the 0.3.0 beta lets you turn it off during
  installation. This changes Ventoy's files on the drive and leaves your computer's firmware
  settings alone. Enrollment and reboot checks on two different real UEFI implementations
  are required before the switch can move to stable.
- **Installing erases the drive.** Keeping existing files during a fresh install is not
  available.
- **No persistence, theme, or plugin setup,** and no way to use the phone itself as the
  boot drive.
- **Limited hardware testing.** See the [0.2.0 results](docs/release-evidence/0.2.0.md)
  and [0.3.0 checklist](docs/release-evidence/0.3.0.md) for devices and remaining gaps.

## FAQ

**Do I need root?**
No. Vendroid only needs the USB permission that Android asks you to grant.

**Can I use an SD card?**
Yes, with a compatible USB reader. In 0.3.0, use **Card reader slot** to choose between
inserted cards. When in doubt, connect the reader with only the intended card inserted.
Whether a computer can boot from a particular reader depends on its firmware.

**Will I lose my files?**
A fresh install or **Clear Ventoy** erases your files. Neither securely overwrites every
sector. **Update** and **Repair** keep your files, but back up anything you cannot replace
first.

**How do I get ISO files onto the drive?**
Copy them with a computer, or with a file manager on your phone that can open exFAT USB
drives. Vendroid does not copy files.

**Which ISO files boot?**
That is up to Ventoy, not Vendroid. See Ventoy's
[tested ISO list](https://www.ventoy.net/en/isolist.html).

**My drive is not found, or the operation stops halfway.**
Reconnect the drive and try again. A worn port, a bad adapter, or a phone that cannot give
the drive enough power can all cause this. Try another adapter or a powered hub.

**Does it need the internet?**
No. The bundled Ventoy package works offline. Vendroid connects only when you tap
**Check for online update**.

**Is this an official Ventoy app?**
No. Vendroid is an independent project that installs official Ventoy files.

**Why does Ventoy or an OS boot slowly from the USB drive?**
Vendroid writes the same partition layout and official Ventoy files as desktop Ventoy. Slow
boot is usually caused by Legacy BIOS mode (which often reads USB at USB 1.x speeds — UEFI
mode is much faster), a slow flash drive, or Ventoy scanning many files on the drive (you
can limit scanning by setting `VTOY_DEFAULT_SEARCH_ROOT` in `/ventoy/ventoy.json`).

**I found a bug.**
Please [open an issue](https://github.com/xntsO/Vendroid/issues/new/choose) with your
phone model, Android version, and USB drive.

## Build

Vendroid has one `foss` product flavor. It requires Java 17 and the Android SDK.

| Build type | Purpose |
| --- | --- |
| `fossDebug` | Development build. |
| `fossOptimized` | Minified build with debug signing, used by the automated tests. |
| `fossPreview` | The beta. Same package and name as stable, with `-beta` added to the version, >2 TiB GPT, and the Secure Boot toggle enabled. |
| `fossGptCandidate` | Stable package with GPT enabled under a `-gpt-candidate` version, for signed physical-check builds. |
| `fossRelease` | The stable release. |

The app bundles Ventoy `1.1.18`. CI rebuilds the pinned USB libraries for 16 KB pages
before Gradle resolves dependencies. These commands document the CI inputs:

```sh
mkdir -p .vendroid-cache
sdkmanager 'ndk;28.2.13676358' 'cmake;3.22.1'
python3 scripts/native/prepare.py --sdk-root "$ANDROID_HOME"
curl -fL -o .vendroid-cache/ventoy-1.1.18-linux.tar.gz \
  https://github.com/ventoy/Ventoy/releases/download/v1.1.18/ventoy-1.1.18-linux.tar.gz
./gradlew assembleFossDebug
```

Builds, unit tests, lint, and Appium/QEMU tests run in GitHub Actions on every pull request
to `main`. Signed release APKs require the repository signing secrets described in
[AGENTS.md](AGENTS.md). See [Google Play publishing](docs/google-play.md) for the release
process and version codes, and [Native USB libraries](docs/native-16kb.md) for the 16 KB
rebuild.

## Contributing

Bug reports and device reports are welcome, especially from phones, drives, and computers
that have not been tried yet. Use the
[issue forms](https://github.com/xntsO/Vendroid/issues/new/choose).

For pull requests:

- Keep one concern per pull request, with atomic
  [Conventional Commit](https://www.conventionalcommits.org) messages.
- Rebase onto `main`. Do not merge `main` into your branch.
- Add or extend tests for any behavior you change. Storage fixes need a regression test.
- GitHub Actions is the verification environment. All checks must pass before merge.

[AGENTS.md](AGENTS.md) and the [validation guide](docs/validation.md) have the details.

## License and credits

Vendroid is free software under the [GNU GPLv3](LICENSE), copyright © 2026 Faisal Sumayli
and Vendroid contributors. It comes with no warranty. [NOTICE](NOTICE) lists every credit.
Third-party components keep their own licenses.

- [Ventoy](https://github.com/ventoy/Ventoy) is the bootloader Vendroid installs. Vendroid
  ships its official release files and is not affiliated with the Ventoy project.
  Ventoy is GPLv3 software and contains other free software such as GRUB 2 and BusyBox.
  The bundled Ventoy 1.1.18 is built from tag
  [`v1.1.18`](https://github.com/ventoy/Ventoy/tree/v1.1.18), commit
  [`6116894ab8abdf3ef8d43411a6732d34ee19214e`](https://github.com/ventoy/Ventoy/commit/6116894ab8abdf3ef8d43411a6732d34ee19214e).
  Its license texts are in [`third_party/ventoy/License`](third_party/ventoy/License) and in
  the app. [Vendroid releases](https://github.com/xntsO/Vendroid/releases) from 0.2.0 stable
  onward include that source and the BusyBox source. [Licensing](docs/licensing.md) has the details.
- Vendroid is a modified version of [EtchDroid](https://github.com/EtchDroid/EtchDroid),
  © Davide Depau and contributors, GPLv3. It was derived from EtchDroid commit
  [`e2eda57136d4`](https://github.com/EtchDroid/EtchDroid/tree/e2eda57136d46fd3c465dee2e5ab31cdcb019a6e)
  on 2026-07-04 and has been changed since.
- [libaums](https://github.com/magnusja/libaums) provides USB mass-storage access, together
  with [libusb](https://libusb.info).
