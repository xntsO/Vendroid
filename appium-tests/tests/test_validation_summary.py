"""Stdlib-only evidence gate regressions. Run in GitHub Actions, without Appium."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


_spec = importlib.util.spec_from_file_location(
    "vendroid_validation_summary",
    Path(__file__).resolve().parents[1] / "scripts" / "summarize-validation.py",
)
summary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(summary)
from vendroid.validation_profiles import configured_profile

COMMIT = "a" * 40
VERSION = "0.2.0"


class ValidationSummaryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for profile in summary.PROFILES.values():
            for controller in ("uhci", "xhci"):
                directory = self.root / f"qemu-diagnostics-{profile.channel}-{controller}"
                evidence = directory / "validation"
                evidence.mkdir(parents=True)
                (directory / "commit.txt").write_text(COMMIT + "\n", encoding="utf-8")
                identity = {"channel": profile.channel, "package": profile.package,
                            "version": profile.version(VERSION), "commit": COMMIT,
                            "usb_bus": f"{controller}.0", "passed": True}
                required = summary.COMMON_CHECKPOINTS | (summary.GPT_CHECKPOINTS if profile.layout == "gpt" else set())
                if controller == "xhci":
                    required |= {summary.LINUX_BOOT_CHECKPOINT}
                checkpoints = []
                for name in sorted(required):
                    details = None
                    if name == summary.LINUX_BOOT_CHECKPOINT:
                        run = evidence / summary.LINUX_BOOT_DIRECTORY / "linux-fixture"
                        details = {"passed": True, "modes": {}}
                        for mode in ("bios", "uefi"):
                            (run / mode).mkdir(parents=True)
                            (run / mode / "serial.log").write_text(
                                "Welcome to Alpine Linux 3.24\nKernel 6.18.60-0-lts on x86_64 (/dev/ttyS0)\n\n"
                                "localhost login: \n", encoding="utf-8",
                            )
                            details["modes"][mode] = {"passed": True, "banner_seen": True, "login_seen": True}
                        self.write(run / "report.json", details)
                    elif name == "partition-style-policy":
                        details = {"default": "mbr", "gpt_enabled": profile.gpt_enabled}
                    elif name in summary.BOOT_DIRECTORIES:
                        run = evidence / summary.BOOT_DIRECTORIES[name] / "firmware-fixture"
                        details = {"passed": True, "modes": {}}
                        for mode in ("bios", "uefi"):
                            mode_directory = run / mode
                            mode_directory.mkdir(parents=True)
                            firmware = "pc" if mode == "bios" else "efi"
                            (mode_directory / "serial.log").write_text(
                                f"{summary.BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE={firmware}\n", encoding="utf-8",
                            )
                            details["modes"][mode] = {
                                "passed": True, "marker_seen": True, "firmware_seen": True,
                                # Artifact download relocates the original runner paths.
                                "serial_log": f"/original/workspace/{name}/{mode}/serial.log",
                            }
                        self.write(run / "report.json", details)
                    checkpoints.append({"name": name, "passed": True, "details": details})
                self.write(evidence / "lifecycle.json", {**identity, "layout": profile.layout,
                                                        "checkpoints": checkpoints})
                if controller == "xhci":
                    large = {**identity, "bytes": summary.LARGE_DRIVE_BYTES}
                    if profile.supports_large_drives:
                        large["simulated_large_drive"] = {"style": "gpt", "size_bytes": summary.LARGE_DRIVE_BYTES}
                    else:
                        large["blocked_without_writes"] = True
                    self.write(evidence / "large-drive.json", large)
                    self.write(evidence / "clear-ventoy.json", {
                        **identity, "layout": profile.layout,
                        "installed": {"style": profile.layout},
                        "exfat": {"style": "mbr", "partition": {"start_lba": 2048},
                                  "round_trip_files": ["vendroid-preservation/readme.txt"]},
                        "exfat_rescan": "existing-partitions",
                        "unallocated": {"checked_old_vtoyefi": True, "sfdisk": "no partition table",
                                        "blkid": "no signature"},
                        "unallocated_rescan": "ready-to-install",
                    })

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def path(self, name, channel="gpt-candidate", controller="xhci"):
        return self.root / f"qemu-diagnostics-{channel}-{controller}" / "validation" / name

    def result(self):
        return summary.summarize(self.root, expected_commit=COMMIT, base_version=VERSION)

    def test_complete_matrix_passes_with_relocated_boot_logs(self):
        text, passed = self.result()
        self.assertTrue(passed)
        self.assertIn("| gpt-candidate | GPT | xhci | Pass | Pass: blocked without writes | "
                      "Pass: exFAT and unallocated |", text)
        self.assertIn("| gpt-candidate | GPT | uhci | Pass | Not scheduled | Not scheduled |", text)

    def test_missing_candidate_lifecycle_blocks_validation(self):
        self.path("lifecycle.json").unlink()
        self.assertFalse(self.result()[1])

    def test_identity_layout_and_completion_are_required(self):
        path = self.path("lifecycle.json")
        original = json.loads(path.read_text())
        for field, value in (("package", "io.github.xntso.vendroid.preview"), ("channel", "preview"),
                             ("version", VERSION), ("commit", "b" * 40), ("layout", "mbr"),
                             ("usb_bus", "uhci.0"), ("passed", False), ("passed", 1)):
            with self.subTest(field=field, value=value):
                self.write(path, {**original, field: value})
                self.assertFalse(self.result()[1])

    def test_preview_evidence_requires_same_app_beta_identity(self):
        for name in ("lifecycle.json", "large-drive.json"):
            path = self.path(name, channel="preview")
            original = path.read_bytes()
            report = json.loads(original)
            self.assertEqual("io.github.xntso.vendroid", report["package"])
            self.assertEqual("0.2.0-beta", report["version"])
            for field, value in (("package", "io.github.xntso.vendroid.preview"),
                                 ("version", "0.2.0-preview"), ("version", VERSION)):
                with self.subTest(report=name, field=field, value=value):
                    try:
                        self.write(path, {**report, field: value})
                        self.assertFalse(self.result()[1])
                    finally:
                        path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_every_candidate_gpt_repair_and_boot_checkpoint_is_required(self):
        path = self.path("lifecycle.json")
        original = json.loads(path.read_text())
        for name in summary.GPT_CHECKPOINTS:
            with self.subTest(checkpoint=name):
                report = {**original, "checkpoints": [item for item in original["checkpoints"] if item["name"] != name]}
                self.write(path, report)
                self.assertFalse(self.result()[1])

    def test_duplicate_checkpoint_cannot_hide_incomplete_evidence(self):
        path = self.path("lifecycle.json")
        report = json.loads(path.read_text())
        report["checkpoints"].append(report["checkpoints"][0])
        self.write(path, report)
        self.assertFalse(self.result()[1])

    def test_gpt_selection_policy_must_match_each_channel(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                path = self.path("lifecycle.json", channel=channel)
                report = json.loads(path.read_text())
                original = path.read_bytes()
                policy = next(item["details"] for item in report["checkpoints"] if item["name"] == "partition-style-policy")
                policy["gpt_enabled"] = not policy["gpt_enabled"]
                self.write(path, report)
                self.assertFalse(self.result()[1])
                path.write_bytes(original)

    def test_missing_boot_report_or_serial_marker_blocks_validation(self):
        for file in ("report.json", "bios/serial.log", "uefi/serial.log"):
            with self.subTest(file=file):
                path = self.path(f"boot-install/firmware-fixture/{file}")
                original = path.read_bytes()
                path.unlink()
                self.assertFalse(self.result()[1])
                path.write_bytes(original)
        self.path("boot-install/firmware-fixture/uefi/serial.log").write_text(summary.BOOT_MARKER + "\n")
        self.assertFalse(self.result()[1])

    def test_xhci_lifecycle_requires_the_alpine_login_on_both_firmwares(self):
        lifecycle = self.path("lifecycle.json")
        original = lifecycle.read_bytes()
        report = json.loads(original)
        report["checkpoints"] = [item for item in report["checkpoints"]
                                 if item["name"] != summary.LINUX_BOOT_CHECKPOINT]
        self.write(lifecycle, report)
        self.assertFalse(self.result()[1])
        lifecycle.write_bytes(original)
        self.assertTrue(self.result()[1])

        for mode, text in (("bios", "Welcome to Alpine Linux 3.24\n"), ("uefi", "localhost login: \n"),
                           ("uefi", "Mounting boot media, please wait ......\n")):
            with self.subTest(mode=mode, text=text):
                serial = self.path(f"{summary.LINUX_BOOT_DIRECTORY}/linux-fixture/{mode}/serial.log")
                kept = serial.read_bytes()
                serial.write_text(text, encoding="utf-8")
                self.assertFalse(self.result()[1])
                serial.write_bytes(kept)

    def test_uhci_lifecycle_does_not_require_the_alpine_boot(self):
        lifecycle = self.path("lifecycle.json", controller="uhci")
        names = {item["name"] for item in json.loads(lifecycle.read_text(encoding="utf-8"))["checkpoints"]}
        self.assertNotIn(summary.LINUX_BOOT_CHECKPOINT, names)
        self.assertTrue(self.result()[1])

    def test_wrong_commit_file_blocks_validation(self):
        directory = self.path("lifecycle.json").parent.parent
        (directory / "commit.txt").write_text("b" * 40 + "\n")
        self.assertFalse(self.result()[1])

    def test_missing_large_drive_result_blocks_validation(self):
        self.path("large-drive.json").unlink()
        self.assertFalse(self.result()[1])

    def test_candidate_cannot_pass_by_installing_the_preview_large_drive(self):
        path = self.path("large-drive.json")
        report = json.loads(path.read_text())
        report["simulated_large_drive"] = {"style": "gpt", "size_bytes": summary.LARGE_DRIVE_BYTES}
        self.write(path, report)
        self.assertFalse(self.result()[1])

    def test_large_drive_capacity_and_channel_policy_are_required(self):
        path = self.path("large-drive.json", channel="preview")
        report = json.loads(path.read_text())
        report["simulated_large_drive"]["size_bytes"] = 256 * 1024**2
        self.write(path, report)
        self.assertFalse(self.result()[1])

    def test_missing_clear_ventoy_result_blocks_validation(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                path = self.path("clear-ventoy.json", channel=channel)
                original = path.read_bytes()
                path.unlink()
                text, passed = self.result()
                self.assertFalse(passed)
                self.assertIn("Missing or incomplete |\n", text)
                path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_clear_ventoy_requires_both_verified_outcomes(self):
        path = self.path("clear-ventoy.json")
        original = path.read_bytes()
        cases = (
            ("passed", False), ("layout", "mbr"), ("commit", "b" * 40), ("usb_bus", "uhci.0"),
            ("installed", {"style": "mbr"}),
            ("exfat", {"style": "gpt", "partition": {"start_lba": 2048}, "round_trip_files": ["a"]}),
            ("exfat", {"style": "mbr", "partition": {"start_lba": 4096}, "round_trip_files": ["a"]}),
            ("exfat", {"style": "mbr", "partition": {"start_lba": 2048}, "round_trip_files": []}),
            ("exfat_rescan", "ventoy"),
            ("unallocated", {"checked_old_vtoyefi": False, "sfdisk": "no partition table",
                             "blkid": "no signature"}),
            ("unallocated", {"checked_old_vtoyefi": True, "sfdisk": "skipped", "blkid": "no signature"}),
            ("unallocated", {"checked_old_vtoyefi": True, "sfdisk": "no partition table"}),
            ("unallocated_rescan", "existing-partitions"),
            ("unallocated", None),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.write(path, {**json.loads(original), field: value})
                self.assertFalse(self.result()[1])
        path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_uhci_does_not_require_clear_ventoy(self):
        self.assertFalse(self.path("clear-ventoy.json", controller="uhci").exists())
        self.assertTrue(self.result()[1])

    def test_malformed_reports_fail_without_crashing(self):
        path = self.path("lifecycle.json")
        for value in ([], {"checkpoints": "invalid"}, None):
            with self.subTest(value=value):
                self.write(path, value)
                self.assertFalse(self.result()[1])

    def test_candidate_profile_rejects_preview_package_configuration(self):
        with mock.patch.dict("os.environ", {"VENDROID_TEST_CHANNEL": "gpt-candidate",
                                           "VENDROID_PACKAGE_NAME": "io.github.xntso.vendroid.preview"}, clear=True):
            with self.assertRaises(ValueError):
                configured_profile()

    def test_preview_profile_accepts_shared_app_beta_configuration(self):
        environment = {"VENDROID_TEST_CHANNEL": "preview", "VENDROID_VERSION": VERSION,
                       "VENDROID_PACKAGE_NAME": "io.github.xntso.vendroid", "VENDROID_APP_NAME": "Vendroid",
                       "VENDROID_EXPECTED_VERSION": "0.2.0-beta", "VENDROID_PARTITION_STYLE": "GPT (Preview)"}
        with mock.patch.dict("os.environ", environment, clear=True):
            profile = configured_profile()
        self.assertEqual("preview", profile.channel)
        self.assertEqual("io.github.xntso.vendroid", profile.package)
        self.assertEqual("Vendroid", profile.app_name)
        self.assertEqual("0.2.0-beta", profile.version(VERSION))
        self.assertEqual("gpt", profile.layout)
        self.assertTrue(profile.supports_large_drives)

    def test_preview_profile_rejects_old_separate_app_configuration(self):
        for name, value in (("VENDROID_PACKAGE_NAME", "io.github.xntso.vendroid.preview"),
                            ("VENDROID_APP_NAME", "V-Preview"),
                            ("VENDROID_EXPECTED_VERSION", "0.2.0-preview"),
                            ("VENDROID_EXPECTED_VERSION", VERSION)):
            with self.subTest(name=name, value=value):
                with mock.patch.dict("os.environ", {"VENDROID_TEST_CHANNEL": "preview", name: value}, clear=True):
                    with self.assertRaises(ValueError):
                        configured_profile()


if __name__ == "__main__":
    unittest.main()
