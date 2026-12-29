import threading
import os
import tempfile
import struct
import hashlib
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path

import appium.webdriver
import pytest

from vendroid import actions as app
from vendroid import package_name
from vendroid.boot_queue import BootQueue, run_lifecycle
from vendroid.config import Config
from vendroid.disk_validation import (
    inspect_image, mounted_data_partition, create_preservation_files,
    verify_preservation_files, damage_gpt_header, seed_payload,
    verify_cleared_exfat, verify_cleared_unallocated,
)
from vendroid.firmware_validation import (
    SecureBootError, linux_boot_required, prepare_boot_files, secure_boot_required, validate_secure_boot,
)
from vendroid.service_recording import ServiceRecording
from vendroid.validation_profiles import (
    CARD_BYTES, LARGE_DRIVE_BYTES, LIFECYCLE_BYTES, configured_profile, configured_version,
)
from vendroid.utils import (
    capture_failure_screen, get_wait, guest_usb_attachment, hide_touch_indicators, restore_touch_indicators,
    wait_for_element,
)

# Built by scripts/make-relabelled-payload.sh from the verified official bundled release.
NEWER_FIXTURE_VERSION = "1.1.99"


@contextmanager
def appium_keepalive(driver: appium.webdriver.Remote, interval_seconds: float = 120):
    """Send a cheap command periodically so a long host-only step cannot end the session.

    The main thread must not use the driver inside this block.
    """
    stop = threading.Event()

    def ping():
        while not stop.wait(interval_seconds):
            try:
                driver.current_package
            except Exception:  # The caller's next real command reports a lost session.
                pass

    thread = threading.Thread(target=ping, name="appium-keepalive", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=30)


def verify_ventoy_options(raw_blockdev: Path, label: str, reserved_mib: int, cluster_size: int):
    with open(raw_blockdev, "rb") as disk:
        mbr = disk.read(512)
        if mbr[446 + 4] == 0xEE:
            disk.seek(2 * 512)
            entries = disk.read(2 * 128)
            partition1_start, = struct.unpack_from("<Q", entries, 32)
            partition2_start, partition2_end = struct.unpack_from("<QQ", entries, 128 + 32)
            actual_reserved = raw_blockdev.stat().st_size - (partition2_end + 34) * 512
        else:
            partition1_start, = struct.unpack_from("<I", mbr, 446 + 8)
            partition2_start, partition2_size = struct.unpack_from("<II", mbr, 462 + 8)
            actual_reserved = raw_blockdev.stat().st_size - (partition2_start + partition2_size) * 512
        assert actual_reserved >= reserved_mib * 1024 * 1024

        disk.seek(partition1_start * 512)
        boot_sector = disk.read(512)
        cluster_heap_offset, = struct.unpack_from("<I", boot_sector, 88)
        root_cluster, = struct.unpack_from("<I", boot_sector, 96)
        actual_cluster_size = 1 << (boot_sector[108] + boot_sector[109])
        assert actual_cluster_size == cluster_size

        root_offset = (
            partition1_start * 512
            + cluster_heap_offset * 512
            + (root_cluster - 2) * actual_cluster_size
        )
        disk.seek(root_offset)
        root = disk.read(actual_cluster_size)
        label_length = root[1]
        actual_label = root[2:2 + label_length * 2].decode("utf-16le")
        assert actual_label == label


class ValidationDrive:
    def __init__(self, qemu, path, device_id, bus, guest_log):
        self.qemu, self.path, self.device_id, self.bus = qemu, path, device_id, bus
        self.guest_log = guest_log
        self.attached = False

    def attach(self, *, during_probe=None):
        with guest_usb_attachment(self.guest_log, during_probe=during_probe):
            self.qemu.add_managed_usb_drive(self.device_id, bus=self.bus, file=self.path)
            self.attached = True

    def detach(self):
        if self.attached:
            self.qemu.detach_usb_drive(self.device_id, managed_node=True)
            self.attached = False


@pytest.fixture
def guest_log(driver, request):
    # Start capture before attaching this test's own image or card reader.
    return Path(Config.LOGCAT_DIR) / f"{request.node.name}.log" if Config.LOGCAT_DIR else None


@pytest.fixture(scope="module")
def validation_bus(qemu, request):
    """Keep the blank stick disconnected between cases. Each case still owns a fresh disk."""
    events = os.environ.get("VENDROID_USB_LOG")
    original = qemu.get_block_device(Config.QEMU_USB_DEV_ID)["inserted"]["image"]
    qemu.detach_usb_drive(Config.QEMU_USB_DEV_ID)
    try:
        yield os.environ.get("VENDROID_TEST_USB_BUS", "uhci.0")
    finally:
        # A failed CI guest shuts down without running the screenshot suite.
        # Never attach another disk to a guest which has lost its connection.
        if not events or not request.session.testsfailed:
            with guest_usb_attachment(Path(events) if events else None):
                qemu.add_usb_drive(Config.QEMU_USB_DEV_ID, bus=Config.QEMU_USB_BUS,
                                   file=original["filename"], format=original["format"])


@pytest.fixture
def validation_drive(qemu, request, validation_bus, guest_log):
    with tempfile.TemporaryDirectory(prefix="vendroid-validation-") as directory:
        path = Path(directory) / "usb.img"
        default_size = LIFECYCLE_BYTES[validation_bus.removesuffix(".0")]
        with path.open("wb") as image:
            image.truncate(getattr(request, "param", default_size))
        drive = ValidationDrive(qemu, path, "validation-usb", validation_bus, guest_log)
        try:
            drive.attach()
            yield drive
        finally:
            drive.detach()


def restart_and_scan(driver, drive=None):
    def restart():
        driver.terminate_app(package_name)
        driver.activate_app(package_name)

    if drive is None:  # The multi-slot reader stays connected during its rescan.
        restart()
    else:
        drive.attach(during_probe=restart)
    # Disposable branch only. Exercise the real pytest failure hooks after an actual install and reattach.
    if (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_REF_NAME") == "ci/bliss-recovery-proof-1e5a3b6"
            and os.environ.get("VENDROID_TEST_CHANNEL") == "preview"
            and os.environ.get("VENDROID_TEST_USB_BUS") == "xhci.0"
            and not Config.QEMU_QMP_PATH.startswith("/tmp/vendroid-guest.")
            and drive is not None and drive.path.stat().st_size == LARGE_DRIVE_BYTES):
        import runpy
        from selenium.common.exceptions import WebDriverException
        print("::notice::Isolated recovery drill. Injecting a simulated socket loss, Mesa trace and offline ADB replies.")
        fixture = runpy.run_path("scripts/test_guest_crash.py")
        logs = Path(Config.LOGCAT_DIR)
        path = logs / (fixture["CASE"] + ".log")
        original = path.rename(logs / "drill-real-guest.log")
        path.write_bytes(original.read_bytes() + b"\n" + fixture["TRACE"].encode())
        (logs / "drill.txt").write_text("Simulated transport loss. The first installation and both guests use live QEMU.")

        def offline(*args, **kwargs):
            raise WebDriverException("Error executing adbExec. Original error: adb: device offline")

        driver.execute_script = offline
        raise WebDriverException("Could not proxy command to the remote server. Original error: socket hang up")
    # A cold-start accessibility query can consume the helper's default 3 s timeout.
    wait_for_element(driver, '//*[@resource-id="installVentoyCTA"]', timeout=15).click()
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)


def assert_detected_version(driver, version):
    wait_for_element(driver, f'//*[contains(@text,"Ventoy {version} is installed") or '
                     f'contains(@text,"Ventoy {version} installed") or '
                     f'contains(@text,"has Ventoy {version},")]', timeout=30)


def complete_operation(driver, action):
    wait_for_element(driver, f'//*[@text="{action}"]', timeout=30)
    wait_for_element(driver, '//*[@resource-id="writeImageButton"]', timeout=30).click()
    app.skip_lay_flat_sheet(driver)
    app.wait_for_success(driver, timeout=240)


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def boot_region_digest(path):
    with path.open("rb") as stream:
        boot_region = stream.read(1024 * 1024)
    assert len(boot_region) == 1024 * 1024
    return hashlib.sha256(boot_region).hexdigest()


def validation_identity(driver, profile):
    assert package_name == profile.package
    version = profile.version(configured_version())
    wait_for_element(driver, f'//*[@text="{profile.app_name} v{version}"]', timeout=15)
    assert driver.current_package == profile.package
    return {"channel": profile.channel, "package": profile.package, "version": version,
            "commit": os.environ["GITHUB_SHA"]}


@pytest.fixture(scope="module")
def pending_firmware():
    # Even a filtered run or early pytest exit must join workers and surface failures.
    with ExitStack() as pending:
        yield pending


@pytest.mark.qemu
def test_ventoy_lifecycle_and_firmware(
    driver: appium.webdriver.Remote,
    validation_drive,
    pending_firmware,
):
    evidence = Path(os.environ["VENDROID_EVIDENCE_DIR"])
    run_lifecycle(
        validation_drive.path, evidence,
        lambda boots: _verify_lifecycle(driver, validation_drive, evidence, boots),
        defer_to=pending_firmware if linux_boot_required(validation_drive.bus) else None,
    )


def _verify_lifecycle(driver, drive, evidence: Path, boots: BootQueue):
    profile = configured_profile()
    style = profile.layout
    evidence.mkdir(parents=True, exist_ok=True)
    identity = {**validation_identity(driver, profile), "layout": style, "usb_bus": drive.bus}
    report = {**identity, "checkpoints": [], "passed": False}
    report_path = evidence / "lifecycle.json"

    def record(name, details=None):
        report["checkpoints"].append({"name": name, "passed": True, "details": details})
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    def verify_preserved(name):
        snapshot = inspect_image(drive.path, style)
        assert snapshot == baseline, f"Disk identity/layout changed during {name}"
        with mounted_data_partition(drive.path) as root:
            verify_preservation_files(root, manifest)
        record(name, snapshot)

    with ServiceRecording(driver, evidence, identity) as recording:
        app.tap_install_ventoy(driver)
        app.select_first_usb_device_if_multiple(driver)
        app.grant_usb_permission(driver)
        app.assert_mirror_controls_without_age(driver)
        selector = wait_for_element(driver, '//*[@resource-id="ventoyInstallPartitionStyleButton"]', timeout=30)
        assert selector.is_displayed(), "Partition style must be shown before opening Advanced options"
        wait_for_element(driver, '//*[@text="MBR (Recommended)"]', timeout=15)
        selector.click()
        gpt_label = "GPT (Preview)" if profile.channel == "preview" else "GPT"
        # Compose exposes the label as enabled even when its owning menu item is disabled.
        gpt_option = wait_for_element(
            driver, f'//*[@text="{gpt_label}"]/ancestor-or-self::*[@clickable="true"][1]', timeout=15,
        )
        gpt_enabled = gpt_option.get_attribute("enabled") == "true"
        driver.save_screenshot(str(evidence / "partition-style-menu.png"))
        assert gpt_enabled == profile.gpt_enabled, "GPT availability differs from the channel policy"
        driver.back()
        record("partition-style-policy", {"default": "mbr", "gpt_enabled": gpt_enabled})
        app.open_ventoy_advanced_options(driver)
        wait_for_element(driver, '//*[@text="MBR (Recommended)"]', timeout=15)
        beta_prompts = driver.find_elements("xpath", '//*[@text="Join Vendroid beta"]')
        if profile.gpt_enabled:
            # GPT is available here, so Advanced options must not send users to the beta for it.
            assert not beta_prompts, "A GPT-enabled channel must not ask users to join the beta"
        else:
            beta_button = wait_for_element(
                driver, '//*[@text="Join Vendroid beta"]/ancestor-or-self::*[@clickable="true"][1]', timeout=15,
            )
            assert beta_button.get_attribute("enabled") == "true"
        # The stable MBR xHCI run installs with the Linux-sized USB commands that the option
        # selects, so the full lifecycle and boot checks below also cover that transfer path.
        small_usb_transfers = profile.channel == "stable" and drive.bus == "xhci.0"
        app.configure_ventoy_options(
            driver, "TOOLS", 1, "64 KiB",
            partition_style=profile.partition_style,
            small_usb_transfers=small_usb_transfers,
        )
        record("install-options", {"small_usb_transfers": small_usb_transfers})
        driver.save_screenshot(str(evidence / "install-confirmation.png"))
        recording.mark("write-confirmation")
        app.confirm_write_image(driver)
        app.skip_lay_flat_sheet(driver)
        recording.capture_active_service()
        app.wait_for_success(driver, timeout=240)
        recording.installed()
    drive.detach()
    baseline = inspect_image(drive.path, style)
    verify_ventoy_options(drive.path, "TOOLS", 1, 64 * 1024)
    with mounted_data_partition(drive.path, writable=True) as root:
        manifest = create_preservation_files(root)
        prepare_boot_files(root, Path(os.environ["VENDROID_BOOT_PROBE_ISO"]))
    (evidence / "preservation-sha256.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    record("install-and-file-copy", baseline)
    secure_boot_error = None
    if secure_boot_required(drive.bus):
        # Vendroid installs Ventoy with Secure Boot support. Enforced OVMF must boot the probe
        # once the VTOYEFI certificate is in MokList, and must refuse the same disk without it.
        secure_boot = {**identity, "layout": style, "expected_secure_boot": True, "passed": False}
        try:
            secure_boot["vtoyefi"] = inspect_image(drive.path, style, expected_secure_boot=True)["secure_boot"]
            with appium_keepalive(driver):
                secure_boot["boot"] = validate_secure_boot(
                    drive.path, evidence / "secure-boot", expected_secure_boot=True)
            secure_boot["passed"] = True
        except (SecureBootError, ValueError, OSError) as error:
            # Keep the lifecycle running; the test fails after its other checkpoints.
            secure_boot_error = error
            secure_boot["error"] = str(error)
            secure_boot["boot"] = getattr(error, "report", None)
        (evidence / "secure-boot.json").write_text(json.dumps(secure_boot, indent=2), encoding="utf-8")
    # Secure Boot uses the detached original first. Only verified private
    # copies can be booting while Android writes to the original again.
    boots.submit("boot-after-install", "boot-install")
    if linux_boot_required(drive.bus):
        boots.submit("linux-boot-after-install", "linux-boot-install",
                     linux_iso=Path(os.environ["VENDROID_LINUX_BOOT_ISO"]))

    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    sb_status = wait_for_element(driver, '//*[@resource-id="ventoySecureBootStatus"]', timeout=15)
    assert sb_status.get_attribute("text") == "Secure Boot: Enabled"
    record("idle-usb-reconnect-and-version-detection")
    complete_operation(driver, "Repair")
    drive.detach()
    verify_preserved("healthy-repair")
    boots.submit("boot-after-healthy-repair", "boot-healthy-repair")

    if style == "gpt":
        for damaged_copy in ("primary", "backup"):
            damage_gpt_header(drive.path, damaged_copy)
            restart_and_scan(driver, drive)
            assert_detected_version(driver, os.environ["VENTOY_VERSION"])
            complete_operation(driver, "Repair")
            drive.detach()
            verify_preserved(f"{damaged_copy}-gpt-repair")
            boots.submit(f"boot-after-{damaged_copy}-gpt-repair", f"boot-{damaged_copy}-repair")

    fixtures = Path(os.environ["VENDROID_PAYLOAD_FIXTURES"])
    seed_payload(drive.path, fixtures / "ventoy-1.1.15-linux.tar.gz", style)
    restart_and_scan(driver, drive)
    assert_detected_version(driver, "1.1.15")
    complete_operation(driver, "Update")
    drive.detach()
    verify_preserved("old-to-bundled-update")
    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    drive.detach()
    record("updated-version-detected")
    boots.submit("boot-after-update", "boot-update")

    # No real release is newer than the bundled one: the official boot files relabelled 1.1.99.
    seed_payload(drive.path, fixtures / f"ventoy-{NEWER_FIXTURE_VERSION}-linux.tar.gz", style)
    before_downgrade = file_digest(drive.path)
    before_boot = boot_region_digest(drive.path)
    # Reconnect twice: the newer version and blocked action must survive the
    # first scan. Keep Android's normal storage services running throughout.
    for _ in range(2):
        try:
            restart_and_scan(driver, drive)
            assert_detected_version(driver, NEWER_FIXTURE_VERSION)
            wait_for_element(driver, '//*[contains(@text,"Downgrade is blocked")]', timeout=30)
            button = wait_for_element(driver, '//*[@resource-id="writeImageButton"]', timeout=15)
            assert button.get_attribute("enabled") == "false"
            driver.terminate_app(package_name)
        finally:
            drive.detach()
    after_downgrade = file_digest(drive.path)
    after_boot = boot_region_digest(drive.path)
    (evidence / "downgrade-check.json").write_text(json.dumps({
        "automounter": "normal", "detected_version_after_reconnect": NEWER_FIXTURE_VERSION,
        "newer_fixture": "Official bundled-version boot files; only the VTOYEFI version line is relabelled.",
        "before_image_sha256": before_downgrade, "after_image_sha256": after_downgrade,
        "image_bytes_unchanged": before_downgrade == after_downgrade,
        "before_boot_sha256": before_boot, "after_boot_sha256": after_boot,
        "boot_region_unchanged": before_boot == after_boot,
        "limitation": "Whole-image hashes are diagnostic: Android may update filesystem metadata. "
                      "This test does not establish zero I/O writes or unchanged VTOYEFI bytes.",
    }, indent=2), encoding="utf-8")
    assert after_boot == before_boot, "Boot code changed while downgrade was blocked"
    verify_preserved("newer-version-blocked-and-preserved")
    if secure_boot_error is not None:
        raise secure_boot_error
    return report


@pytest.mark.qemu
# Skip before fixture setup so UHCI jobs neither start a driver nor attach the 3 TiB image.
@pytest.mark.skipif(os.environ.get("VENDROID_TEST_USB_BUS") != "xhci.0",
                    reason="Large-capacity case runs once per channel on xHCI")
@pytest.mark.parametrize("validation_drive", [LARGE_DRIVE_BYTES], indirect=True)
def test_large_sparse_drive_policy(driver, validation_drive):
    drive = validation_drive
    profile = configured_profile()
    identity = {**validation_identity(driver, profile), "usb_bus": drive.bus,
                "bytes": drive.path.stat().st_size}
    app.tap_install_ventoy(driver)
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)
    evidence = Path(os.environ["VENDROID_EVIDENCE_DIR"])
    if not profile.supports_large_drives:
        wait_for_element(driver, '//*[@resource-id="ventoyRequiresPreview"]', timeout=30)
        beta_button = wait_for_element(
            driver, '//*[@text="Join Vendroid beta"]/ancestor-or-self::*[@clickable="true"][1]', timeout=15,
        )
        assert beta_button.get_attribute("enabled") == "true"
        button = wait_for_element(driver, '//*[@resource-id="writeImageButton"]', timeout=15)
        assert button.get_attribute("enabled") == "false"
        driver.terminate_app(package_name)
        drive.detach()
        assert drive.path.stat().st_blocks == 0, f"{profile.channel} wrote to a blocked sparse drive"
        result = {"passed": True, "blocked_without_writes": True}
    else:
        app.open_ventoy_advanced_options(driver)
        app.configure_ventoy_options(driver, "LARGE", 1, "64 KiB", partition_style="GPT (Preview)")
        app.confirm_write_image(driver)
        app.skip_lay_flat_sheet(driver)
        app.wait_for_success(driver, timeout=300)
        drive.detach()
        result = inspect_image(drive.path, "gpt")
        with mounted_data_partition(drive.path, writable=True) as root:
            manifest = create_preservation_files(root)
        restart_and_scan(driver, drive)
        assert_detected_version(driver, os.environ["VENTOY_VERSION"])
        driver.terminate_app(package_name)
        drive.detach()
        assert inspect_image(drive.path, "gpt") == result
        with mounted_data_partition(drive.path) as root:
            verify_preservation_files(root, manifest)
        result = {"passed": True, "simulated_large_drive": result}
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "large-drive.json").write_text(json.dumps({**identity, **result}, indent=2), encoding="utf-8")


def install_with_profile(driver, profile, label):
    app.open_ventoy_advanced_options(driver)
    app.configure_ventoy_options(driver, label, 1, "64 KiB", partition_style=profile.partition_style)
    app.confirm_write_image(driver)
    app.skip_lay_flat_sheet(driver)
    app.wait_for_success(driver, timeout=240)


def selected_reader_lun(driver):
    # A slot appears as soon as discovery finishes. Wait for its scan to
    # enable the footer before opening the menu or starting an installation.
    wait_for_element(driver, '//*[@resource-id="writeImageButton" and @enabled="true"]', timeout=30)
    app.reveal_confirmation_control(driver, "ventoyLunSelectorButton", direction="down")
    label = get_wait(driver, 15).until(lambda d: d.find_element(
        "xpath", '//*[@resource-id="ventoyLunSelectorButton"]/descendant-or-self::*[starts-with(@text,"Slot ")]',
    ).get_attribute("text"))
    warning = wait_for_element(driver, '//*[@resource-id="ventoyConfirmationSlot"]', timeout=15)
    assert warning.is_displayed() and warning.get_attribute("text") == label, \
        "The fixed warning must identify the same slot and capacity as the selector"
    return int(label.split()[1]) - 1  # UI labels are one-based.


def select_reader_card(driver, lun, *, evidence=None):
    wait_for_element(driver, '//*[@resource-id="ventoyLunSelectorButton"]').click()
    wait_for_element(driver, '//*[@resource-id="ventoyLunOption_3"]', timeout=15)
    options = driver.find_elements("xpath", '//*[starts-with(@resource-id,"ventoyLunOption_")]')
    offered = sorted(int(row.get_attribute("resource-id").split("_")[-1]) for row in options)
    if evidence is not None:
        driver.save_screenshot(str(evidence / "card-reader-slots.png"))
    assert offered == [1, 2, 3]
    option = f'//*[@resource-id="ventoyLunOption_{lun}"]'
    wait_for_element(driver, option).click()
    get_wait(driver, 15).until_not(lambda d: d.find_elements("xpath", option))
    selected = selected_reader_lun(driver)
    assert selected == lun
    return offered, selected


@pytest.mark.qemu
@pytest.mark.skipif(os.environ.get("VENDROID_TEST_USB_BUS") != "xhci.0",
                    reason="Multi-slot card reader runs once per channel on xHCI")
def test_card_reader_installs_only_on_selected_slot(driver, qemu, validation_bus, guest_log, tmp_path):
    profile = configured_profile()
    evidence = Path(os.environ["VENDROID_EVIDENCE_DIR"])
    evidence.mkdir(parents=True, exist_ok=True)
    report = {**validation_identity(driver, profile), "usb_bus": validation_bus,
              "layout": profile.layout, "cards": {}}

    def save():
        (evidence / "card-reader.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    # LUN 0 is an empty optical slot. Give the disks the same capacity but
    # distinct contents. No mountable filesystems means Android's normal
    # storage services have no filesystem metadata to update on bystanders.
    slots = [{"lun": 0, "driver": "scsi-cd"}]
    cards = {lun: tmp_path / f"card-{lun}.img" for lun in (1, 2, 3)}
    for lun, path in cards.items():
        with path.open("wb") as image:
            image.truncate(CARD_BYTES)
            for offset in (0, CARD_BYTES // 2, CARD_BYTES - 512):
                image.seek(offset)
                image.write(f"Vendroid card {lun}, offset {offset}\n".encode())
        slots.append({"lun": lun, "file": path, "read_only": lun == 3})
        report["cards"][str(lun)] = {"read_only": lun == 3, "before_sha256": file_digest(path)}
    save()

    original_settings = {}
    attached = False
    installed = False
    try:
        with guest_usb_attachment(guest_log):
            qemu.add_managed_usb_card_reader("card-reader", bus=validation_bus, slots=slots)
            attached = True
        try:
            hide_touch_indicators(driver, original_settings)
        except Exception as error:
            # Overlay-free documentation captures are optional. The USB assertions still run.
            report["overlay_error"] = type(error).__name__
        app.tap_install_ventoy(driver)
        app.select_first_usb_device_if_multiple(driver)
        app.grant_usb_permission(driver)
        report["initial_lun"] = selected_reader_lun(driver)
        assert report["initial_lun"] == 1
        report["offered_luns"], report["selected_lun"] = select_reader_card(driver, 2, evidence=evidence)
        driver.save_screenshot(str(evidence / "card-reader-selected.png"))
        save()
        app.reveal_confirmation_control(driver, "ventoyAdvancedOptionsButton", direction="up")
        install_with_profile(driver, profile, "SLOT3")
        installed = True

        # Reopen the same reader, identify the installed card in the destructive
        # dialog and cancel. The independent host inspection below must still find it intact.
        restart_and_scan(driver)
        assert selected_reader_lun(driver) == report["initial_lun"]
        _, selected = select_reader_card(driver, 2)
        label = wait_for_element(driver, '//*[@resource-id="ventoyConfirmationSlot"]').get_attribute("text")
        app.reveal_confirmation_control(driver, "ventoyClearButton", direction="up").click()
        warning = wait_for_element(driver, '//*[@resource-id="ventoyClearWarning"]', timeout=15)
        assert label in warning.get_attribute("text")
        driver.save_screenshot(str(evidence / "card-reader-clear.png"))
        wait_for_element(driver, '//*[@resource-id="ventoyClearCancelButton"]').click()
        get_wait(driver, 15).until_not(lambda d: d.find_elements("xpath", '//*[@resource-id="ventoyClearWarning"]'))
        assert selected_reader_lun(driver) == selected
        report["cancelled_clear_lun"] = selected
    except Exception:
        # Disconnecting the reader closes the confirmation screen before pytest's normal capture.
        capture_failure_screen(driver, evidence, "card-reader-connected")
        raise
    finally:
        report["restore_errors"] = restore_touch_indicators(driver, original_settings)
        if attached:
            qemu.detach_usb_card_reader("card-reader", luns_with_media=list(cards))
        for lun, path in cards.items():
            report["cards"][str(lun)]["after_sha256"] = file_digest(path)
        save()

        # A lost Android session during the rescan must never hide a bad install
        # or a change to a neighboring card. Check the detached images first.
        if installed:
            for lun, card in report["cards"].items():
                changed = card["before_sha256"] != card["after_sha256"]
                assert changed == (lun == "2"), f"Unexpected change status for card LUN {lun}: {changed}"
            report["installed"] = inspect_image(cards[2], profile.layout, expected_secure_boot=True)
            verify_ventoy_options(cards[2], "SLOT3", 1, 64 * 1024)
            save()
    report["passed"] = True
    save()


def clear_ventoy(driver, mode_tag, expected_result):
    wait_for_element(driver, '//*[@resource-id="ventoyClearButton"]', timeout=30).click()
    warning = wait_for_element(driver, '//*[@resource-id="ventoyClearWarning"]', timeout=15)
    assert "will be erased" in warning.get_attribute("text"), "Clear Ventoy must warn before erasing"
    wait_for_element(driver, f'//*[@resource-id="{mode_tag}"]', timeout=15).click()
    wait_for_element(driver, '//*[@resource-id="ventoyClearConfirmButton"]', timeout=15).click()
    app.skip_lay_flat_sheet(driver)
    app.wait_for_success(driver, timeout=240)
    outcome = wait_for_element(driver, '//*[@resource-id="ventoyClearedDescription"]', timeout=15)
    assert expected_result in outcome.get_attribute("text")


def assert_clear_not_offered(driver, write_enabled):
    button = wait_for_element(driver, '//*[@resource-id="writeImageButton"]', timeout=15)
    assert button.get_attribute("enabled") == ("true" if write_enabled else "false")
    assert not driver.find_elements("xpath", '//*[@resource-id="ventoyClearButton"]'), \
        "Clear Ventoy must only be offered for a recognized Ventoy drive"


@pytest.mark.qemu
# Each channel clears its own install layout once; xHCI keeps the two installs fast.
@pytest.mark.skipif(os.environ.get("VENDROID_TEST_USB_BUS") != "xhci.0",
                    reason="Clear Ventoy runs once per channel on xHCI")
def test_clear_ventoy_to_exfat_and_unallocated(driver, validation_drive):
    drive = validation_drive
    profile = configured_profile()
    style = profile.layout
    evidence = Path(os.environ["VENDROID_EVIDENCE_DIR"])
    evidence.mkdir(parents=True, exist_ok=True)
    report = {**validation_identity(driver, profile), "layout": style, "usb_bus": drive.bus}
    report_path = evidence / "clear-ventoy.json"

    def save():
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    app.tap_install_ventoy(driver)
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)
    install_with_profile(driver, profile, "CLEARME")
    drive.detach()
    report["installed"] = inspect_image(drive.path, style)
    save()

    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    clear_ventoy(driver, "ventoyClearModeExFat", "exFAT partition")
    drive.detach()
    # Drives up to 2 TiB get MBR, which every OS reads, whatever Ventoy's layout was.
    report["exfat"] = verify_cleared_exfat(drive.path)
    assert report["exfat"]["style"] == "mbr"
    save()

    restart_and_scan(driver, drive)
    wait_for_element(driver, '//*[contains(@text,"already has partitions")]', timeout=30)
    assert_clear_not_offered(driver, write_enabled=False)
    report["exfat_rescan"] = "existing-partitions"
    save()

    # Only Force install may replace the exFAT partition with Ventoy again.
    driver.terminate_app(package_name)
    driver.activate_app(package_name)
    wait_for_element(driver, '//*[@text="Force install"]/ancestor-or-self::*[@clickable="true"][1]',
                     timeout=15).click()
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)
    install_with_profile(driver, profile, "CLEARME")
    drive.detach()
    reinstalled = inspect_image(drive.path, style)

    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    clear_ventoy(driver, "ventoyClearModeUnallocated", "unallocated")
    drive.detach()
    # The reinstalled layout locates the old VTOYEFI partition, which must be wiped too.
    report["unallocated"] = verify_cleared_unallocated(drive.path, reinstalled)
    save()

    restart_and_scan(driver, drive)
    wait_for_element(driver, '//*[contains(@text,"Ready to install Ventoy")]', timeout=30)
    assert_clear_not_offered(driver, write_enabled=True)
    driver.terminate_app(package_name)
    report["unallocated_rescan"] = "ready-to-install"
    report["passed"] = True
    save()


@pytest.mark.qemu
@pytest.mark.skipif(os.environ.get("VENDROID_TEST_USB_BUS") != "xhci.0",
                    reason="Secure Boot toggle and disabled-state validation runs once per channel on xHCI")
def test_secure_boot_toggle_detection_and_preservation(driver, validation_drive, pending_firmware):
    drive = validation_drive
    profile = configured_profile()
    style = profile.layout
    evidence = Path(os.environ["VENDROID_EVIDENCE_DIR"])
    evidence.mkdir(parents=True, exist_ok=True)
    report_path = evidence / "secure-boot-policy.json"
    report = {**validation_identity(driver, profile), "layout": style, "usb_bus": drive.bus}

    def save():
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    app.tap_install_ventoy(driver)
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)
    if profile.channel != "preview":
        app.open_ventoy_advanced_options(driver)
        app.assert_secure_boot_toggle_locked(driver)
        driver.terminate_app(package_name)
        report.update({"toggle_enabled": False, "default_checked": True, "passed": True})
        save()
        return

    app.open_ventoy_advanced_options(driver)
    app.configure_ventoy_options(
        driver, "SB_OFF", 1, "64 KiB",
        partition_style=profile.partition_style,
        secure_boot=False,
    )
    app.confirm_write_image(driver)
    app.skip_lay_flat_sheet(driver)
    app.wait_for_success(driver, timeout=240)
    drive.detach()
    report["toggle_enabled"] = True
    report["expected_secure_boot"] = False
    report["vtoyefi"] = inspect_image(drive.path, style, expected_secure_boot=False)["secure_boot"]
    save()

    with mounted_data_partition(drive.path, writable=True) as root:
        prepare_boot_files(root, Path(os.environ["VENDROID_BOOT_PROBE_ISO"]))
    with appium_keepalive(driver):
        # Let independent storage tests run during the firmware checks, but
        # never start a second set of firmware guests on the same runner.
        pending_firmware.close()
        report["boot"] = validate_secure_boot(
            drive.path, evidence / "secure-boot-disabled", expected_secure_boot=False)
    save()

    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    status_before = wait_for_element(driver, '//*[@resource-id="ventoySecureBootStatus"]', timeout=15)
    assert status_before.get_attribute("text") == "Secure Boot: Disabled"
    report["detected_before_repair"] = status_before.get_attribute("text")
    save()

    # Repair replaces VTOYEFI from the Secure-Boot-enabled bundled payload and must preserve off.
    complete_operation(driver, "Repair")
    drive.detach()
    report["repaired_vtoyefi"] = inspect_image(drive.path, style, expected_secure_boot=False)["secure_boot"]
    save()

    restart_and_scan(driver, drive)
    assert_detected_version(driver, os.environ["VENTOY_VERSION"])
    status_after = wait_for_element(driver, '//*[@resource-id="ventoySecureBootStatus"]', timeout=15)
    assert status_after.get_attribute("text") == "Secure Boot: Disabled"
    report["detected_after_repair"] = status_after.get_attribute("text")
    driver.terminate_app(package_name)
    report["passed"] = True
    save()


@pytest.mark.qemu
def test_mirror_check_starts_without_age_entry(driver, validation_drive):
    # This isolated drive is scanned only. Never install the mirror result into it.
    app.tap_install_ventoy(driver)
    app.select_first_usb_device_if_multiple(driver)
    app.grant_usb_permission(driver)
    app.assert_mirror_controls_without_age(driver)
    wait_for_element(driver, '//*[@resource-id="ventoyOnlineUpdateButton"]', timeout=15).click()
    wait_for_element(driver, '//*[@resource-id="ventoyMirrorRequestStarted"]', timeout=15)
    assert not driver.find_elements(
        "xpath", '//*[@resource-id="onlineBirthDay" or @resource-id="onlineBirthMonth" '
        'or @resource-id="onlineBirthYear" or @resource-id="onlineAccessRestricted"]',
    ), "Selecting a mirror update must start the request without an age prompt"
