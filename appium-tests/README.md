# Vendroid end-to-end tests

Vendroid uses Python, pytest, Appium, and QEMU to exercise the Android UI and USB mass-storage flows.

## Test layout

- `tests/test_vendroid_smoke.py` checks the Vendroid home screen and primary Ventoy action.
- `tests/test_qemu.py` covers QEMU USB hotplugging and Ventoy operations.

## Continuous integration

GitHub Actions is the authoritative test environment.

1. Build stable, Preview and GPT candidate APKs from shared verified inputs.
2. Restore or prepare a separate Bliss OS VM for each APK and controller.
3. Start the headless guest with `scripts/run-bliss.sh`, install the APK through ADB and retain its identity and hash.
4. Run the USB lifecycle and mirror tests on both controllers. UHCI also runs language and smoke checks. xHCI runs the full storage policy and Secure Boot cases.
5. Boot verified copies of the detached disk through BIOS and UEFI while Android continues. On xHCI, independent storage tests can overlap these boots. Pytest collects every result by module teardown before marking the lifecycle report as passed.
6. Check the six evidence sets against the Android reports. Retain diagnostics for 30 days.

Within a VM, each pytest invocation shares one UiAutomator2 connection. Each case clears app data, launches the activity and writes its own logcat. A failed reset stops the case. The separate store screenshot invocation starts a new connection.

See [the validation guide](../docs/validation.md) for automated layout, preservation, update, reconnect, repair, large-capacity and firmware boot coverage, the PowerShell command that starts it remotely, and the minimal one-USB physical check.

## Requirements for another environment

- Android SDK and ADB.
- Python 3.12 or newer and [`uv`](https://docs.astral.sh/uv/).
- Node.js and npm for Appium.
- `7z`, `qemu-img`, and `qemu-system-x86_64` for VM tests.

Install Appium dependencies from this directory with `npm ci`. Prepare and start the VM with the scripts under `scripts/`.

> [!WARNING]
> Tests run against a physical device can completely erase the connected USB drive. The QEMU environment is preferred because its virtual drive is disposable.

If proxy variables are set, exclude the local Appium and ADB endpoints with `NO_PROXY=127.0.0.1,localhost,127.0.0.10`.
