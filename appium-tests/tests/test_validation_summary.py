"""Stdlib-only evidence gate regressions. Run in GitHub Actions, without Appium."""

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock


_spec = importlib.util.spec_from_file_location(
    "vendroid_validation_summary",
    Path(__file__).resolve().parents[1] / "scripts" / "summarize-validation.py",
)
summary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(summary)
from vendroid.android_evidence import UnitTestResults
from vendroid.firmware_validation import BOOT_MARKER
from vendroid.validation_profiles import configured_profile

COMMIT = "a" * 40
VERSION = "0.2.0"


class ValidationVersionTest(unittest.TestCase):
    def test_standalone_version_matches_gradle_and_ci_can_override_it(self):
        gradle = (Path(__file__).resolve().parents[2] / "app/build.gradle.kts").read_text(encoding="utf-8")
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertIn(f'versionName = "{summary.configured_version()}"', gradle)
        with mock.patch.dict("os.environ", {"VENDROID_VERSION": "1.2.3"}, clear=True):
            self.assertEqual("1.2.3", summary.configured_version())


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
                    checkpoint = {"name": name, "source_sha256": "1" * 64, "copy_sha256": "1" * 64,
                                  "image_bytes": (1024 if controller == "xhci" else 256) * 1024**2}
                    if name == summary.LINUX_BOOT_CHECKPOINT:
                        run = evidence / summary.LINUX_BOOT_DIRECTORY / "linux-fixture"
                        details = {"passed": True, "modes": {}, "checkpoint": checkpoint}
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
                        details = {"passed": True, "modes": {}, "checkpoint": checkpoint}
                        for mode in ("bios", "uefi"):
                            mode_directory = run / mode
                            mode_directory.mkdir(parents=True)
                            firmware = "pc" if mode == "bios" else "efi"
                            (mode_directory / "serial.log").write_text(
                                f"{BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE={firmware}\n", encoding="utf-8",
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
                    self.write(evidence / "card-reader.json", {
                        **identity, "layout": profile.layout, "offered_luns": [1, 2, 3],
                        "initial_lun": 1, "selected_lun": 2, "cancelled_clear_lun": 2,
                        "cards": {
                            "1": {"read_only": False, "before_sha256": "a" * 64, "after_sha256": "a" * 64},
                            "2": {"read_only": False, "before_sha256": "b" * 64, "after_sha256": "d" * 64},
                            "3": {"read_only": True, "before_sha256": "c" * 64, "after_sha256": "c" * 64},
                        },
                        "installed": {"style": profile.layout, "size_bytes": summary.CARD_BYTES,
                                      "exfat": {"label": "SLOT3", "cluster_size": 64 * 1024},
                                      "secure_boot": {"state": "enabled"}},
                    })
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
                    run = evidence / summary.SECURE_BOOT_DIRECTORY / "secureboot-fixture"
                    for role, text in (("positive", f"{BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n"),
                                       ("negative", "\x1b[0mVerification failed: (0x1A) Security Violation\r\n")):
                        (run / role).mkdir(parents=True)
                        (run / role / "serial.log").write_text(text, encoding="utf-8")
                    boot = {"passed": True, "expected_secure_boot": True, "vtoyefi": {"state": "enabled"}, "checks": {
                        "positive": {"passed": True, "marker_seen": True, "firmware_seen": True,
                                     "secure_boot_enforced": True, "mok_enrolled": True},
                        "negative": {"passed": True, "marker_seen": False, "booted": False, "timed_out": False,
                                     "secure_boot_enforced": True, "mok_enrolled": False, "launched": True,
                                     "rejections": ["Verification failed", "Security Violation"]},
                    }}
                    self.write(run / "report.json", boot)
                    self.write(evidence / summary.SECURE_BOOT_REPORT, {
                        **identity, "layout": profile.layout, "expected_secure_boot": True,
                        "vtoyefi": {"state": "enabled", "enabled": True}, "boot": boot,
                    })
                    if profile.channel == "preview":
                        disabled_run = evidence / summary.SECURE_BOOT_DISABLED_DIRECTORY / "secureboot-fixture"
                        for role, text in (("positive", f"{BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=efi\n"),
                                           ("negative", "BdsDxe: failed to load Boot0001: Access Denied\r\n")):
                            (disabled_run / role).mkdir(parents=True)
                            (disabled_run / role / "serial.log").write_text(text, encoding="utf-8")
                        disabled_boot = {
                            "passed": True, "expected_secure_boot": False, "vtoyefi": {"state": "disabled"},
                            "checks": {
                                "positive": {"passed": True, "marker_seen": True, "firmware_seen": True,
                                             "secure_boot_enforced": False, "mok_enrolled": False},
                                "negative": {"passed": True, "marker_seen": False, "booted": False, "timed_out": False,
                                             "secure_boot_enforced": True, "mok_enrolled": False, "launched": True,
                                             "rejections": ["Access Denied"]},
                            },
                        }
                        self.write(disabled_run / "report.json", disabled_boot)
                        self.write(evidence / summary.SECURE_BOOT_POLICY_REPORT, {
                            **identity, "layout": profile.layout, "toggle_enabled": True,
                            "expected_secure_boot": False, "vtoyefi": {"state": "disabled", "enabled": False},
                            "boot": disabled_boot, "detected_before_repair": "Secure Boot: Disabled",
                            "repaired_vtoyefi": {"state": "disabled", "enabled": False},
                            "detected_after_repair": "Secure Boot: Disabled",
                        })
                    else:
                        self.write(evidence / summary.SECURE_BOOT_POLICY_REPORT, {
                            **identity, "layout": profile.layout, "toggle_enabled": False, "default_checked": True,
                        })

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def secure_boot_reports(self, channel="gpt-candidate"):
        """The secure-boot.json path and the run's report.json path, which must stay identical."""
        path = self.path(summary.SECURE_BOOT_REPORT, channel=channel)
        return path, path.parent / summary.SECURE_BOOT_DIRECTORY / "secureboot-fixture" / "report.json"

    def change_secure_boot(self, change, channel="gpt-candidate"):
        """Apply change to the report and, unless it edits only the wrapper, to report.json as well."""
        path, run_report = self.secure_boot_reports(channel)
        report = json.loads(path.read_text(encoding="utf-8"))
        change(report)
        self.write(path, report)
        self.write(run_report, report["boot"])

    def path(self, name, channel="gpt-candidate", controller="xhci"):
        return self.root / f"qemu-diagnostics-{channel}-{controller}" / "validation" / name

    def result(self):
        return summary.summarize(self.root, expected_commit=COMMIT, base_version=VERSION)

    def test_complete_matrix_passes_with_relocated_boot_logs(self):
        text, passed = self.result()
        self.assertTrue(passed)
        self.assertIn("| gpt-candidate | GPT | xhci | Pass | Pass: blocked without writes | "
                      "Pass: only Slot 3 changed | Pass: exFAT and unallocated | Pass: MOK + beta gate |\n", text)
        self.assertIn("| preview | GPT | xhci | Pass | Pass: Preview GPT | "
                      "Pass: only Slot 3 changed | Pass: exFAT and unallocated | Pass: MOK + SB off/repair |\n", text)
        self.assertIn("| gpt-candidate | GPT | uhci | Pass | Not scheduled | Not scheduled | "
                      "Not scheduled | Not scheduled |\n", text)

    def test_a_fresh_guest_cannot_mask_missing_firmware_evidence_on_the_original(self):
        evidence = self.path("lifecycle.json", channel="preview").parent
        original = evidence.parent / "guest-crash/validation"
        shutil.copytree(evidence, original)
        self.assertTrue(self.result()[1])
        for name in ("boot-install/firmware-fixture/uefi/serial.log",
                     "secure-boot/secureboot-fixture/positive/serial.log", "secure-boot.json"):
            with self.subTest(name=name):
                (original / name).unlink()
                self.assertFalse(self.result()[1])
                shutil.copyfile(evidence / name, original / name)

    def test_complete_storage_reports_alone_are_insufficient_for_ci(self):
        text, passed = summary.summarize_ci(self.root, commit=COMMIT, base_version=VERSION,
                                            version_code="40", ventoy_version="1.1.18")
        self.assertFalse(passed)
        self.assertIn("Storage and firmware: PASS", text)
        self.assertIn("Missing or invalid evidence", text)
        for label in ("Debug APK", "Unit tests", "Lint", "preview APK", "stable APK", "gpt-candidate APK"):
            self.assertIn(label, text)

    def test_summary_checks_both_installations_against_the_verified_hash_for_each_variant(self):
        hashes = {variant: str(i) * 64 for i, variant in enumerate(["debug", "optimized", "preview", "gptCandidate"])}
        units = UnitTestResults(295, [(12.3456, "Reader.test\n<br>")])
        with (mock.patch.object(summary, "check_unit_tests", return_value=units),
              mock.patch.object(summary, "check_lint", return_value=0),
              mock.patch.object(summary, "check_apk_reports", side_effect=lambda _, variant, **kw: hashes[variant]),
              mock.patch.object(summary, "check_guest_logs") as logs,
              mock.patch.object(summary, "check_vm_evidence") as vm):
            vm.return_value = {"test_ventoy_lifecycle_and_firmware": 21, "other": 9}
            logs.return_value = {"com.android.launcher3": 2, "com.android.systemui": 1, "buffer_timeouts": 25}
            args = dict(commit=COMMIT, base_version=VERSION, version_code="40", ventoy_version="1.1.18")
            text, passed = summary.summarize_ci(self.root, **args)
            self.assertTrue(passed)
            self.assertIn("295 unit tests passed", text)
            self.assertIn("12.35s · <code>Reader.test &lt;br&gt;</code>", text)
            self.assertEqual(vm.call_count, 6)
            self.assertEqual(logs.call_count, 6)
            self.assertIn("| preview | xhci | 2 | 1 | 25 |", text)
            for channel, variant in summary.VARIANTS.items():
                for bus in ("uhci", "xhci"):
                    logs.assert_any_call(self.root / f"qemu-diagnostics-{channel}-{bus}",
                                         summary.PROFILES[channel], bus)
                    vm.assert_any_call(self.root / f"qemu-diagnostics-{channel}-{bus}",
                                       summary.PROFILES[channel], bus, commit=COMMIT, base_version=VERSION,
                                       version_code="40", apk_sha256=hashes[variant])
            logs.side_effect = ValueError("io.github.xntso.vendroid ANR")
            text, passed = summary.summarize_ci(self.root, **args)
            self.assertFalse(passed)
            self.assertIn("io.github.xntso.vendroid ANR", text)
            logs.side_effect = None
            vm.side_effect = ValueError("bad report\n::error::<br>")
            text, passed = summary.summarize_ci(self.root, **args)
            self.assertFalse(passed)
            self.assertIn("bad report ::error::&lt;br&gt;", text)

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
        self.path("boot-install/firmware-fixture/uefi/serial.log").write_text(BOOT_MARKER + "\n")
        self.assertFalse(self.result()[1])

    def test_marker_does_not_hide_missing_or_prohibited_probe_modules(self):
        for name in ("boot-install/firmware-fixture/uefi/serial.log",
                     "secure-boot/secureboot-fixture/positive/serial.log",
                     "secure-boot-disabled/secureboot-fixture/positive/serial.log"):
            log = self.path(name, channel="preview")
            original = log.read_bytes()
            for error_line in (
                b"error: file `/boot/grub/x86_64-efi/part_bsd.mod' not found.\n",
                b"error: prohibited by secure boot policy.\n",
                b"error: file `/boot/grub/x86_64-efi/part_bsd.mod' prohibited by secure boot policy.\n",
            ):
                with self.subTest(name=name, error_line=error_line):
                    log.write_bytes(error_line + original)
                    self.assertFalse(self.result()[1])
                    log.write_bytes(original)
        negative = self.path("secure-boot/secureboot-fixture/negative/serial.log", channel="preview")
        original = negative.read_bytes()
        negative.write_bytes(original + b"error: prohibited by secure boot policy.\n")
        self.assertTrue(self.result()[1])
        negative.write_bytes(original)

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

    def test_boot_copies_must_match_the_exact_installation_and_named_checkpoint(self):
        lifecycle = self.path("lifecycle.json")
        copy = self.path(f"{summary.LINUX_BOOT_DIRECTORY}/linux-fixture/report.json")
        original = lifecycle.read_text()
        for change in ({"name": "boot-after-update"}, {"image_bytes": 0}, {"copy_sha256": "c" * 64},
                       {"source_sha256": "c" * 64, "copy_sha256": "c" * 64},
                       {"source_sha256": "", "copy_sha256": ""}):
            with self.subTest(change=change):
                report = json.loads(original)
                linux = next(item["details"] for item in report["checkpoints"]
                             if item["name"] == summary.LINUX_BOOT_CHECKPOINT)
                linux["checkpoint"].update(change)
                self.write(lifecycle, report)
                self.write(copy, linux)
                self.assertFalse(self.result()[1])

    def test_uhci_lifecycle_does_not_require_the_alpine_boot(self):
        lifecycle = self.path("lifecycle.json", controller="uhci")
        names = {item["name"] for item in json.loads(lifecycle.read_text(encoding="utf-8"))["checkpoints"]}
        self.assertNotIn(summary.LINUX_BOOT_CHECKPOINT, names)
        self.assertTrue(self.result()[1])

    def test_wrong_commit_file_blocks_validation(self):
        directory = self.path("lifecycle.json").parent.parent
        (directory / "commit.txt").write_text("b" * 40 + "\n")
        self.assertFalse(self.result()[1])

    def test_an_entire_artifact_from_another_revision_cannot_show_passing_storage_checks(self):
        directory = self.path("lifecycle.json").parent.parent
        (directory / "commit.txt").write_text("b" * 40 + "\n")
        for path in (directory / "validation").glob("*.json"):
            report = json.loads(path.read_text())
            report["commit"] = "b" * 40
            self.write(path, report)
        text, passed = self.result()
        self.assertFalse(passed)
        row = next(line for line in text.splitlines() if line.startswith("| gpt-candidate | GPT | xhci |"))
        self.assertNotIn("Pass", row)
        self.assertEqual(5, row.count("FAIL / incomplete"))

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

    def test_card_reader_evidence_required_on_xhci_in_every_channel(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                self.assertFalse(self.path("card-reader.json", channel=channel, controller="uhci").exists())
                path = self.path("card-reader.json", channel=channel)
                original = path.read_bytes()
                path.unlink()
                text, passed = self.result()
                self.assertFalse(passed)
                self.assertIn("| Missing or incomplete | Pass: exFAT and unallocated |", text)
                path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_card_reader_requires_slot_switch_and_an_install_on_only_the_selected_card(self):
        path = self.path("card-reader.json")
        original = path.read_bytes()
        for field, value in (
            ("passed", False), ("commit", "b" * 40), ("usb_bus", "uhci.0"), ("layout", "mbr"),
            ("offered_luns", [0, 1, 2, 3]), ("offered_luns", [1, 2]), ("initial_lun", True),
            ("initial_lun", 2), ("selected_lun", 1), ("selected_lun", 3), ("cards.1", None),
            ("cancelled_clear_lun", 1), ("cancelled_clear_lun", None),
            ("cards.1.read_only", True), ("cards.3.read_only", False),
            ("cards.1.after_sha256", "f" * 64), ("cards.3.after_sha256", "f" * 64),
            ("cards.2.after_sha256", "b" * 64), ("cards.2.after_sha256", "a" * 64),
            ("cards.2.before_sha256", "a" * 64), ("cards.2.after_sha256", "invalid"),
            ("installed", None), ("installed.style", "mbr"), ("installed.size_bytes", 512),
            ("installed.exfat.label", "SLOT2"), ("installed.exfat.cluster_size", 4096),
            ("installed.secure_boot.state", "disabled"),
        ):
            with self.subTest(field=field, value=value):
                report = json.loads(original)
                target = report
                *parents, name = field.split(".")
                for key in parents:
                    target = target[key]
                target[name] = value
                self.write(path, report)
                self.assertFalse(self.result()[1])
        path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_missing_clear_ventoy_result_blocks_validation(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                path = self.path("clear-ventoy.json", channel=channel)
                original = path.read_bytes()
                path.unlink()
                text, passed = self.result()
                self.assertFalse(passed)
                self.assertIn(
                    f"| Missing or incomplete | Pass: {'MOK + SB off/repair' if channel == 'preview' else 'MOK + beta gate'} |\n",
                    text,
                )
                path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_missing_secure_boot_result_blocks_validation(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                path = self.path(summary.SECURE_BOOT_REPORT, channel=channel)
                original = path.read_bytes()
                path.unlink()
                text, passed = self.result()
                self.assertFalse(passed)
                self.assertIn("| Pass: exFAT and unallocated | Missing or incomplete |\n", text)
                path.write_bytes(original)
        self.assertTrue(self.result()[1])

    def test_secure_boot_requires_the_enforced_mok_boot_and_the_refusal_without_it(self):
        def assign(*keys_and_value):
            *keys, field, value = keys_and_value

            def change(report):
                target = report
                for key in keys:
                    target = target[key]
                target[field] = value
            return change

        cases = (
            assign("passed", False), assign("layout", "mbr"), assign("commit", "b" * 40),
            assign("expected_secure_boot", False), assign("vtoyefi", "state", "disabled"),
            assign("boot", "passed", False), assign("boot", "expected_secure_boot", False),
            assign("boot", "vtoyefi", "state", "inconsistent"),
            assign("boot", "checks", "positive", "passed", False),
            assign("boot", "checks", "positive", "secure_boot_enforced", False),
            assign("boot", "checks", "positive", "mok_enrolled", False),
            assign("boot", "checks", "positive", "marker_seen", False),
            assign("boot", "checks", "negative", "passed", False),
            assign("boot", "checks", "negative", "secure_boot_enforced", False),
            assign("boot", "checks", "negative", "mok_enrolled", True),
            assign("boot", "checks", "negative", "marker_seen", True),
            assign("boot", "checks", "negative", "marker_seen", None),
            assign("boot", "checks", "negative", "launched", False),
            assign("boot", "checks", "negative", "timed_out", True),
            assign("boot", "checks", "negative", "booted", True),
            assign("boot", "checks", "negative", "rejections", ["Access Denied"]),
        )
        path, run_report = self.secure_boot_reports()
        original, original_run = path.read_bytes(), run_report.read_bytes()
        for index, change in enumerate(cases):
            with self.subTest(case=index):
                self.change_secure_boot(change)
                self.assertFalse(self.result()[1])
                path.write_bytes(original)
                run_report.write_bytes(original_run)
        self.assertTrue(self.result()[1])

    def test_secure_boot_report_must_match_its_run_and_be_unique(self):
        path, run_report = self.secure_boot_reports()
        original = run_report.read_bytes()
        report = json.loads(original)
        report["accelerator"] = "tcg"
        self.write(run_report, report)
        self.assertFalse(self.result()[1])
        run_report.write_bytes(original)
        duplicate = run_report.parent.with_name("secureboot-second")
        duplicate.mkdir()
        (duplicate / "report.json").write_bytes(original)
        self.assertFalse(self.result()[1])
        (duplicate / "report.json").unlink()
        duplicate.rmdir()
        self.assertTrue(self.result()[1])

    def test_secure_boot_rereads_both_guest_consoles(self):
        _, run_report = self.secure_boot_reports()
        positive = run_report.parent / "positive" / "serial.log"
        negative = run_report.parent / "negative" / "serial.log"
        kept_positive, kept_negative = positive.read_bytes(), negative.read_bytes()
        for log, text in ((positive, "VENDROID_CI_BOOT_FIRMWARE=efi\n"),
                          (positive, f"{BOOT_MARKER}\nVENDROID_CI_BOOT_FIRMWARE=pc\n"),
                          (negative, f"Verification failed\n{BOOT_MARKER}\n"),
                          (negative, "BdsDxe: loading Boot0001\n")):
            with self.subTest(log=log.parent.name, text=text):
                log.write_text(text, encoding="utf-8")
                self.assertFalse(self.result()[1])
                positive.write_bytes(kept_positive)
                negative.write_bytes(kept_negative)
        positive.unlink()
        self.assertFalse(self.result()[1])
        positive.write_bytes(kept_positive)
        # An unresponsive guest might never have attempted the boot.
        negative.write_text("BdsDxe: loading Boot0001\n", encoding="utf-8")
        self.change_secure_boot(lambda report: report["boot"]["checks"]["negative"].update(timed_out=True))
        self.assertFalse(self.result()[1])

    def test_disabled_preview_policy_still_needs_the_refusal_on_the_console(self):
        path = self.path(summary.SECURE_BOOT_DISABLED_DIRECTORY, channel="preview")
        negative = path / "secureboot-fixture" / "negative" / "serial.log"
        negative.write_text("BdsDxe: failed to load Boot0001: Not Found\n", encoding="utf-8")
        self.assertFalse(self.result()[1])

    def test_missing_or_tampered_secure_boot_policy_blocks_validation(self):
        for channel in summary.PROFILES:
            with self.subTest(channel=channel):
                path = self.path(summary.SECURE_BOOT_POLICY_REPORT, channel=channel)
                original = path.read_bytes()
                path.unlink()
                self.assertFalse(self.result()[1])
                path.write_bytes(original)
        # Repair must preserve Secure Boot disabled on preview.
        preview_path = self.path(summary.SECURE_BOOT_POLICY_REPORT, channel="preview")
        kept = preview_path.read_bytes()
        report = json.loads(kept)
        report["repaired_vtoyefi"]["state"] = "enabled"
        self.write(preview_path, report)
        self.assertFalse(self.result()[1])
        preview_path.write_bytes(kept)
        self.assertTrue(self.result()[1])

    def test_uhci_does_not_require_secure_boot(self):
        self.assertFalse(self.path(summary.SECURE_BOOT_REPORT, controller="uhci").exists())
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
