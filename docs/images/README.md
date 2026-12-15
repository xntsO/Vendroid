# README screenshots

These images are real app screens. Nothing here is a mock-up or an edited capture.

| File | Screen |
| --- | --- |
| [Home](home.png) | Vendroid 0.3.0-beta on the test VM. |
| [Install confirmation](install-confirmation.png) | A blank USB drive before installation. |
| [Advanced options](install-options.png) | The beta Secure Boot switch and other install settings. |
| [Card selection](card-reader-slots.png) | Three cards have the same capacity. The empty first slot is absent. |
| [Selected card](card-reader-selected.png) | The picker and the erase warning both identify Slot 3. |

## Source

GitHub Actions [run 49575320588](https://github.com/xntsO/Vendroid/actions/runs/49575320588)
tested [commit `22c43de`](https://github.com/xntsO/Vendroid/commit/22c43deb9562f3d3d19f00d636a42bfcfcfdeae1)
on Bliss OS at 1280 × 800. The Preview test APK used package `io.github.xntso.vendroid`,
version `0.3.0-beta` and code 40. All five images come from
[`qemu-diagnostics-preview-xhci`](https://github.com/xntsO/Vendroid/actions/runs/49575320588/artifacts/16901990274).

The [screenshot test](../../appium-tests/tests/test_store_screenshots.py) saved the first
three images in `validation/store-screenshots/` without starting an installation.
The [USB reader test](../../appium-tests/tests/test_qemu.py) saved the two card views
in `validation/` before installing to Slot 3. Both neighboring images kept their original
hashes. See the [test record](../release-evidence/0.3.0.md#branch-verification).

| File | SHA-256 |
| --- | --- |
| `home.png` | `8a80858c1e22d7be67a49517da812e341b415803f968780de8d3734ea3a648a5` |
| `install-confirmation.png` | `c0ccdb663e455d7836b4a1c446c9054af9018fe5d135d929c3c3902037aebe9e` |
| `install-options.png` | `8f9f2251ce406422fd68d825e529196147b704b1b139658b39a85be2e03cc265` |
| `card-reader-slots.png` | `472cbfd71419553845691c3028966bcc2181116c1dfd0ce806d1638614a9b258` |
| `card-reader-selected.png` | `fe0a24de253a55ec9dee71c6c015de33e2f24509c08dd5cf30262c45bcf6423e` |

## Updating them

Download the same artifact from a newer successful run and replace the files. Update the
run, commit, and hashes above.

Phone screenshots would suit the README better than the tablet layout. To add them, take
these on a phone in portrait and save them here with these names, then point the README at
them:

| File | Screen |
| --- | --- |
| `phone-home.png` | Home screen with **Install Ventoy**. |
| `phone-confirm.png` | Confirmation screen after granting USB access, showing the drive and the warning. |
| `phone-options.png` | **Advanced options** sheet. |
| `phone-progress.png` | Progress screen during an install. |
| `phone-success.png` | Success screen after the install. |
| `phone-update.png` | Confirmation screen for a drive that already has Ventoy, showing **Update** or **Repair**. |

Hide anything personal in the status bar first. Do not use mock-ups or edited captures.
