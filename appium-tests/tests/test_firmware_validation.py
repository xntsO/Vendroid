"""Stdlib-only regressions for the CI boot harness. Run in GitHub Actions, without QEMU."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from vendroid import firmware_validation as firmware


def iso_fixture(path: Path) -> Path:
    data = bytearray(17 * 2048)
    data[16 * 2048 + 1:16 * 2048 + 6] = b"CD001"
    path.write_bytes(bytes(data))
    return path


class LinuxBootStateTest(unittest.TestCase):
    def test_banner_and_login_prompt_are_both_required(self):
        console = ["Mounting boot media, please wait ......done", "",
                   "Welcome to Alpine Linux 3.24", "Kernel 6.18.60-0-lts on x86_64 (/dev/ttyS0)", "",
                   "localhost login: "]
        self.assertTrue(firmware.linux_boot_state(console)["passed"])
        for missing in ("Welcome to Alpine Linux 3.24", "localhost login: "):
            with self.subTest(missing=missing):
                state = firmware.linux_boot_state([line for line in console if line != missing])
                self.assertFalse(state["passed"])

    def test_the_ventoy_hook_alone_does_not_pass(self):
        # The stall seen on real hardware: Ventoy's hook never finds the disk again.
        self.assertEqual(
            firmware.linux_boot_state(["Mounting boot media, please wait ......"]),
            {"banner_seen": False, "login_seen": False, "passed": False},
        )

    def test_probe_state_keeps_its_marker_and_firmware_requirements(self):
        state = firmware._probe_state("uefi")
        clean = state([firmware.BOOT_MARKER, "VENDROID_CI_BOOT_FIRMWARE=efi"])
        self.assertTrue(clean["passed"])
        self.assertEqual([], clean["module_errors"])
        self.assertFalse(state([firmware.BOOT_MARKER, "VENDROID_CI_BOOT_FIRMWARE=pc"])["passed"])
        for error_line in (
            "error: file `/boot/grub/x86_64-efi/part_bsd.mod' not found.",
            "error: prohibited by secure boot policy.",
            "\x1b[0merror: file `/boot/grub/x86_64-efi/part_bsd.mod' prohibited by secure boot policy.",
            "error: loading module part_bsd is prohibited.",
            "error: verification requested but nobody cares: /boot/grub/x86_64-efi/part_bsd.mod.",
        ):
            with self.subTest(error_line=error_line):
                dirty = state([error_line, firmware.BOOT_MARKER, "VENDROID_CI_BOOT_FIRMWARE=efi"])
                self.assertFalse(dirty["passed"])
                self.assertTrue(dirty["marker_seen"])
                self.assertTrue(dirty["firmware_seen"])
                self.assertEqual(1, len(dirty["module_errors"]))

    def test_only_the_xhci_jobs_require_the_linux_boot(self):
        self.assertTrue(firmware.linux_boot_required("xhci.0"))
        self.assertFalse(firmware.linux_boot_required("uhci.0"))


class LinuxBootFilesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "data"
        self.root.mkdir()
        self.iso = iso_fixture(Path(temporary.name) / "alpine.iso")
        patcher = mock.patch.object(Path, "is_mount", lambda path: path == self.root.resolve())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_boots_the_unchanged_iso_with_a_replaced_serial_console_entry(self):
        result = firmware.prepare_linux_boot_files(self.root, self.iso)

        copied = self.root / firmware.LINUX_IMAGE.lstrip("/")
        self.assertEqual(copied.read_bytes(), self.iso.read_bytes())
        grub = (self.root / firmware.LINUX_BOOT_CONFIG.lstrip("/")).read_text(encoding="utf-8")
        syslinux = (self.root / firmware.LINUX_SYSLINUX_CONFIG.lstrip("/")).read_text(encoding="utf-8")
        for entry in (grub, syslinux):
            self.assertIn("console=ttyS0,115200", entry)
            self.assertIn("/boot/vmlinuz-lts", entry)
            self.assertIn("/boot/initramfs-lts", entry)
            # Ventoy overrides the file within the ISO; stay inside one 2048-byte sector.
            self.assertLessEqual(len(entry.encode("utf-8")), 2048)
        # Without a timeout prompt that waits for input, ISOLINUX boots on its own.
        self.assertIn("PROMPT 0", syslinux)
        self.assertNotIn("SERIAL", syslinux)
        config = json.loads((self.root / "ventoy" / "ventoy.json").read_text(encoding="utf-8"))
        self.assertIn({"VTOY_DEFAULT_IMAGE": firmware.LINUX_IMAGE}, config["control"])
        # UEFI boots the ISO's GRUB config and BIOS its ISOLINUX config; replace both.
        self.assertEqual(config["conf_replace"], [
            {"iso": firmware.LINUX_IMAGE, "org": "/boot/grub/grub.cfg", "new": firmware.LINUX_BOOT_CONFIG},
            {"iso": firmware.LINUX_IMAGE, "org": "/boot/syslinux/syslinux.cfg",
             "new": firmware.LINUX_SYSLINUX_CONFIG},
        ])
        # Ventoy's control plugin accepts only string values.
        self.assertTrue(all(isinstance(value, str) for item in config["control"] for value in item.values()))
        self.assertEqual(result["conf_replace"], config["conf_replace"])

    def test_rejects_a_non_iso_and_an_unmounted_root(self):
        not_iso = self.iso.with_name("not-an.iso")
        not_iso.write_bytes(b"\0" * 40000)
        with self.assertRaises(ValueError):
            firmware.prepare_linux_boot_files(self.root, not_iso)
        self.assertFalse((self.root / "ventoy" / "ventoy.json").exists())
        with self.assertRaises(ValueError):
            firmware.prepare_linux_boot_files(self.iso.parent, self.iso)

    def test_refuses_a_ventoy_directory_that_escapes_the_partition(self):
        outside = self.iso.parent / "outside"
        outside.mkdir()
        try:
            (self.root / "ventoy").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks are unavailable")
        with self.assertRaises(ValueError):
            firmware.prepare_linux_boot_files(self.root, self.iso)
        self.assertEqual(list(outside.iterdir()), [])


class UsbControllerTest(unittest.TestCase):
    def test_linux_boot_uses_xhci_and_unknown_controllers_are_rejected(self):
        # Over emulated EHCI, Ventoy's Alpine hook took about 450 s per boot.
        self.assertEqual(firmware.USB_CONTROLLER_DEVICES[firmware.LINUX_BOOT_CONTROLLER], "qemu-xhci")
        self.assertEqual(firmware.USB_CONTROLLER_DEVICES["ehci"], "usb-ehci")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                firmware._boot_mode(Path(directory) / "disk.img", Path(directory) / "run", "bios",
                                    "qemu-system-x86_64", usb_controller="ohci")
            self.assertFalse((Path(directory) / "run").exists())


class LinuxBootArgumentsTest(unittest.TestCase):
    def test_invalid_modes_are_rejected_before_any_boot(self):
        for modes in ((), ("bios", "bios"), ("arm",)):
            with self.subTest(modes=modes):
                with self.assertRaises(ValueError):
                    firmware.verify_linux_boot("/nonexistent.img", "/nonexistent", modes)


@unittest.skipUnless(os.name == "posix" and Path("/proc").is_dir(), "Firmware checks require Linux")
class ParallelBootTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.disk = self.root / "disk.img"
        self.disk.write_bytes(b"\0" * 446 + b"\1" + b"\0" * 63 + b"\x55\xaa")

    def test_both_modes_run_together_with_private_directories_and_both_must_pass(self):
        for verify, kvm in ((firmware.verify_firmware_boot, False), (firmware.verify_linux_boot, True)):
            with self.subTest(verify=verify.__name__):
                barrier = threading.Barrier(2, timeout=5)

                def boot(image, directory, mode, qemu, **kwargs):
                    self.assertEqual(self.disk, image)
                    self.assertEqual(directory.name, mode)
                    directory.mkdir()
                    self.assertEqual(kwargs["accelerator"], "kvm" if kvm else "tcg")
                    if verify == firmware.verify_linux_boot:
                        self.assertIs(kwargs["state"], firmware.linux_boot_state)
                        self.assertEqual(kwargs["usb_controller"], "xhci")
                        self.assertEqual(kwargs["timeout"], firmware.LINUX_BOOT_TIMEOUT_SECONDS)
                    barrier.wait()  # Sequential execution would time out.
                    return {"passed": mode == "uefi"}

                with (mock.patch.object(firmware.shutil, "which", return_value="qemu"),
                      mock.patch.object(firmware.os, "access", return_value=kvm),
                      mock.patch.object(firmware, "_boot_mode", boot),
                      self.assertRaises(firmware.FirmwareBootError) as failure):
                    verify(self.disk, self.root)
                report = failure.exception.report
                self.assertEqual({"bios": {"passed": False}, "uefi": {"passed": True}}, report["modes"])
                self.assertFalse(report["passed"])
                self.assertEqual(report, json.loads(Path(report["report_path"]).read_text()))

    def test_rejects_attached_disk_before_starting_either_mode(self):
        with (mock.patch.object(firmware, "_check_detached_disk", side_effect=ValueError("attached")),
              mock.patch.object(firmware, "_boot_mode") as boot,
              self.assertRaisesRegex(ValueError, "attached")):
            firmware.verify_firmware_boot(self.disk, self.root)
        boot.assert_not_called()

    def test_only_ci_checkpoint_boot_pairs_get_background_priority(self):
        for action, checkpoint, expected in (
            ("true", {"name": "boot-after-install"}, True),
            ("true", None, False),
            ("", {"name": "boot-after-install"}, False),
        ):
            with (self.subTest(action=action, checkpoint=checkpoint),
                  mock.patch.dict(os.environ, GITHUB_ACTIONS=action),
                  mock.patch.object(firmware.shutil, "which", return_value="qemu"),
                  mock.patch.object(firmware, "_boot_mode", return_value={"passed": True}) as boot):
                firmware.verify_firmware_boot(self.disk, self.root, checkpoint=checkpoint)
                self.assertEqual([call.kwargs["background"] for call in boot.call_args_list], [expected] * 2)


class QemuCommandTest(unittest.TestCase):
    image, serial, qmp = Path("/runs/disk.img"), Path("/runs/serial.log"), Path("/qmp/monitor.sock")

    def test_bios_and_plain_uefi_keep_the_pc_machine_without_secure_flash(self):
        bios = firmware.qemu_command("qemu", self.image, self.serial, self.qmp)
        self.assertEqual("pc", bios[bios.index("-machine") + 1])
        self.assertNotIn("-global", bios)
        self.assertFalse(any("if=pflash" in argument for argument in bios))
        uefi = firmware.qemu_command("qemu", self.image, self.serial, self.qmp,
                                     pflash=(firmware.OVMF_CODE, Path("/runs/OVMF_VARS_4M.fd"), False))
        self.assertNotIn("-global", uefi)
        self.assertEqual(uefi[-4:], [
            "-drive", "if=pflash,format=raw,unit=0,readonly=on,snapshot=off,file=/usr/share/OVMF/OVMF_CODE_4M.fd",
            "-drive", "if=pflash,format=raw,unit=1,snapshot=off,file=/runs/OVMF_VARS_4M.fd",
        ])

    def test_secure_boot_uses_smm_secure_flash_and_the_secboot_code(self):
        command = firmware.qemu_command(
            "qemu", self.image, self.serial, self.qmp, accelerator="kvm", usb_controller="xhci",
            machine="q35,smm=on", pflash=(firmware.OVMF_SECURE_CODE, Path("/runs/vars,1.fd"), True),
        )
        self.assertEqual("q35,smm=on", command[command.index("-machine") + 1])
        self.assertEqual(["-cpu", "max"], command[command.index("-cpu"):command.index("-cpu") + 2])
        globals_ = [command[index + 1] for index, value in enumerate(command) if value == "-global"]
        self.assertEqual(["driver=cfi.pflash01,property=secure,value=on", "ICH9-LPC.disable_s3=1"], globals_)
        drives = [command[index + 1] for index, value in enumerate(command) if value == "-drive"]
        self.assertEqual(drives, [
            "file=/runs/disk.img,format=raw,if=none,id=candidate,media=disk",
            "if=pflash,format=raw,unit=0,readonly=on,snapshot=off,file=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd",
            # QEMU's option parser needs doubled commas.
            "if=pflash,format=raw,unit=1,snapshot=off,file=/runs/vars,,1.fd",
        ])
        for expected in ("-snapshot", "-no-reboot", "qemu-xhci,id=xhci",
                         "usb-storage,bus=xhci.0,drive=candidate,bootindex=1,removable=on"):
            self.assertIn(expected, command)
        self.assertEqual("none", command[command.index("-nic") + 1])

    def test_secure_boot_runs_on_the_linux_boot_controller(self):
        self.assertTrue(firmware.secure_boot_required("xhci.0"))
        self.assertFalse(firmware.secure_boot_required("uhci.0"))
        self.assertEqual("xhci", firmware.SECURE_BOOT_CONTROLLER)
        self.assertEqual(Path("/usr/share/OVMF/OVMF_VARS_4M.ms.fd"), firmware.OVMF_MICROSOFT_VARS)


class NegativeControlTest(unittest.TestCase):
    def test_an_explicit_refusal_without_the_probe_passes(self):
        shim = "\x1b[0m\x1b[37;40mVerification failed: (0x1A) Security Violation\r\nFailed to start MokManager\r\n"
        ovmf = 'BdsDxe: failed to load Boot0001 "UEFI QEMU USB HARDDRIVE" from PciRoot(0x0): Access Denied\r\n'
        for text, rejections in (
            (shim, ["Verification failed", "Security Violation"]),
            (ovmf, ["Access Denied"]),
        ):
            with self.subTest(text=text):
                state = firmware.negative_control_state(text, {"launched": True, "timed_out": False})
                self.assertEqual({"rejections": rejections, "booted": False, "passed": True}, state)

    def test_a_deadline_missing_media_or_a_menu_cannot_prove_enforcement(self):
        for text, timed_out in (
            ("BdsDxe: loading Boot0001\r\n", True),
            ("BdsDxe: failed to load Boot0001: Not Found", False),
            ("Starting MokManager\nMOK management", False),
            ("Security Violation", True),
            ("Access Denied\nVENDROID_CI_\x1b[0mBOOT_OK", False),
        ):
            with self.subTest(text=text):
                state = firmware.negative_control_state(text, {"launched": True, "timed_out": timed_out})
                self.assertFalse(state["passed"])

    def test_the_probe_a_launch_failure_or_a_silent_exit_fails(self):
        booted = f"Verification failed\n{firmware.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n"
        state = firmware.negative_control_state(booted, {"launched": True, "timed_out": True})
        self.assertEqual((True, False), (state["booted"], state["passed"]))
        self.assertFalse(firmware.negative_control_state("Verification failed", {"timed_out": True})["passed"])
        self.assertFalse(firmware.negative_control_state("", {"launched": True, "timed_out": False})["passed"])

    def test_refusals_split_by_terminal_escapes_are_found(self):
        self.assertEqual(["Security Violation"],
                         firmware.secure_boot_rejections("Security\x1b[1;33m Violation\x1b(B"))
        self.assertEqual([], firmware.secure_boot_rejections("Welcome to GRUB!\n"))


class SecureBootVarsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.template = self.root / "OVMF_VARS_4M.ms.fd"
        self.certificate = self.root / "ventoy.cer"
        self.calls = []

    def run_tool(self, listing, returncode=0):
        def fake(command, **kwargs):
            self.calls.append(command)
            self.assertEqual({"capture_output": True, "text": True}, kwargs)
            if "--print" in command:
                return subprocess.CompletedProcess(command, returncode, listing, "")
            return subprocess.CompletedProcess(command, returncode, "", "INFO: writing")
        return mock.patch.object(firmware.subprocess, "run", fake)

    LISTING = ("PK                  : x509 CN=Ubuntu OVMF Secure Boot (PK/KEK key)\n"
               "KEK                 : x509 CN=Microsoft Corporation KEK CA 2011\n"
               "db                  : x509 CN=Microsoft Corporation UEFI CA 2011\n"
               "dbx                 : sha256 ...\n"
               "SecureBootEnable    : bool: ON\nCustomMode          : bool: off\n")
    MOK = "MokList             : x509 CN=Ventoy Secure Boot Root CA\n"

    def test_enrolls_the_certificate_in_moklist_with_secure_boot_on(self):
        output = self.root / "vars-ventoy-mok.fd"
        with self.run_tool(self.LISTING + self.MOK):
            result = firmware.prepare_secure_boot_vars("/tools/virt-fw-vars", self.template, output, self.certificate)
        self.assertEqual(self.calls, [
            ["/tools/virt-fw-vars", "--input", str(self.template), "--output", str(output), "--secure-boot",
             "--add-mok", "605dab50-e046-4300-abb6-3dd810dd8b23", str(self.certificate)],
            ["/tools/virt-fw-vars", "--input", str(output), "--print"],
        ])
        self.assertEqual(self.calls[0], result["command"])
        self.assertIn("MokList", result["variables"])
        self.assertEqual(self.LISTING + self.MOK, Path(result["listing"]).read_text(encoding="utf-8"))

    def test_microsoft_only_variables_have_no_moklist(self):
        output = self.root / "vars-microsoft-keys.fd"
        with self.run_tool(self.LISTING):
            result = firmware.prepare_secure_boot_vars("virt-fw-vars", self.template, output)
        self.assertNotIn("--add-mok", self.calls[0])
        self.assertIn("--secure-boot", self.calls[0])
        self.assertNotIn("MokList", result["variables"])

    def test_missing_keys_wrong_moklist_or_tool_errors_fail(self):
        output = self.root / "vars.fd"
        for listing, certificate, returncode, message in (
            (self.LISTING.replace("PK  ", "XX  "), None, 0, "lacks enrolled Secure Boot keys"),
            (self.LISTING + self.MOK, None, 0, "MokList does not match"),
            (self.LISTING, self.certificate, 0, "MokList does not match"),
            (self.LISTING, None, 2, "virt-fw-vars failed with 2"),
        ):
            with self.subTest(message=message, certificate=certificate):
                with self.run_tool(listing, returncode), self.assertRaisesRegex(RuntimeError, message):
                    firmware.prepare_secure_boot_vars("virt-fw-vars", self.template, output, certificate)


@unittest.skipUnless(os.name == "posix" and Path("/proc").is_dir(), "Secure Boot validation runs on Linux")
class ValidateSecureBootTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / "disk.img"
        self.image.write_bytes(b"\0" * 4096)
        self.boots = []
        self.extracted = []
        self.prepared = []
        self.secure_state = {"state": "enabled", "enabled": True, "problems": []}
        self.booting = lambda firmware_settings: (
            not firmware_settings["secure"] or Path(firmware_settings["vars"]).name == "vars-ventoy-mok.fd")
        ovmf = {}
        for name in ("OVMF_CODE", "OVMF_VARS", "OVMF_SECURE_CODE", "OVMF_MICROSOFT_VARS"):
            ovmf[name] = self.root / f"{name}.fd"
            ovmf[name].write_bytes(b"flash")
        patches = [mock.patch.multiple(firmware, **ovmf),
                   mock.patch.object(firmware, "_check_detached_disk", lambda image: None),
                   mock.patch.object(firmware.shutil, "which", lambda name: f"/usr/bin/{name}"),
                   mock.patch.object(firmware, "virt_fw_vars_tool", lambda: "/usr/bin/virt-fw-vars"),
                   mock.patch.object(firmware, "boot_accelerator", lambda: "kvm"),
                   mock.patch.object(firmware, "inspect_vtoyefi_secure_boot", self.inspect),
                   mock.patch.object(firmware, "extract_vtoyefi_mok_certificate", self.extract),
                   mock.patch.object(firmware, "prepare_secure_boot_vars", self.prepare),
                   mock.patch.object(firmware, "_boot_mode", self.boot)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def inspect(self, image, expected=None):
        if expected is not None and self.secure_state["enabled"] is not expected:
            raise ValueError(f"VTOYEFI Secure Boot is {self.secure_state['state']}")
        return dict(self.secure_state)

    def extract(self, image, output):
        Path(output).write_bytes(b"0\x82cert")
        self.extracted.append(Path(output))
        return {"path": str(output), "size": 7, "sha256": "c" * 64}

    def prepare(self, tool, template, output, certificate=None):
        output.write_bytes(b"vars")
        self.prepared.append((template, output.name, certificate))
        return {"path": str(output), "listing": str(output.with_suffix(".txt")),
                "command": [tool, "--secure-boot"], "variables": ["PK"] + (["MokList"] if certificate else [])}

    def boot(self, image, directory, mode, qemu, **options):
        directory.mkdir()
        serial = directory / "serial.log"
        boots = self.booting(options["firmware"])
        serial.write_text(f"{firmware.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n" if boots
                          else "Verification failed: (0x1A) Security Violation\n", encoding="utf-8")
        self.boots.append((directory.name, options))
        result = {"mode": mode, "firmware": options["firmware"]["label"], "passed": boots, "marker_seen": boots,
                  "firmware_seen": boots, "timed_out": False, "timeout_seconds": options["timeout"],
                  "launched": True, "serial_log": str(serial), "returncode": 0, "elapsed_seconds": 40.0}
        if not boots:
            result["error"] = options.get("failure_message", "Probe marker missing")
        return result

    def validate(self, expected):
        return firmware.validate_secure_boot(self.image, self.root / "evidence", expected_secure_boot=expected)

    def test_enabled_image_boots_only_with_the_ventoy_mok_enrolled(self):
        report = self.validate(True)
        self.assertTrue(report["passed"])
        self.assertEqual(json.loads(Path(report["report_path"]).read_text(encoding="utf-8")), report)
        self.assertEqual(Path(report["report_path"]).parent / "ventoy-mok.cer", self.extracted[0])
        self.assertEqual([(firmware.OVMF_MICROSOFT_VARS, "vars-microsoft-keys.fd", None),
                          (firmware.OVMF_MICROSOFT_VARS, "vars-ventoy-mok.fd", self.extracted[0])], self.prepared)
        positive, negative = report["checks"]["positive"], report["checks"]["negative"]
        self.assertEqual((True, True, True, "q35,smm=on", str(firmware.OVMF_SECURE_CODE)),
                         (positive["passed"], positive["secure_boot_enforced"], positive["mok_enrolled"],
                          positive["machine"], positive["firmware_code"]))
        self.assertTrue(positive["firmware_vars"].endswith("vars-ventoy-mok.fd"))
        self.assertEqual((True, True, False, False, "q35,smm=on"),
                         (negative["passed"], negative["secure_boot_enforced"], negative["mok_enrolled"],
                          negative["booted"], negative["machine"]))
        self.assertTrue(negative["firmware_vars"].endswith("vars-microsoft-keys.fd"))
        self.assertEqual(["Verification failed", "Security Violation"], negative["rejections"])
        self.assertNotIn("error", negative)
        self.assertEqual(report["vtoyefi"]["state"], "enabled")
        self.assertEqual(report["usb_controller"], "xhci")
        # Both boots use xHCI; the negative control waits 1.5 times the 40 s positive boot.
        self.assertEqual([("positive", 300), ("negative", 60)],
                         [(name, options["timeout"]) for name, options in self.boots])
        self.assertTrue(all(options["usb_controller"] == "xhci" for _, options in self.boots))
        self.assertIsNone(self.boots[0][1].get("stop_on"))
        self.assertTrue(self.boots[1][1]["stop_on"]("Security Violation"))

    def test_disabled_image_boots_only_without_enforcement(self):
        self.secure_state = {"state": "disabled", "enabled": False, "problems": []}
        report = self.validate(False)
        self.assertTrue(report["passed"])
        self.assertEqual([], self.extracted)
        self.assertIsNone(report["mok_certificate"])
        self.assertEqual([(firmware.OVMF_MICROSOFT_VARS, "vars-microsoft-keys.fd", None)], self.prepared)
        positive, negative = report["checks"]["positive"], report["checks"]["negative"]
        self.assertEqual((False, False, "q35", str(firmware.OVMF_CODE), str(firmware.OVMF_VARS)),
                         (positive["secure_boot_enforced"], positive["mok_enrolled"], positive["machine"],
                          positive["firmware_code"], positive["firmware_vars"]))
        self.assertEqual((True, True, str(firmware.OVMF_SECURE_CODE)),
                         (negative["passed"], negative["secure_boot_enforced"], negative["firmware_code"]))

    def test_a_boot_without_the_mok_shows_enforcement_is_missing(self):
        self.booting = lambda firmware_settings: True
        with self.assertRaisesRegex(firmware.SecureBootError, r"\(negative\)") as raised:
            self.validate(True)
        negative = raised.exception.report["checks"]["negative"]
        self.assertEqual((False, True), (negative["passed"], negative["booted"]))
        self.assertIn("Secure Boot refusal", negative["error"])
        self.assertTrue(raised.exception.report["checks"]["positive"]["passed"])
        self.assertFalse(json.loads(Path(raised.exception.report["report_path"]).read_text())["passed"])

    def test_a_failed_positive_boot_fails_and_shortens_the_negative_control(self):
        self.booting = lambda firmware_settings: False
        with self.assertRaisesRegex(firmware.SecureBootError, r"\(positive\)"):
            self.validate(True)
        self.assertEqual(firmware.NEGATIVE_MIN_TIMEOUT_SECONDS, self.boots[1][1]["timeout"])

    def test_the_wrong_vtoyefi_state_fails_before_any_boot(self):
        self.secure_state = {"state": "disabled", "enabled": False, "problems": []}
        with self.assertRaisesRegex(firmware.SecureBootError, "VTOYEFI Secure Boot is disabled") as raised:
            self.validate(True)
        self.assertEqual([], self.boots)
        self.assertEqual({}, raised.exception.report["checks"])
        self.assertTrue(Path(raised.exception.report["report_path"]).is_file())

    def test_expected_state_must_be_a_bool(self):
        for value in (None, 1, "enabled"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                firmware.validate_secure_boot(self.image, self.root, expected_secure_boot=value)


FAKE_QEMU = """
import os, sys, time
arguments = sys.argv[1:]
serial = arguments[arguments.index("-serial") + 1][len("file:"):]
with open(serial, "a", encoding="utf-8") as output:
    output.write(os.environ["FAKE_QEMU_SERIAL"])
time.sleep(60)
"""


@unittest.skipUnless(os.name == "posix", "Process groups and the fake QEMU need Linux")
class BootLoopTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.qemu = self.root / "qemu-system-x86_64"
        self.qemu.write_text(f"#!{sys.executable}\n{FAKE_QEMU}", encoding="utf-8")
        self.qemu.chmod(0o755)
        self.firmware = {"label": "fake secure", "code": self.root / "code.fd", "vars": self.root / "vars.fd",
                         "secure": True}
        for path in (self.firmware["code"], self.firmware["vars"]):
            path.write_bytes(b"flash")
        patcher = mock.patch.object(firmware, "STOP_GRACE_SECONDS", 0.5)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_boot(self, serial_text, directory):
        with mock.patch.dict(os.environ, {"FAKE_QEMU_SERIAL": serial_text}):
            return firmware._boot_mode(
                self.root / "disk.img", self.root / directory, "uefi", str(self.qemu), timeout=30,
                usb_controller="xhci", machine="q35,smm=on", firmware=self.firmware,
                failure_message="negative", stop_on=lambda text: bool(firmware.secure_boot_rejections(text)),
            )

    def test_cancelled_boot_terminates_its_process_without_waiting_for_guest_timeout(self):
        cancelled = threading.Event()
        cancelled.set()
        result = firmware._boot_mode(self.root / "disk.img", self.root / "cancelled", "bios", str(self.qemu),
                                     timeout=30, cancel=cancelled)
        self.assertTrue(result["launched"])
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["passed"])
        self.assertFalse(result["timed_out"])
        self.assertIsNotNone(result["returncode"])
        self.assertNotIn("screenshot_error", result)
        self.assertLess(result["elapsed_seconds"], 15)

    def test_a_refusal_stops_the_run_after_the_grace_period(self):
        result = self.run_boot("BdsDxe: failed to load Boot0001: Access Denied\n", "refused")
        self.assertEqual(result["command"][0], str(self.qemu))
        self.assertEqual((False, False, True, True), (result["passed"], result["timed_out"],
                                                       result["stop_condition_seen"], result["launched"]))
        self.assertLess(result["elapsed_seconds"], 15)
        # No QMP socket exists in the fake, so the screendump attempt is recorded as an error.
        self.assertIn("screenshot_error", result)
        self.assertIn("driver=cfi.pflash01,property=secure,value=on", result["command"])
        self.assertEqual(b"flash", (self.root / "refused" / "OVMF_VARS_4M.fd").read_bytes())
        serial = Path(result["serial_log"]).read_text(encoding="utf-8")
        self.assertTrue(firmware.negative_control_state(serial, result)["passed"])

    def test_background_boot_keeps_the_probe_and_records_its_time_window(self):
        serial = f"{firmware.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=pc\n"
        with mock.patch.dict(os.environ, FAKE_QEMU_SERIAL=serial):
            result = firmware._boot_mode(self.root / "disk.img", self.root / "background", "bios",
                                         str(self.qemu), timeout=15, background=True)
        self.assertEqual(result["command"][:4], ["nice", "-n", "5", str(self.qemu)])
        self.assertTrue(result["passed"])
        self.assertLess(result["started_at"], result["finished_at"])

    def test_the_probe_marker_ends_a_positive_run_at_once(self):
        result = self.run_boot(f"{firmware.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n", "booted")
        self.assertTrue(result["passed"])
        self.assertNotIn("stop_condition_seen", result)
        self.assertLess(result["elapsed_seconds"], 15)

    def test_probe_module_errors_fail_a_positive_run_without_waiting_for_timeout(self):
        for name, error_line in (
            ("missing-mod", "error: file `/boot/grub/x86_64-efi/part_bsd.mod' not found."),
            ("prohibited-mod", "error: prohibited by secure boot policy."),
        ):
            with self.subTest(name=name), mock.patch.dict(
                os.environ,
                {"FAKE_QEMU_SERIAL": f"{error_line}\n{firmware.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n"},
            ):
                result = firmware._boot_mode(
                    self.root / "disk.img", self.root / name, "uefi", str(self.qemu),
                    timeout=30, usb_controller="xhci", firmware=self.firmware,
                )
            self.assertFalse(result["passed"])
            self.assertFalse(result["timed_out"])
            self.assertTrue(result["marker_seen"])
            self.assertTrue(result["firmware_seen"])
            self.assertEqual([error_line], result["module_errors"])
            self.assertIn("GRUB module errors", result["error"])
            self.assertLess(result["elapsed_seconds"], 15)

    def test_negative_control_still_passes_with_secure_boot_refusal_and_prohibited_module_log(self):
        serial_text = "Verification failed: (0x1A) Security Violation\nerror: prohibited by secure boot policy.\n"
        result = self.run_boot(serial_text, "refused-with-prohibited")
        self.assertFalse(result["passed"])
        self.assertTrue(result["stop_condition_seen"])
        self.assertTrue(firmware.negative_control_state(serial_text, result)["passed"])


if __name__ == "__main__":
    unittest.main()
