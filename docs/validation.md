# Vendroid validation

The owner has one physical USB drive. Routine regression checks run in GitHub Actions; a three-drive phone/tablet matrix is no longer a release prerequisite. Results must distinguish virtual coverage from the hardware actually tested.

## One command

PRs targeting `main` or `release/*` start full validation on opening, reopening and each new commit. Pushes to those branches also run automatically. A newer commit supersedes an older check on that PR, branch or release tag. Separate manual requests run independently. No command is needed to start a PR check.

For a pushed branch, sign into GitHub CLI and run the following from the checkout.

```powershell
.\scripts\verify.ps1 -Wait
```

The default is `main`. Use `-Ref <pushed-branch>` to check a different remote branch. The script resolves its SHA, follows an unsigned run already testing that revision or reuses a completed first attempt. Reuse requires the evidence gate to have passed, both signing jobs to have been skipped and all 14 required artifacts to be unexpired. A later failure or cancellation prevents falling back to an older pass. PRs test a merge revision and never substitute for an exact branch check.

With no usable result, the script dispatches a new validation. Lookup errors stop the command so an outage cannot cause unnecessary builds. Use `-Fresh` to force a new run, omit `-Wait` to return immediately or supply `-RunId 123456 -Wait` to follow an existing run. The printed commit identifies what was tested. Unpushed edits are excluded. No local build or physical USB operation occurs.

A signed GPT candidate always starts a fresh validation. Signing follows a successful gate.

```powershell
.\scripts\verify.ps1 -Ref <pushed-branch> -SignedCandidate -Wait
```

This requires the existing release-signing secrets and uploads an APK with checksums, package metadata, signer details, and the tested commit. It does not publish a release. The GPT candidate uses the stable package `io.github.xntso.vendroid`, appends `-gpt-candidate` to the base version, and keeps the stable capacity and Secure Boot restrictions. The automated Android lifecycle tests use debug signing. Use a release-signed APK for physical checks and upgrades.

The signed 0.2.0 stable APK used code 39. Code 40 is planned for `0.3.0-beta.1`. Every distinct distributed APK consumes its version code, including a candidate sent for a phone check. Update the [version ledger](google-play.md#version-codes-and-upgrades) and `VENDROID_HIGHEST_DISTRIBUTED_CODE` after distribution. Record the actual metadata in the [0.3.0 evidence record](release-evidence/0.3.0.md).

## Measuring CI

Open **Validate collected evidence** in a successful Actions run. The performance section compares the time to all required inputs, initial queue delay, the entire APK build stage, the slowest VM and summed runner time against [eight successful first attempts](../scripts/ci/baseline.json). It also shows job and step durations and the longest delay between a channel's APK and fixtures being ready and its VM starting. The `vendroid-ci-timings` artifact retains the raw measurements for 30 days. Missing timing data never excuses a failed test or blocks an otherwise valid release.

Use Python 3.11+ and authenticated GitHub CLI for read-only reporting. These commands fetch run metadata without building the app or starting a runner.

```sh
python scripts/ci/benchmark.py --recent 8 --output recent.json
python scripts/ci/benchmark.py --run 52615188431 52614068844 --output comparison.json
gh run download 52615188431 -R xntsO/Vendroid -p 'qemu-diagnostics-*' -D validation-52615188431
python scripts/ci/benchmark.py --run 52615188431 --evidence validation-52615188431
```

`--recent` samples successful PRs and pushes to main. Explicit IDs select completed runs. Reruns, partial matrices and failed checks are excluded from performance claims. Use `--save-baseline <new-file>` to prepare a replacement for review. Keep the reference fixed during experiments. Use `--evidence` with a single run and its own extracted diagnostics to include the runner CPU, pytest time and boot pairs for each VM. The reporter checks the six recorded run IDs, commit and step times. Early archives predate these IDs. For those PRs, only the test timestamps tie the reported merge revision to a finished run.

The sample median and nearest-rank p90 describe the supplied runs, so a single sample cannot establish a trend.

The **Lifecycle writes** table measures each install, repair and update from the confirmation tap to the success screen. It includes Android prompts and UI polling. Compare the same controller and runner CPU across runs. For example, if every UHCI write slows down while the firmware wait stays near zero, inspect USB throughput first. Older runs omit this table.

Elapsed time starts at the GitHub trigger. The live comparison ends when the last required upstream job finishes. A completed run also reports total wall time. Runner time sums the upstream jobs, including parallel work. It excludes the evidence review and signing and differs from billed minutes. APK time includes shared preparation. Pytest, individual tests and overlapping boots measure nested work and must not be added together. Compare similar coverage, runner CPUs and cache state. A lookup of an existing result measures response time and avoids a duplicate build.

## Automated evidence

- Debug, optimized, beta (Preview) and GPT candidate APKs share one checked native rebuild and one pinned payload within the run. Three optimized builds run in parallel with the debug build, unit tests and lint. Each channel starts its two VMs when its APK and the shared fixtures are ready. Each build verifies its own packaged libraries, licenses and notices. Signing and Play distribution prepare fresh inputs and verify the same Ventoy archive checksum.
- Gradle can reuse matching task outputs for optimized test APK assembly. Unsigned jobs on `main` seed the shared Gradle cache. On other branches, only optimized APK builds started by manual dispatch save a branch cache. Pull requests and tags only read it. Unit tests, lint and the virtual devices still run on each revision.
- Each APK uses UHCI and xHCI for lifecycle and mirror checks. The controller-independent language and home-screen suites run once per APK on UHCI. Stable and Preview xHCI also collect optional store screenshots. The shared boot probe and pinned USB fixtures are prepared once and checked against the tested revision and hashes before use.
- Independent disk-image verifier tests, including invalid layout/CRC rejection.
- Fifty immediate virtual-USB reconnect cycles and five multi-slot reader attach/detach cycles check QEMU image cleanup without Android. A failed reader setup must also release its image nodes.
- USB card readers on xHCI. Each channel sees three equal-capacity cards and skips the empty optical slot. Appium switches from Slot 2 (LUN 1) to Slot 3 (LUN 2), checks that the warning and selector agree on the slot and capacity, then installs that channel's layout. It reopens the reader and cancels Clear Ventoy on Slot 3 after checking the warning. In `card-reader.json`, check that the selected image still has Ventoy and both neighboring cards kept their original hashes.
- Unit tests cover empty slots, write protection, media changes and identity checks on retry. If the selected slot disappears, a retry must fail until that slot returns or the user explicitly chooses another card. A pending write needs a fresh confirmation after the activity is recreated or the scan changes.
- Stable MBR, Preview GPT, and GPT candidate with emulated UHCI and xHCI USB controllers. The candidate runs with the stable package and stable capacity gate.
- Installation with an explicit assertion of the requested partition style, exFAT label, allocation size, and reserved space. The stable MBR xHCI run also turns on Smaller USB transfers, so its lifecycle and firmware boot checks cover 120 KiB USB commands.
- Primary and backup GPT CRCs, matching partition tables, disk identities, and partition boundaries.
- `fsck.exfat` from exfatprogs accepting the data partition before every host mount, independent of Vendroid's formatter and the FUSE driver. Volumes now use the recommended 5836-byte up-case table. Earlier Vendroid versions wrote a 128 KiB table, whose size overflows exfatprogs 1.2.2's checksum length and is falsely reported as corrupted.
- Ordinary nested files, including binary and Unicode-name files, hashed from the mounted exFAT partition before and after maintenance.
- USB detach and reattach, permission acquisition, and installed-version detection. After each QEMU hotplug, CI waits for a fresh Android USB host attachment in that test's log. During a rescan, Vendroid can restart while Android probes the new device. Selection still waits at least three seconds after that announcement. A timeout fails the test without retrying a write.
- Each storage case has its own virtual drive or set of cards. The VM's blank USB stick stays disconnected between cases. CI restores it once after the storage suite succeeds and records its attachment in `logcat/usb-host.log` before taking store screenshots.
- Healthy repair and separate primary/backup GPT-header damage and repair.
- A real 1.1.15 payload followed by an app-driven update to bundled 1.1.18.
- A synthetic newer payload that the app must refuse to downgrade on two connections, with boot code, partition metadata, and ordinary file hashes preserved. `appium-tests/scripts/make-relabelled-payload.sh` builds it from the verified official 1.1.18 archive and changes only the version line in its VTOYEFI `grub/grub.cfg` to 1.1.99. The app reads the installed version from that line. The fixture is never booted or published.
- SeaBIOS and OVMF boot of an ISO through the app-created Ventoy disk. Success requires a serial marker from inside that ISO, after installation, after each repair, and after update.
- A real Linux boot after installation in each channel's xHCI run: SeaBIOS and OVMF boot a pinned Alpine Linux `standard` ISO from the app-created disk on an emulated xHCI USB controller to its login prompt. The GRUB probe stays on EHCI; over EHCI, Ventoy's Alpine hook took about 450 seconds to read the boot media. Success requires Alpine's "Welcome to Alpine Linux" banner and a `login:` prompt on the guest serial console. Only Ventoy's Linux hook reaches them, after it finds the USB disk again and mounts the ISO from the exFAT partition.
- A sparse 3 TiB drive: stable and the GPT candidate refuse it without Vendroid writes; Preview installs GPT and preserves files through reconnection. This tests capacity arithmetic and high-LBA metadata, not real large-drive compatibility or every data sector.
- Clear Ventoy in each channel's xHCI run. The app installs that channel's layout, then clears it to exFAT. The host requires one 1 MiB-aligned MBR exFAT partition with no Ventoy boot code or stale backup GPT. `fsck.exfat` must accept it, and written files must read back after a fresh mount. The app must then show the drive as having partitions and must not offer Clear Ventoy. After Force install, the app clears the drive to unallocated. The host requires blank first and last 2 MiB and blank start and end of the old VTOYEFI partition, and `sfdisk` and `blkid` must find nothing. The app must then offer a plain install. Unit tests cover GPT results above 2 TiB, the capacity gate, refusal of non-Ventoy and extra-partition layouts without writes, write boundaries, and sync before verification. The results are in `clear-ventoy.json`.
- Enforced Secure Boot after installation in each channel's xHCI run. A host-side FAT16 reader classifies the VTOYEFI files as `enabled`, `disabled` or `inconsistent`. The enabled chain requires a shim `BOOTX64.EFI` with an SBAT entry, `grubx64_real.efi`, `mmx64.efi`, the MOK certificate, and either `fbx64.efi` or `grubx64.efi`. Any IA32 set must also be complete.
- For the enabled boot check, CI extracts `ENROLL_THIS_KEY_IN_MOKMANAGER.cer` from VTOYEFI and preloads it into `MokList` in a copy of Ubuntu's `OVMF_VARS_4M.ms.fd` using `virt-fw-vars` (virt-firmware 26.10). QEMU boots `OVMF_CODE_4M.secboot.fd` on q35 with SMM and secure pflash. The GRUB probe must reach its marker. A second boot with Microsoft keys alone must stop at a shim or firmware refusal or reach the timeout without the marker. The timeout is 1.5 times the positive boot duration, with a 45-second minimum and a 300-second maximum. See `secure-boot.json` and `secure-boot/` for results, serial output and screen captures.
- The xHCI Secure Boot policy test records `secure-boot-policy.json` for each channel. The stable and GPT candidate builds must show a locked, checked switch. Preview installs GPT with Ventoy's Secure Boot support off. The x64 probe must boot with firmware enforcement off and must fail to reach its marker with enforcement on. The test inspects VTOYEFI and checks that the app displays **Secure Boot: Disabled** before and after repair. The boot logs are in `secure-boot-disabled/`. Unit tests separately exercise updates across Ventoy versions with support both on and off.

The old/new payload archives are pinned by version and SHA-256 from the upstream release assets. Update fixtures deliberately when the bundled version changes. The boot ISO is built in CI from Ubuntu GRUB packages and is a chainloading probe, not proof that every operating-system ISO works. The Alpine ISO is a test-only download, pinned by version and SHA-256 and never packaged. Ventoy's `conf_replace` plugin replaces only its GRUB entry, used under UEFI, and its ISOLINUX entry, used under BIOS, to add a serial console; the ISO itself is unchanged. Alpine's smaller `virt` ISO cannot be used: its kernel lacks what Ventoy's hook needs to mount the boot media. That boot uses KVM when the runner exposes it, otherwise TCG with a 600-second budget per firmware. One distribution passing does not prove that others boot. The other OVMF tests run without Secure Boot. The Secure Boot check uses emulated firmware and a pre-enrolled `MokList`, not vendor firmware or MokManager's enrollment and reboot, and boots only the x64 chain and the GRUB probe. The probe embeds every GRUB module its configuration uses, because GRUB's Secure Boot lockdown refuses unsigned modules from the ISO.

Before host inspection, copying, mounting or intentional corruption, CI removes the virtual disk and its QEMU block backend. Only regular images are accepted. Secure Boot checks run on the detached image. At each ordinary boot checkpoint, the harness verifies a private sparse copy against the original SHA-256 before Android can use the original again. The Linux copy receives the pinned ISO only after this comparison. Its starting hash must match the install probe. The separate 3 TiB drive never enters the boot queue.

Each runner boots one BIOS/UEFI pair at a time, using separate overlays, sockets, logs and flash variables. Boots have no network and use KVM when available. Android continues on the original disk. On xHCI, independent storage cases can start while earlier boot checks finish. The harness collects every result before another firmware test or when the test module ends. A worker failure fails pytest and leaves the lifecycle report incomplete. The evidence gate requires a passed report and the individual boot logs. The report's `firmware_wait_seconds` measures the time spent waiting for remaining boots.

Android's normal storage services remain running. Bliss OS mounts GPT's VTOYEFI partition and runs `fsck_msdos`, so an entire-image hash can change independently of Vendroid. The downgrade gate checks the disabled action, newer version after reconnection, first MiB boot-region hash, partition metadata, and ordinary file hashes. Full-image hashes are retained as diagnostics. This does not prove zero I/O writes or unchanged VTOYEFI filesystem bytes. No ADB root or service shutdown is required.

## Google Play and native libraries

Language regression fixtures use separate Android API 23, 32, and 35 test classes for persisted Automatic/English/Arabic selection, primary-device-language detection, English fallback, resource strings, RTL, and notification wording. API 32 and 35 activity fixtures cover locale changes during progress and retained completion after recreation. The Appium language case switches the actual UI to Arabic, checks mirrored placement, relaunches without clearing data, then restores Automatic before subsequent USB tests. These cases do not require physical USB access.

See [Google Play publishing](google-play.md) for bundle preparation, signing enrollment, track selection, and first-listing requirements. CI rebuilds the pinned libaums JNI and libusb libraries with NDK 28 for 16 KB page compatibility before Gradle runs. Every packaged APK and Play AAB must pass the independent native-library checker. The checker fixtures cover malformed ELF files and insufficient alignment; publishing fixtures cover release routing, version-code collisions, metadata rejection, and failed API edits. These checks supplement the six USB lifecycle cases.

Play distribution reuses this full workflow on the same source revision before accessing signing credentials. Beta and production share one package, signer, and increasing version-code sequence; historical evidence for the former separate V-Preview remains historical.

The beta xHCI lifecycle optionally records its existing initial install for the Play connected-device foreground-service declaration. CI uses Appium's live MJPEG screenshot stream and host FFmpeg because the Android AVC encoder crashes in this Bliss VM. A separate CI fixture sends Appium's multipart wire format through the real recorder and verifies the resulting MP4. Evidence is saved under `validation/foreground-service-demo/`: the MP4, its hash and duration, observed UI milestones, the active WorkerService/notification dump, and the installed-success screenshot and UI XML. `recording.json` identifies virtual hardware and any capture gaps. Recorder or evidence errors do not change the required USB test result. Review the actual video before using it in a declaration; an unavailable or truncated recording needs a replacement demonstration.

## Licenses and third-party source

Every APK and Play bundle must also pass `scripts/licenses/verify_apk.py`. It requires the vendored Ventoy License folder, notice, and source lock under `assets/ventoy_licenses/`, byte for byte, and a bundled payload of the locked version. It also requires `NOTICE`, the GPL-3.0 text, and the vendored LGPL-2.1 and Apache-2.0 texts under `assets/licenses/`, byte for byte. `verifyDependencyLicenses` fails on a runtime dependency group without a recorded license, Robolectric opens every document the in-app licenses dialog lists, and the Appium smoke test opens the dialog from About. The `Verify third-party source for releases` job downloads the pinned Ventoy source archive and BusyBox archives on every run, checks their SHA-256, the commit recorded in the Ventoy archive, its License folder, and the identified BusyBox binaries, and keeps the files as the `vendroid-third-party-source` artifact for the release workflows. Fixtures cover a version bump without new licenses, changed or missing license files, stale public notices, redirects to other hosts, and unidentified BusyBox binaries. Mirror fixtures cover publishing source before a release is advertised. See [licensing](licensing.md). These checks show that the texts and archives are present and match their pins. They are not a legal review.

`scripts/store/test_listing.py` keeps the store listing within Google Play's length limits, requires every listing to describe Ventoy, and fails if the removed EtchDroid listings, Windows artwork, or Coil come back.

## Read the result

Start with **Validate collected evidence** for the current PR revision. The gate checks all upstream job results, the Gradle XML inventory, test counts, lint errors, native provenance and per-APK license reports. It links the verified APK hash to the installed package, version code, version name, commit, required JUnit cases and storage reports on both controllers. Unexpected skips, absent evidence, boot log mismatches and failures block a pass. For a missing, cancelled, incomplete or failed required check, keep the PR open. Ordinary PRs skip signing.

GitHub keeps the debug reports in `android-verification-reports`, the three optimized reports in `android-apk-verification-reports-<channel>`, and the six USB results in `qemu-diagnostics-<channel>-<controller>` for 30 days. For a failure, inspect the named channel's `junit.xml`, `validation/lifecycle.json`, checkpoint consoles and storage reports. The separate `vendroid-third-party-source` artifact lasts five days for branches and PRs and 30 days for tags. Its expiry also ends eligibility for reuse.

For a stalled Android unit test, check the last `STARTED` line in **Unit tests**. JUnit prints thread stacks before interrupting a test or lifecycle method after two minutes. Gradle limits the test task to eight minutes. Actions also stops the step after 15 minutes, including compilation and dependency setup. The job uploads available reports even on failure. A timeout blocks validation and does not trigger an automatic retry.

If a job is rerun in Actions, it replaces its own artifacts and GitHub reruns its dependents. For example, retrying one USB job leaves the other five intact and runs **Validate collected evidence** again. Check the new gate result. A retry can combine several attempts, so `verify.ps1` never reuses it and the benchmark excludes it. Any existing timing artifact still describes the first attempt.

During an xHCI rescan, Bliss OS can lose its SurfaceFlinger graphics process inside Mesa. CI requires the fatal signal before the Appium disconnect, a matching native backtrace, a subsequent loss of ADB during test setup and a successful earlier lifecycle. An app crash, an assertion, failed storage or firmware evidence, or an ordinary timeout prevents recovery. After QEMU exits, CI preserves the failed guest under `guest-crash/` and runs the entire suite once on a fresh guest with new virtual disks. It never retries a write on the old disk. A second failure stops the job. The evidence gate rechecks the original crash, lifecycle and Secure Boot logs, verifies the new results separately and reports the replacement. The benchmark excludes these runs.

Failed Android tests also attempt to save a screenshot and UI XML under `validation/failure-screens/`. Firmware failures save a QEMU screen capture when available. Logs remain available if screen capture fails.

The large-drive, Clear Ventoy, card-reader and enforced Secure Boot cases run once per channel on xHCI. Their UHCI skips are intentional. The inherited EtchDroid raw-image tests, including their unplug cases, were removed because Vendroid no longer offers that flow. CI makes no claim about a disconnect during a write.

## Small physical release check

Use the available Android device and one backed-up disposable USB drive. Fresh installation and Clear Ventoy erase the drive. Record the hardware, Android version, APK hash, signer and tested commit in the [0.3.0 evidence record](release-evidence/0.3.0.md). An unchecked item is a request for evidence.

1. When available, upgrade the previous signed app (0.2.0, code 39) without uninstalling it. Confirm launch and USB detection. Check the installed package and version because beta and stable replace each other.
2. Install MBR, copy a small ISO and ordinary files, and save their hashes. Reconnect and check the detected Ventoy version and Secure Boot status. Run repair and compare file hashes. Boot the ISO on the available computer if possible.
3. Reuse the drive for GPT and repeat the same checks. If exercising Clear Ventoy, do so after file comparisons and record the chosen outcome and the result after reconnect. Use virtual drives for routine checks of both clear modes and multi-slot readers.

Reuse applicable evidence for changes that do not affect storage, USB handling, payloads, or release packaging. Repeat affected checks when those areas change. UI wording changes do not require repeating the full physical sequence. After promotion, repeat a smoke check with the final signed stable APK before publication.

Record unavailable checks, including any missing physical card reader, as untested. Seek additional device reports from Preview users. One device cannot establish universal compatibility. Drives above 2 TiB remain Preview-only until real large-drive evidence is available.

## Signing continuity

The known 0.1.2 APKs use package `io.github.xntso.vendroid`, versionCode 29, and one signer with certificate SHA-256 `b388ad9d2290967480630cbd4a48f4f8c6784305c05da3541ad780821d9fbeb1`. The [evidence record](release-evidence/0.2.0.md) identifies two independently checked Actions artifacts and their APK hashes. This public certificate fingerprint is safe to commit. Keystores, passwords, aliases used as credentials, and secret values remain outside the repository.

Every signed candidate and release must pass `apksigner verify`, match that certificate fingerprint, and report the expected package, versionName, and versionCode. A valid signature alone does not prove continuity with an installed APK. The workflow must fail if the fingerprint changes. Preserve the old keystore through the existing `VENDROID_KEYSTORE_BASE64`, `VENDROID_KEYSTORE_PASSWORD`, `VENDROID_KEY_ALIAS`, and `VENDROID_KEY_PASSWORD` secrets; Gradle receives its decoded path through `VENDROID_KEYSTORE_PATH`.

The final signed stable APK, the owner's promotion decision, and the final physical smoke result remain required before publication. After promotion and a versionCode increment, pushing the version tag validates and signs the final APK and creates a draft GitHub release. Download the APK from that draft or its Actions artifact, complete and record the final physical smoke check, then publish the draft explicitly. A tag push does not publish it automatically. The artifact-only GPT candidate does not satisfy those final steps. Its signature and metadata evidence establish packaging and signing continuity, not a hardware pass.

## Coverage for upcoming releases

When implementing a phase, add its validation to the existing PR workflow in the same change. Keep earlier lifecycle checks running. Record the tested commit, expected outcomes, and supporting artifacts; a new feature is not validated merely because the existing suite passes. Update pinned payload fixtures when the bundled version changes, and test the stable package when a Preview feature is promoted.

| Release | Required additions to automated validation |
| --- | --- |
| 2: GPT | Cover scanner, downgrade, interrupted-update, and capacity regressions listed below. Validate the GPT candidate in the stable package before promotion, then validate the promoted optimized stable package and final signed APK. |
| 3: Secure Boot, Clear Ventoy and USB card readers | Cover enabled and disabled Secure Boot support, detection, update and repair preservation, boot enforcement and the stable restriction. Verify Clear Ventoy confirmation, rejection of unsupported layouts and both outcomes. Exercise slot selection and isolation, empty slots, write protection and card changes. |
| 4: FAT32, NTFS, and UDF | Independently check each formatter's output, mountability, file copying, update preservation, and BIOS/UEFI boot. Exercise format selection, allocation settings, and FAT32 file-size limits. Gate each format on its own results. |
| 5: Non-destructive installation and shrinking | Start with read-only eligibility and installation using existing trailing free space. Test unhealthy and unsupported layouts, file hashes, write boundaries, cache synchronization, interrupted writes, disconnects, durable recovery, and Android battery/wake/cancellation behavior. Add filesystem-checker comparisons and fuzzing. Validate each shrinking engine separately as it is introduced. |

The Release 3 **Secure Boot install switch** stays in Preview until enrollment and reboot pass on two different real UEFI firmware implementations. A second tester can supply the additional evidence. One USB can be reused. Emulation cannot satisfy this hardware check. Release 5 custom shrinking engines also require review by a human filesystem or storage expert. Keep each affected feature in Preview until its own requirements are met.

## Storage regressions and release limits

The initial 3 TiB checks reproduced a zero-capacity error in libaums 0.10.0. Vendroid now uses an adapted SCSI driver with unsigned READ CAPACITY(10), READ CAPACITY(16), true block counts, and READ(16)/WRITE(16) for high or boundary-crossing addresses. Transfers use bounded zero-offset buffers because libusbcommunication 0.3.0 ignores sliced buffer array offsets. Driver tests exercise serialized USB commands, capacity boundaries, high-address preservation, and transfer buffers. The full 3 TiB Appium cases remain required; use the current revision's CI result as evidence, not this implementation description. Sources: [upstream driver](https://github.com/magnusja/libaums/blob/af89120aa434ccd97b985a6d66420c1b7e30a1ad/libaums/src/main/java/me/jahnen/libaums/core/driver/scsi/ScsiBlockDevice.kt), [pinned USB transport source](https://repo.maven.apache.org/maven2/me/jahnen/libaums/libusbcommunication/0.3.0/libusbcommunication-0.3.0-sources.jar).

Focused regression tests also cover primary-header read failure with a valid GPT backup, editable GPT names, refusal to replace an unknown-version payload, metadata-only repair for unknown/newer GPT versions, and preserving sectors 2040 through 2047 by excluding them from update writes. Interrupted updates can still damage other boot or payload regions; these tests do not establish general power-loss recovery.

Further regression tests cover exFAT sizes whose cluster count would otherwise oscillate forever, a SCSI SYNCHRONIZE CACHE after the last write and before verification on install, update, and metadata repair, waiting up to one minute for a slow flush without a reset, tolerance of devices that report the optional command as unsupported, refusal of an unusable payload before any write, and refusal of raw image jobs at the worker. These tests exercise the serialized commands and their order. Emulated USB has no real volatile cache, so they do not prove that a physical drive's data survives unplugging. A device that rejects the command also gives no cache confirmation. Record that gap with the hardware evidence.

Regression tests also cover drives that are slow or unreliable during block I/O. A read or write whose status arrives within 30 seconds, the default Linux SCSI command timeout, completes without a reset or replay; one that never finishes fails without a reset; initialization commands still reset and retry. A drive that returns changed Ventoy payload bytes reports the exact offset of the first difference as a verification failure, not an unknown error. Smaller USB transfers caps each driver call at 240 sectors, rounded down to whole logical blocks, and a full install verifies through that cap. Emulated USB never pauses or corrupts data, so these tests do not prove that a particular cheap or counterfeit drive will now succeed.

Stable GPT and large-capacity permissions are separate. Stable has supported GPT since 0.2.0. Stable and the GPT candidate still refuse drives above 2 TiB. Installation exposes the partition-style selector before Advanced options, with MBR Recommended as the default. The stable lifecycle checks that GPT is offered without a beta prompt and still installs MBR. The candidate lifecycle installs GPT in the stable package. The [0.2.0 evidence record](release-evidence/0.2.0.md) documents that promotion.

References: [Ventoy control plugin](https://www.ventoy.net/en/plugin_control.html), [QEMU device removal](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html), [Ventoy 1.1.15](https://github.com/ventoy/Ventoy/releases/tag/v1.1.15), [Ventoy 1.1.18](https://github.com/ventoy/Ventoy/releases/tag/v1.1.18).
