"""CI-only boot checks for a detached, raw whole-disk Ventoy image.

The caller mounts the data partition, calls prepare_boot_files, unmounts it,
detaches loop devices AND removes Bliss's QEMU block backend before verification.
Keep the image detached until this call returns. No physical device is opened.
Ubuntu runtime dependencies: qemu-system-x86, seabios, ovmf. validate_secure_boot
also needs virt-fw-vars from the pinned virt-firmware PyPI release.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .disk_validation import extract_vtoyefi_mok_certificate, inspect_vtoyefi_secure_boot


BOOT_MARKER = "VENDROID_CI_BOOT_OK"
PROBE_IMAGE = "/vendroid-ci-boot-probe.iso"
BOOT_TIMEOUT_SECONDS = 180
LIMITATIONS = [
    "Validates only this GRUB probe through Ventoy under emulated x86 BIOS and/or x64 UEFI.",
    "Does not validate Secure Boot, vendor firmware, physical USB hardware, or OS compatibility.",
    "The caller must confirm QMP device and block-backend removal and keep the image detached. "
    "Loop-device checks and QEMU's normal image locks are not a system-wide ownership guarantee.",
]


LINUX_IMAGE = "/vendroid-ci-alpine.iso"
LINUX_BOOT_CONFIG = "/ventoy/vendroid-ci-alpine-grub.cfg"
LINUX_SYSLINUX_CONFIG = "/ventoy/vendroid-ci-alpine-syslinux.cfg"
# Emulated USB is slow without KVM; Ventoy's hook must find the disk and mount the ISO.
LINUX_BOOT_TIMEOUT_SECONDS = 600
LINUX_BANNER = "Welcome to Alpine Linux"
LINUX_LOGIN_PROMPT = "login:"
# Alpine standard's own entries with the serial console in place of "quiet". Ventoy
# boots the ISO's GRUB config under UEFI and its ISOLINUX config under BIOS;
# conf_replace substitutes both without changing the ISO. Alpine's minimal virt
# kernel cannot be used: Ventoy's hook then fails to mount the boot media.
# Each replacement stays within the ISO sector of the file it replaces.
LINUX_GRUB_CONFIG = """set timeout=1

menuentry "Linux lts" {
linux /boot/vmlinuz-lts modules=loop,squashfs,sd-mod,usb-storage console=ttyS0,115200
initrd /boot/initramfs-lts
}
"""
LINUX_SYSLINUX_CONFIG_TEXT = """TIMEOUT 10
PROMPT 0
DEFAULT lts

LABEL lts
KERNEL /boot/vmlinuz-lts
INITRD /boot/initramfs-lts
APPEND modules=loop,squashfs,sd-mod,usb-storage console=ttyS0,115200
"""
# One Linux boot per channel and layout is enough; the uhci jobs keep their duration.
# It also attaches the disk through xHCI: over emulated EHCI, Ventoy's Alpine hook spent
# about 450 s reading the boot media before Alpine continued.
LINUX_BOOT_CONTROLLER = "xhci"
USB_CONTROLLER_DEVICES = {"ehci": "usb-ehci", "xhci": "qemu-xhci"}
LINUX_LIMITATIONS = [
    "Boots one pinned Alpine Linux ISO through Ventoy's Linux hook under emulated x86 BIOS and/or x64 UEFI.",
    "Its GRUB and ISOLINUX entries are replaced through Ventoy's conf_replace plugin only to add a serial console.",
    "Does not validate Secure Boot, vendor firmware, physical USB hardware, or other distributions.",
]


class FirmwareBootError(AssertionError):
    """A requested mode failed; report and report.json retain all diagnostics."""

    def __init__(self, report: dict):
        self.report = report
        checkpoint = report.get("checkpoint") or {}
        failed = []
        for mode, result in report["modes"].items():
            if result["passed"]:
                continue
            detail = mode.upper()
            if result.get("timed_out"):
                detail += f" timed out after {result['timeout_seconds']}s"
            if result.get("screenshot"):
                detail += f", see {mode}/screen.ppm"
            failed.append(detail)
        message = f"{checkpoint.get('name', 'Firmware boot')} failed ({', '.join(failed)})."
        if earlier := checkpoint.get("previous_probe_pass"):
            message += f" Same image passed {earlier}."
        super().__init__(f"{message} Report at {report['report_path']}")


def prepare_boot_files(mount_root: str | Path, probe_iso: str | Path) -> dict:
    """Copy the probe and replace the fixture's /ventoy/ventoy.json.

    mount_root must already be the mounted data partition. This helper neither
    mounts nor unmounts it. The caller must unmount successfully to flush writes.
    Control values are strings as required by the official plugin schema:
    https://www.ventoy.net/en/plugin_control.html
    """
    root = Path(mount_root).resolve(strict=True)
    probe = Path(probe_iso).resolve(strict=True)
    if not root.is_dir() or not root.is_mount():
        raise ValueError(f"Expected a mounted data partition: {root}")
    if not probe.is_file():
        raise ValueError(f"Expected a regular probe ISO: {probe}")
    with probe.open("rb") as source:
        source.seek(16 * 2048 + 1)
        if source.read(5) != b"CD001":
            raise ValueError(f"Probe is not an ISO9660 image: {probe}")

    destination = root / PROBE_IMAGE.lstrip("/")
    config_dir = root / "ventoy"
    config_path = config_dir / "ventoy.json"
    for path in (destination, config_dir, config_path):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Refusing a boot-file path outside the mounted fixture: {path}")
    config_dir.mkdir(exist_ok=True)
    if destination.resolve() != probe:
        shutil.copyfile(probe, destination)
    config = {
        "control": [
            {"VTOY_DEFAULT_IMAGE": PROBE_IMAGE},
            {"VTOY_MENU_TIMEOUT": "2"},
            {"VTOY_SECONDARY_BOOT_MENU": "1"},
            {"VTOY_SECONDARY_TIMEOUT": "2"},
        ]
    }
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return {"probe_iso": str(destination), "ventoy_json": str(config_path), "control": config["control"]}


def _linux_fixture_paths(mount_root: str | Path) -> tuple[Path, Path, Path, Path, Path]:
    root = Path(mount_root).resolve(strict=True)
    if not root.is_dir() or not root.is_mount():
        raise ValueError(f"Expected a mounted data partition: {root}")
    paths = (
        root / LINUX_IMAGE.lstrip("/"), root / LINUX_BOOT_CONFIG.lstrip("/"),
        root / LINUX_SYSLINUX_CONFIG.lstrip("/"), root / "ventoy" / "ventoy.json",
    )
    for path in (*paths, root / "ventoy"):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Refusing a boot-file path outside the mounted fixture: {path}")
    return root, *paths


def prepare_linux_boot_files(mount_root: str | Path, linux_iso: str | Path) -> dict:
    """Copy the pinned Alpine ISO and make Ventoy boot it with a serial console.

    Replaces /ventoy/ventoy.json on the private Linux checkpoint only.
    The caller verifies the ISO's pinned SHA-256 before copying.
    https://www.ventoy.net/en/plugin_bootconf_replace.html
    """
    root, destination, boot_config, syslinux_config, config_path = _linux_fixture_paths(mount_root)
    source = Path(linux_iso).resolve(strict=True)
    if not source.is_file():
        raise ValueError(f"Expected a regular Linux ISO: {source}")
    with source.open("rb") as image:
        image.seek(16 * 2048 + 1)
        if image.read(5) != b"CD001":
            raise ValueError(f"Linux image is not an ISO9660 image: {source}")
    config_path.parent.mkdir(exist_ok=True)
    shutil.copyfile(source, destination)
    boot_config.write_text(LINUX_GRUB_CONFIG, encoding="utf-8")
    syslinux_config.write_text(LINUX_SYSLINUX_CONFIG_TEXT, encoding="utf-8")
    config = {
        "control": [
            {"VTOY_DEFAULT_IMAGE": LINUX_IMAGE},
            {"VTOY_MENU_TIMEOUT": "2"},
            {"VTOY_SECONDARY_BOOT_MENU": "1"},
            {"VTOY_SECONDARY_TIMEOUT": "2"},
        ],
        "conf_replace": [
            {"iso": LINUX_IMAGE, "org": "/boot/grub/grub.cfg", "new": LINUX_BOOT_CONFIG},
            {"iso": LINUX_IMAGE, "org": "/boot/syslinux/syslinux.cfg", "new": LINUX_SYSLINUX_CONFIG},
        ],
    }
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return {"linux_iso": str(destination), "boot_config": str(boot_config),
            "syslinux_config": str(syslinux_config), "ventoy_json": str(config_path),
            "control": config["control"], "conf_replace": config["conf_replace"]}


def _check_detached_disk(image: Path) -> None:
    if not stat.S_ISREG(image.stat().st_mode):
        raise ValueError(f"Expected a detached regular raw disk image, not a device: {image}")
    with image.open("rb") as disk:
        mbr = disk.read(512)
        if mbr[:4] == b"QFI\xfb":
            raise ValueError("Convert the detached QCOW2 candidate to a raw whole-disk image first")
        if len(mbr) != 512 or mbr[510:512] != b"\x55\xaa" or not any(mbr[446:510]):
            raise ValueError("Candidate must contain a whole-disk partition table")
        # grub-mkrescue ISOs can be hybrid disks. Reject them even if renamed .img.
        disk.seek(16 * 2048 + 1)
        if disk.read(5) == b"CD001":
            raise ValueError("An ISO cannot be the boot disk; supply the Ventoy disk containing the probe")

    for backing in Path("/sys/block").glob("loop*/loop/backing_file"):
        try:
            name = backing.read_text().strip()
            if name and Path(name).resolve() == image:
                raise ValueError(f"Detach the loop device before validation: {backing}")
        except FileNotFoundError:
            continue  # A loop device disappeared during enumeration.

    # The caller confirms device_del completion and drive_del/query-block absence.
    # Do not inspect other QEMU processes' /proc/<pid>/fd: Bliss can run as root
    # even after releasing this image. Retain QEMU's normal image locking so
    # conflicting access fails at launch and is captured in the per-mode log.


def _qemu_path(path: Path) -> str:
    # QEMU's key=value option parser escapes commas by doubling them.
    return str(path).replace(",", ",,")


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
    else:
        process.wait()


def _capture_screen(qmp_path: Path, output: Path) -> None:
    """Capture firmware errors visible only on VGA, before stopping a failed boot."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        connection.connect(str(qmp_path))
        with connection.makefile("rwb") as stream:
            json.loads(stream.readline())
            for command in ({"execute": "qmp_capabilities"},
                            {"execute": "screendump", "arguments": {"filename": str(output)}}):
                stream.write(json.dumps(command).encode() + b"\n")
                stream.flush()
                while True:
                    reply = json.loads(stream.readline())
                    if "error" in reply:
                        raise RuntimeError(str(reply["error"]))
                    if "return" in reply:
                        break


_TERMINAL_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[()][0-9A-Za-z]|[=>78])")


def probe_module_errors(lines: list[str]) -> list[str]:
    """Return GRUB module load or lockdown error lines from a probe serial log."""
    errors = []
    for raw in lines:
        line = _TERMINAL_ESCAPES.sub("", raw).strip()
        lower = line.lower()
        if not lower.startswith("error:"):
            continue
        if (("/boot/grub/" in lower and ".mod" in lower
             and ("not found" in lower or "prohibited" in lower or "verification" in lower))
                or "prohibited by secure boot policy" in lower
                or ("module" in lower and "prohibited" in lower)):
            errors.append(line)
    return errors


def probe_boot_state(lines: list[str], firmware: str) -> dict:
    """Require the probe marker and matching firmware with no GRUB module errors."""
    marker = BOOT_MARKER in lines
    firmware_seen = f"VENDROID_CI_BOOT_FIRMWARE={firmware}" in lines
    module_errors = probe_module_errors(lines)
    return {
        "marker_seen": marker,
        "firmware_seen": firmware_seen,
        "module_errors": module_errors,
        "passed": marker and firmware_seen and not module_errors,
    }


def _probe_state(mode: str):
    expected_firmware = "pc" if mode == "bios" else "efi"
    return lambda lines: probe_boot_state(lines, expected_firmware)


def linux_boot_state(lines: list[str]) -> dict:
    """Alpine reached userspace: its issue banner and a getty login prompt on the serial console."""
    banner = any(line.lstrip().startswith(LINUX_BANNER) for line in lines)
    login = any(line.rstrip().endswith(LINUX_LOGIN_PROMPT) for line in lines)
    return {"banner_seen": banner, "login_seen": login, "passed": banner and login}


OVMF_CODE = Path("/usr/share/OVMF/OVMF_CODE_4M.fd")
OVMF_VARS = Path("/usr/share/OVMF/OVMF_VARS_4M.fd")
# Ubuntu 24.04 ovmf: the SMM build that enforces Secure Boot, and variables with
# Microsoft's KEK and db (including the UEFI CA 2011 that signs shim) enrolled.
OVMF_SECURE_CODE = Path("/usr/share/OVMF/OVMF_CODE_4M.secboot.fd")
OVMF_MICROSOFT_VARS = Path("/usr/share/OVMF/OVMF_VARS_4M.ms.fd")
SECURE_PFLASH_GLOBALS = ["-global", "driver=cfi.pflash01,property=secure,value=on",
                         "-global", "ICH9-LPC.disable_s3=1"]


def qemu_command(
    qemu: str, image: Path, serial: Path, qmp_path: Path, *, accelerator: str = "tcg",
    usb_controller: str = "ehci", machine: str = "pc", pflash: tuple[Path, Path, bool] | None = None,
) -> list[str]:
    """Command line for one boot of the detached image as the only USB disk.

    pflash is (code, writable variables, secure). Secure flash is reachable only
    from SMM, which OVMF_CODE_4M.secboot.fd needs to keep its variables trusted.
    """
    command = [
        qemu, "-no-user-config", "-nodefaults", "-machine", machine, "-accel", accelerator,
        *(["-cpu", "max"] if accelerator == "kvm" else []),
        "-m", "1024", "-smp", "1", "-vga", "std", "-display", "none",
        "-monitor", "none", "-serial", f"file:{serial}", "-nic", "none",
        "-qmp", f"unix:{qmp_path},server=on,wait=off",
        "-no-reboot", "-snapshot", "-boot", "strict=on",
        "-drive", f"file={_qemu_path(image)},format=raw,if=none,id=candidate,media=disk",
        "-device", f"{USB_CONTROLLER_DEVICES[usb_controller]},id={usb_controller}",
        "-device", f"usb-storage,bus={usb_controller}.0,drive=candidate,bootindex=1,removable=on",
    ]
    if pflash is not None:
        code, variables, secure = pflash
        if secure:
            command.extend(SECURE_PFLASH_GLOBALS)
        command.extend([
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,snapshot=off,file={_qemu_path(code)}",
            "-drive", f"if=pflash,format=raw,unit=1,snapshot=off,file={_qemu_path(variables)}",
        ])
    return command


# Seconds to keep watching after a rejection appears, so a later success would still be seen.
STOP_GRACE_SECONDS = 10


def _boot_mode(
    image: Path, directory: Path, mode: str, qemu: str, *,
    state=None, timeout: int = BOOT_TIMEOUT_SECONDS, accelerator: str = "tcg",
    failure_message: str = "Probe marker or matching firmware line missing from guest serial output",
    usb_controller: str = "ehci", machine: str = "pc", firmware: dict | None = None, stop_on=None, cancel=None,
    background: bool = False,
) -> dict:
    """Boot once and watch the guest serial console.

    firmware overrides the UEFI flash: {"label", "code", "vars" (template), "secure"}.
    stop_on(serial_text) returning True ends the run after STOP_GRACE_SECONDS.
    """
    if usb_controller not in USB_CONTROLLER_DEVICES:
        raise ValueError(f"Unsupported USB controller: {usb_controller}")
    state = state or _probe_state(mode)
    directory.mkdir()
    serial = directory / "serial.log"
    stderr = directory / "qemu.log"
    serial.touch()
    # AF_UNIX paths are limited to roughly 108 bytes; evidence paths can be longer.
    qmp_directory = tempfile.TemporaryDirectory(prefix="vendroid-qmp-")
    qmp_path = Path(qmp_directory.name) / "monitor.sock"
    if firmware is not None:
        label = firmware["label"]
    else:
        label = "SeaBIOS (QEMU default)" if mode == "bios" else "OVMF_CODE_4M.fd (Secure Boot disabled)"
    result = {
        "mode": mode, "firmware": label, "passed": False, **state([]),
        "timed_out": False, "timeout_seconds": timeout, "accelerator": accelerator,
        "usb_controller": usb_controller,
        "serial_log": str(serial), "qemu_log": str(stderr), "returncode": None,
    }
    started = time.monotonic()
    try:
        pflash = None
        if firmware is not None or mode == "uefi":
            code, template = (firmware["code"], firmware["vars"]) if firmware else (OVMF_CODE, OVMF_VARS)
            code, template = Path(code), Path(template)
            if not code.is_file() or not template.is_file():
                raise FileNotFoundError(f"Install ovmf with {code.name} and {template.name}")
            variables = directory / "OVMF_VARS_4M.fd"
            shutil.copyfile(template, variables)
            pflash = (code, variables, bool(firmware and firmware["secure"]))
        command = qemu_command(qemu, image, serial, qmp_path, accelerator=accelerator,
                               usb_controller=usb_controller, machine=machine, pflash=pflash)
        # Queued snapshot boots share four runner CPUs with Android. Let the UI
        # run first under contention, while keeping both firmware guests parallel.
        if background:
            command = ["nice", "-n", "5", *command]
        result["command"] = command
        with stderr.open("wb") as log:
            result["started_at"] = datetime.now(timezone.utc).isoformat()
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
                # QEMU owns/unlinks its disposable overlays; keep TMPDIR private.
                env={**os.environ, "TMPDIR": str(directory)},
            )
            result["launched"] = True
            try:
                deadline = time.monotonic() + timeout
                stopping = False
                while True:
                    if cancel is not None and cancel.is_set():
                        result["cancelled"] = True
                        break
                    # Only guest serial output counts. Never search QEMU's own log.
                    text = serial.read_text(encoding="utf-8", errors="replace")
                    result.update(state(text.splitlines()))
                    if result["passed"]:
                        break
                    if result.get("marker_seen") and result.get("firmware_seen") and result.get("module_errors"):
                        break
                    if process.poll() is not None:
                        # Read once more after exit to catch the final serial write.
                        result.update(state(serial.read_text(encoding="utf-8", errors="replace").splitlines()))
                        break
                    if stop_on is not None and not stopping and stop_on(text):
                        stopping = True
                        result["stop_condition_seen"] = True
                        deadline = min(deadline, time.monotonic() + STOP_GRACE_SECONDS)
                    if time.monotonic() >= deadline:
                        result["timed_out"] = not stopping
                        break
                    time.sleep(0.2)
            finally:
                if not result["passed"] and not result.get("cancelled") and process.poll() is None:
                    try:
                        screenshot = directory / "screen.ppm"
                        _capture_screen(qmp_path, screenshot)
                        result["screenshot"] = str(screenshot)
                    except (OSError, ValueError, RuntimeError) as error:
                        result["screenshot_error"] = str(error)
                _stop_process(process)
                result["returncode"] = process.returncode
        if not result["passed"]:
            if result.get("cancelled"):
                result["error"] = "Checkpoint cancelled"
            elif result.get("marker_seen") and result.get("firmware_seen") and result.get("module_errors"):
                result["error"] = f"GRUB module errors in probe console: {result['module_errors'][0]}"
            else:
                result["error"] = failure_message
    except (OSError, subprocess.SubprocessError) as error:
        result["passed"] = False
        result["error"] = str(error)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        qmp_directory.cleanup()
    return result


def linux_boot_required(usb_bus: str) -> bool:
    """Lifecycle jobs on this controller must record linux-boot-after-install."""
    return usb_bus == f"{LINUX_BOOT_CONTROLLER}.0"


def boot_accelerator() -> str:
    return "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"


def _verify_boot_modes(image_path, output_dir, modes, *, prefix, metadata, **options):
    """Boot a detached disk under independent firmware snapshots, then join before reuse."""
    modes = tuple(modes)
    if not modes or len(set(modes)) != len(modes) or any(mode not in ("bios", "uefi") for mode in modes):
        raise ValueError("modes must contain unique entries from ('bios', 'uefi') and cannot be empty")
    if os.name != "posix" or not Path("/proc").is_dir():
        raise ValueError("Firmware validation requires the Linux CI runner")
    image = Path(image_path).resolve(strict=True)
    _check_detached_disk(image)
    qemu = shutil.which("qemu-system-x86_64")
    if qemu is None:
        raise FileNotFoundError("qemu-system-x86_64 is required")
    accelerator = boot_accelerator()
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=prefix, dir=output))
    # Each VM has its own -snapshot overlay, flash variables, QMP socket, logs and
    # process group. Never unlock the backing image or hand it back to Android early.
    started = time.monotonic()
    background = metadata.get("checkpoint") is not None and os.getenv("GITHUB_ACTIONS") == "true"
    with ThreadPoolExecutor(max_workers=2) as pool:
        boots = {mode: pool.submit(_boot_mode, image, run / mode, mode, qemu,
                                   accelerator=accelerator, background=background, **options) for mode in modes}
        results = {mode: boot.result() for mode, boot in boots.items()}
    report = {
        **metadata, "image_path": str(image), "image_format": "raw", "accelerator": accelerator,
        "snapshot": True, "network": False, "secure_boot": False, "report_path": str(run / "report.json"),
        "elapsed_seconds": round(time.monotonic() - started, 3), "modes": results,
        "passed": all(result["passed"] for result in results.values()),
    }
    Path(report["report_path"]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not report["passed"]:
        raise FirmwareBootError(report)
    return report


def verify_firmware_boot(
    image_path: str | Path, output_dir: str | Path, modes: tuple[str, ...] = ("bios", "uefi"),
    *, checkpoint=None, cancel=None,
) -> dict:
    """Require the GRUB marker and matching firmware from the USB disk in each mode."""
    return _verify_boot_modes(image_path, output_dir, modes, prefix="firmware-",
                              metadata={"marker": BOOT_MARKER, "limitations": list(LIMITATIONS),
                                        "checkpoint": checkpoint}, cancel=cancel)


def verify_linux_boot(
    image_path: str | Path, output_dir: str | Path, modes: tuple[str, ...] = ("bios", "uefi"),
    *, checkpoint=None, cancel=None,
) -> dict:
    """Require Alpine's issue banner and getty prompt after Ventoy mounts the ISO."""
    return _verify_boot_modes(
        image_path, output_dir, modes, prefix="linux-",
        metadata={"linux_image": LINUX_IMAGE, "banner": LINUX_BANNER, "login_prompt": LINUX_LOGIN_PROMPT,
                  "limitations": list(LINUX_LIMITATIONS), "checkpoint": checkpoint}, cancel=cancel,
        state=linux_boot_state, timeout=LINUX_BOOT_TIMEOUT_SECONDS, usb_controller=LINUX_BOOT_CONTROLLER,
        failure_message="Alpine banner or login prompt missing from guest serial output",
    )


# Owner of MokList entries that MokManager enrolls: shim's SHIM_LOCK_GUID.
SHIM_LOCK_GUID = "605dab50-e046-4300-abb6-3dd810dd8b23"
SECURE_BOOT_CONTROLLER = LINUX_BOOT_CONTROLLER
SECURE_BOOT_TIMEOUT_SECONDS = 300
NEGATIVE_MIN_TIMEOUT_SECONDS = 45
# A missing disk also produces "failed to load Boot". Seeing a MokManager
# path or menu alone likewise says nothing about signature verification.
SECURE_BOOT_REJECTIONS = (
    "Verification failed", "Security Violation", "Access Denied", "Boot Violation",
)
SECURE_BOOT_LIMITATIONS = [
    "Uses Ubuntu's OVMF Secure Boot build and Microsoft keys in QEMU, not vendor firmware or real key "
    "enrollment through MokManager; the Ventoy certificate is written to MokList before boot.",
    "Only the x64 UEFI chain is booted. IA32 files are inspected, not booted.",
    "Boots only the GRUB probe ISO after Ventoy, not operating systems under Secure Boot.",
]


class SecureBootError(AssertionError):
    """Secure Boot validation failed; report and report.json retain all diagnostics."""

    def __init__(self, report: dict):
        self.report = report
        failed = ", ".join(name for name, result in report["checks"].items() if not result.get("passed"))
        super().__init__(f"Secure Boot validation failed ({failed or report.get('error')}); "
                         f"see {report['report_path']}")


def secure_boot_required(usb_bus: str) -> bool:
    """Lifecycle jobs on this controller must record secure-boot.json."""
    return usb_bus == f"{SECURE_BOOT_CONTROLLER}.0"


def secure_boot_rejections(text: str) -> list[str]:
    """Rejection messages in serial output, ignoring terminal control sequences."""
    clean = _TERMINAL_ESCAPES.sub("", text)
    return [pattern for pattern in SECURE_BOOT_REJECTIONS if pattern in clean]


def negative_control_state(text: str, result: dict) -> dict:
    """Only a visible refusal demonstrates enforcement. A silent timeout is inconclusive."""
    rejections = secure_boot_rejections(text)
    marker = BOOT_MARKER in _TERMINAL_ESCAPES.sub("", text)
    refused = bool(rejections) and result.get("timed_out") is False
    return {"rejections": rejections, "booted": marker,
            "passed": result.get("launched") is True and not marker and refused}


def virt_fw_vars_tool() -> str:
    """VENDROID_VIRT_FW_VARS, or virt-fw-vars on PATH."""
    tool = os.environ.get("VENDROID_VIRT_FW_VARS") or shutil.which("virt-fw-vars")
    if not tool or not Path(tool).is_file():
        raise FileNotFoundError("virt-fw-vars is required; install the pinned virt-firmware release")
    return tool


def _run_tool(command: list[str]) -> str:
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RuntimeError(f"{Path(command[0]).name} failed with {completed.returncode}:\n"
                           f"{completed.stdout}{completed.stderr}")
    return completed.stdout


def prepare_secure_boot_vars(tool: str, template: Path, output: Path, certificate: Path | None = None) -> dict:
    """Write enforcing OVMF variables, optionally with the Ventoy certificate in MokList.

    --secure-boot sets SecureBootEnable and clears CustomMode. --add-mok writes
    MokList with NV+BS attributes under SHIM_LOCK_GUID, as MokManager does after
    enrollment; shim then trusts images that chain to the certificate.
    """
    command = [tool, "--input", str(template), "--output", str(output), "--secure-boot"]
    if certificate is not None:
        command += ["--add-mok", SHIM_LOCK_GUID, str(certificate)]
    _run_tool(command)
    listing = _run_tool([tool, "--input", str(output), "--print"])
    listing_path = output.with_suffix(".txt")
    listing_path.write_text(listing, encoding="utf-8")
    names = {line.split(":", 1)[0].strip() for line in listing.splitlines() if ":" in line}
    if not {"PK", "KEK", "db", "SecureBootEnable"} <= names:
        raise RuntimeError(f"{output.name} lacks enrolled Secure Boot keys; see {listing_path}")
    if ("MokList" in names) != (certificate is not None):
        raise RuntimeError(f"{output.name} MokList does not match the requested enrollment; see {listing_path}")
    return {"path": str(output), "listing": str(listing_path), "command": command, "variables": sorted(names)}


def validate_secure_boot(
    image_path: str | Path, output_dir: str | Path, *, expected_secure_boot: bool,
    negative_timeout: int | None = None,
) -> dict:
    """Boot the detached image with and without what its Secure Boot state needs.

    expected_secure_boot=True: VTOYEFI must hold the shim chain. Its MOK
    certificate is extracted and enrolled; the probe must then boot with Secure
    Boot enforced. With Microsoft keys only, the same image must not boot.
    expected_secure_boot=False: VTOYEFI must hold only Ventoy's GRUB. The probe
    must boot with Secure Boot off and must not boot with it enforced.

    Both boots use emulated xHCI and KVM when available. The negative control
    waits at least NEGATIVE_MIN_TIMEOUT_SECONDS and 1.5 times the positive boot,
    or stops shortly after a refusal appears. Returns the report, also written to
    a fresh secureboot-* subdirectory; raises SecureBootError on failure.
    """
    if not isinstance(expected_secure_boot, bool):
        raise ValueError("expected_secure_boot must be True or False")
    if os.name != "posix" or not Path("/proc").is_dir():
        raise ValueError("Secure Boot validation requires the Linux CI runner")
    image = Path(image_path).resolve(strict=True)
    _check_detached_disk(image)
    qemu = shutil.which("qemu-system-x86_64")
    if qemu is None:
        raise FileNotFoundError("qemu-system-x86_64 is required")
    for firmware_file in (OVMF_CODE, OVMF_VARS, OVMF_SECURE_CODE, OVMF_MICROSOFT_VARS):
        if not firmware_file.is_file():
            raise FileNotFoundError(f"Install ovmf with {firmware_file.name}")
    tool = virt_fw_vars_tool()
    accelerator = boot_accelerator()
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="secureboot-", dir=output))
    report = {
        "image_path": str(image), "image_format": "raw", "accelerator": accelerator,
        "snapshot": True, "network": False, "expected_secure_boot": expected_secure_boot,
        "marker": BOOT_MARKER, "usb_controller": SECURE_BOOT_CONTROLLER,
        "limitations": list(SECURE_BOOT_LIMITATIONS), "report_path": str(run / "report.json"),
        "passed": False, "vtoyefi": None, "mok_certificate": None, "checks": {},
    }

    def finish():
        Path(report["report_path"]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if not report["passed"]:
            raise SecureBootError(report)
        return report

    secure_firmware = "OVMF_CODE_4M.secboot.fd (Secure Boot enforced, SMM)"
    try:
        report["vtoyefi"] = inspect_vtoyefi_secure_boot(image, expected=expected_secure_boot)
        negative_vars = prepare_secure_boot_vars(tool, OVMF_MICROSOFT_VARS, run / "vars-microsoft-keys.fd")
        if expected_secure_boot:
            report["mok_certificate"] = extract_vtoyefi_mok_certificate(image, run / "ventoy-mok.cer")
            positive_vars = prepare_secure_boot_vars(
                tool, OVMF_MICROSOFT_VARS, run / "vars-ventoy-mok.fd", Path(report["mok_certificate"]["path"]))
            positive = {"firmware": {"label": f"{secure_firmware}, Microsoft keys and Ventoy MOK",
                                     "code": OVMF_SECURE_CODE, "vars": Path(positive_vars["path"]), "secure": True},
                        "machine": "q35,smm=on", "variables": positive_vars, "mok_enrolled": True}
        else:
            positive = {"firmware": {"label": "OVMF_CODE_4M.fd (Secure Boot disabled)",
                                     "code": OVMF_CODE, "vars": OVMF_VARS, "secure": False},
                        "machine": "q35", "variables": None, "mok_enrolled": False}
    except (OSError, ValueError, RuntimeError) as error:
        report["error"] = str(error)
        return finish()
    negative = {"firmware": {"label": f"{secure_firmware}, Microsoft keys only",
                             "code": OVMF_SECURE_CODE, "vars": Path(negative_vars["path"]), "secure": True},
                "machine": "q35,smm=on", "variables": negative_vars, "mok_enrolled": False}

    def describe(result, role, settings, expect_boot):
        result.update({
            "role": role, "expect_boot": expect_boot, "machine": settings["machine"],
            "secure_boot_enforced": settings["firmware"]["secure"], "mok_enrolled": settings["mok_enrolled"],
            "firmware_code": str(settings["firmware"]["code"]), "firmware_vars": str(settings["firmware"]["vars"]),
            "variables": settings["variables"],
        })
        return result

    _check_detached_disk(image)
    result = _boot_mode(
        image, run / "positive", "uefi", qemu, timeout=SECURE_BOOT_TIMEOUT_SECONDS, accelerator=accelerator,
        usb_controller=SECURE_BOOT_CONTROLLER, machine=positive["machine"], firmware=positive["firmware"],
    )
    serial = Path(result["serial_log"]).read_text(encoding="utf-8", errors="replace")
    result["rejections"] = secure_boot_rejections(serial)
    report["checks"]["positive"] = describe(result, "positive", positive, True)

    if negative_timeout is None:
        negative_timeout = NEGATIVE_MIN_TIMEOUT_SECONDS
        if result["passed"]:
            negative_timeout = min(SECURE_BOOT_TIMEOUT_SECONDS,
                                   max(negative_timeout, math.ceil(result["elapsed_seconds"] * 1.5)))
    _check_detached_disk(image)
    result = _boot_mode(
        image, run / "negative", "uefi", qemu, timeout=negative_timeout, accelerator=accelerator,
        usb_controller=SECURE_BOOT_CONTROLLER, machine=negative["machine"], firmware=negative["firmware"],
        failure_message="The image booted, or QEMU stopped without a Secure Boot refusal",
        stop_on=lambda text: bool(secure_boot_rejections(text)),
    )
    serial = Path(result["serial_log"]).read_text(encoding="utf-8", errors="replace")
    if result.get("launched"):
        # Check the final console again in case the probe started after the refusal.
        result.update(negative_control_state(serial, result))
        if result["passed"]:
            result.pop("error", None)
        else:
            result["error"] = "The image booted, or QEMU stopped without a Secure Boot refusal"
    report["checks"]["negative"] = describe(result, "negative", negative, False)
    report["passed"] = all(check["passed"] for check in report["checks"].values())
    return finish()
