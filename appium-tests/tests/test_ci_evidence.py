"""Stdlib-only regressions for VM identity and JUnit evidence verification."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from vendroid import ci_evidence
from vendroid.ci_evidence import (
    COMMON_REQUIRED_TESTS,
    UI_TESTS,
    XHCI_ONLY_TESTS,
    check_vm_evidence,
)
from vendroid.firmware_validation import FirmwareBootError
from vendroid.validation_profiles import LARGE_DRIVE_BYTES, PROFILES


COMMIT = "2ab85d52e196ff765cb3c2ba92a4c75d8460ba7c"
APK_SHA256 = "684ee989c0c1bca46c462c11845f49080aaef7cbf70f237d0ebf7782a84de935"
BASE_VERSION = "0.3.0"
VERSION_CODE = "40"

TEST_CLASSNAMES = {
    "test_language_choice_persists_and_arabic_mirrors_the_actual_home_ui": "tests.test_languages",
    "test_home_identity_and_privacy_policy_action": "tests.test_vendroid_smoke",
}


def _package_dump(
    package: str,
    version_name: str,
    version_code: str,
    *,
    user0_lines: tuple[str, ...] = (
        "    User 0: ceDataInode=4252 installed=true hidden=false suspended=false",
    ),
) -> str:
    user0_block = "\n".join(user0_lines)
    if user0_block:
        user0_block += "\n"
    return (
        "Activity Resolver Table:\n"
        "  Non-Data Actions:\n"
        f"      android.intent.action.MAIN:\n        35ff933 {package}/.ui.MainActivity filter e3cd4f0\n\n"
        "Packages:\n"
        f"  Package [{package}] (a4bb41d):\n"
        "    userId=10282\n"
        f"    pkg=Package{{e8ab692 {package}}}\n"
        f"    versionCode={version_code} minSdk=23 targetSdk=36\n"
        "    minExtensionVersions=[]\n"
        f"    versionName={version_name}\n"
        "    splits=[base]\n"
        f"{user0_block}\n"
        "Queries:\n"
        "  system apps queryable: false\n"
        "  queryable via interaction:\n"
        "    User 0:\n"
    )


def _junit_xml(
    passed: dict[str, float],
    skipped: dict[str, str] | None = None,
    *,
    failures: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    wrap_testsuites: bool = True,
    skip_type: str | None = "pytest.skip",
) -> str:
    skipped = skipped or {}
    failures = failures or {}
    errors = errors or {}
    cases: list[str] = []
    for name, seconds in passed.items():
        classname = TEST_CLASSNAMES.get(name, "tests.test_qemu")
        cases.append(f'<testcase classname="{classname}" name="{name}" time="{seconds:.3f}" />')
    for name, reason in skipped.items():
        classname = TEST_CLASSNAMES.get(name, "tests.test_qemu")
        type_attr = f' type="{skip_type}"' if skip_type is not None else ""
        cases.append(
            f'<testcase classname="{classname}" name="{name}" time="0.000">'
            f'<skipped{type_attr} message="{reason}">{reason}</skipped></testcase>'
        )
    for name, message in failures.items():
        classname = TEST_CLASSNAMES.get(name, "tests.test_qemu")
        cases.append(
            f'<testcase classname="{classname}" name="{name}" time="1.250">'
            f'<failure message="{message}">traceback</failure></testcase>'
        )
    for name, message in errors.items():
        classname = TEST_CLASSNAMES.get(name, "tests.test_qemu")
        cases.append(
            f'<testcase classname="{classname}" name="{name}" time="0.500">'
            f'<error message="{message}">setup error</error></testcase>'
        )
    total = len(cases)
    total_time = sum(passed.values())
    suite = (
        f'<testsuite name="pytest" errors="{len(errors)}" failures="{len(failures)}" '
        f'skipped="{len(skipped)}" tests="{total}" time="{total_time:.3f}">'
        + "".join(cases)
        + "</testsuite>"
    )
    if wrap_testsuites:
        return f'<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">{suite}</testsuites>'
    return f'<?xml version="1.0" encoding="utf-8"?>{suite}'


def _default_cases(controller: str) -> tuple[dict[str, float], dict[str, str]]:
    if controller == "xhci":
        passed = {
            "test_ventoy_lifecycle_and_firmware": 836.605,
            f"test_large_sparse_drive_policy[{LARGE_DRIVE_BYTES}]": 51.939,
            "test_card_reader_installs_only_on_selected_slot": 58.919,
            "test_clear_ventoy_to_exfat_and_unallocated": 125.083,
            "test_secure_boot_toggle_detection_and_preservation": 93.843,
            "test_mirror_check_starts_without_age_entry": 20.748,
        }
        return passed, {}
    passed = {
        "test_language_choice_persists_and_arabic_mirrors_the_actual_home_ui": 35.565,
        "test_ventoy_lifecycle_and_firmware": 701.548,
        "test_mirror_check_starts_without_age_entry": 20.968,
        "test_home_identity_and_privacy_policy_action": 17.603,
    }
    skipped = {name: "Runs once per channel on xHCI" for name in sorted(XHCI_ONLY_TESTS)}
    return passed, skipped


class GuestLogTest(unittest.TestCase):
    prefix = "12-30 01:41:19.074  1000  6369 "
    app_record = prefix + "I ActivityTaskManager: Displayed io.github.xntso.vendroid/.ui.MainActivity\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        logcat = self.directory / "logcat"
        logcat.mkdir()
        for name in COMMON_REQUIRED_TESTS | XHCI_ONLY_TESTS | UI_TESTS:
            (logcat / f"{name}.log").write_text(self.app_record)
        self.log = logcat / "test_mirror_check_starts_without_age_entry.log"

    def check(self, controller="xhci"):
        return ci_evidence.check_guest_logs(self.directory, PROFILES["preview"], controller)

    def test_records_system_alerts_and_buffer_timeouts_without_treating_them_as_app_hangs(self):
        events = [
            "E ActivityManager: ANR in com.android.launcher3",
            "E ActivityManager: ANR in com.android.systemui (com.android.systemui/.usb.UsbPermissionActivity)",
            "W OpenGLRenderer: dequeueBuffer failed, error = -110; switching to fallback",
            "E AndroidRuntime: Process: com.google.android.gms, PID: 2205",
            "E ActivityManager: ANR in io.github.xntso.vendroid.other",
            "I appium  : example E ActivityManager: ANR in io.github.xntso.vendroid",
        ]
        self.log.write_text(self.app_record + "".join(self.prefix + line + "\n" for line in events))
        self.assertEqual(self.check(), {"com.android.launcher3": 1, "com.android.systemui": 1, "buffer_timeouts": 1})

    def test_app_and_driver_faults_block_even_when_the_app_returns(self):
        for event in (
            "E ActivityManager: ANR in io.github.xntso.vendroid",
            "E ActivityManager: ANR in io.appium.uiautomator2.server",
            "E ActivityManager: ANR in io.appium.settings (io.appium.settings/.Settings)",
            "E AndroidRuntime: Process: io.github.xntso.vendroid:worker, PID: 33",
            "F DEBUG   : Cmdline: io.github.xntso.vendroid",
            "F DEBUG   : pid: 22, tid: 33, name: worker  >>> io.github.xntso.vendroid <<<",
        ):
            with self.subTest(event=event):
                self.log.write_text(self.prefix + event + "\n" + self.app_record)
                with self.assertRaisesRegex(ValueError, r"(ANR|crash) in test_mirror_check"):
                    self.check()

    def test_a_filtered_or_empty_log_cannot_substitute_for_the_original(self):
        self.log.with_suffix(".app.log").write_text(self.app_record)
        for text in ("", "--------- beginning of system\n", self.prefix + "I ActivityManager: Ready"):
            self.log.write_text(text)
            with self.assertRaisesRegex(ValueError, "raw logcat"):
                self.check()
        self.log.unlink()
        with self.assertRaises(FileNotFoundError):
            self.check()

    def test_each_controller_requires_its_own_case_logs(self):
        for name in XHCI_ONLY_TESTS:
            (self.log.parent / f"{name}.log").unlink()
        self.assertEqual(self.check("uhci")["com.android.systemui"], 0)
        with self.assertRaises(FileNotFoundError):
            self.check("xhci")
        (self.log.parent / "test_home_identity_and_privacy_policy_action.log").unlink()
        with self.assertRaises(FileNotFoundError):
            self.check("uhci")


class VmEvidenceGateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def make_dir(
        self,
        channel: str = "preview",
        controller: str = "xhci",
        *,
        passed: dict[str, float] | None = None,
        skipped: dict[str, str] | None = None,
    ) -> Path:
        profile = PROFILES[channel]
        directory = self.root / f"qemu-diagnostics-{channel}-{controller}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "commit.txt").write_text(COMMIT + "\n", encoding="utf-8")
        (directory / "apk.sha256").write_text(
            f"{APK_SHA256}  ../apk/app-foss-{channel}.apk\n", encoding="utf-8"
        )
        (directory / "package.txt").write_text(
            _package_dump(profile.package, profile.version(BASE_VERSION), VERSION_CODE),
            encoding="utf-8",
        )
        default_passed, default_skipped = _default_cases(controller)
        (directory / "junit.xml").write_text(
            _junit_xml(
                default_passed if passed is None else passed,
                default_skipped if skipped is None else skipped,
            ),
            encoding="utf-8",
        )
        return directory

    def check(self, directory: Path, channel: str = "preview", controller: str = "xhci", **overrides):
        kwargs = {
            "commit": COMMIT,
            "base_version": BASE_VERSION,
            "version_code": VERSION_CODE,
            "apk_sha256": APK_SHA256,
            **overrides,
        }
        return check_vm_evidence(directory, PROFILES[channel], controller, **kwargs)

    def test_accepts_all_profiles_and_controllers_and_returns_passed_timings(self):
        for channel in PROFILES:
            for controller in ("uhci", "xhci"):
                directory = self.make_dir(channel, controller)
                expected_passed, _ = _default_cases(controller)
                timings = self.check(directory, channel, controller)
                self.assertEqual(expected_passed, timings)

    def test_allows_new_passing_tests_without_allowlisting(self):
        passed, skipped = _default_cases("xhci")
        passed["test_fat32_format_and_boot"] = 42.5
        directory = self.make_dir("preview", "xhci", passed=passed, skipped=skipped)
        timings = self.check(directory, "preview", "xhci")
        self.assertEqual(42.5, timings["test_fat32_format_and_boot"])

    def test_replacement_requires_verified_original_crash_and_fresh_complete_results(self):
        from scripts.test_guest_crash import lost_guest

        directory = self.make_dir()
        previous = directory / "guest-crash"
        (directory / "guest-replacement.txt").write_text("guest-crash\n")
        with self.assertRaises(ValueError):
            self.check(directory)
        previous.mkdir()
        for filename in ("commit.txt", "apk.sha256"):
            (previous / filename).write_bytes((directory / filename).read_bytes())
        lost_guest(previous)
        self.assertEqual(self.check(directory), _default_cases("xhci")[0])
        (directory / "guest-replacement.txt").write_text("unknown")
        with self.assertRaises(ValueError):
            self.check(directory)
        (directory / "guest-replacement.txt").write_text("guest-crash")
        (previous / "commit.txt").write_text("0" * 40)
        with self.assertRaises(ValueError):
            self.check(directory)
        (previous / "commit.txt").write_text(COMMIT)
        (previous / "logcat/disconnect.txt").write_text("unknown")
        with self.assertRaises(ValueError):
            self.check(directory)
        lost_guest(previous)
        (directory / "junit.xml").unlink()
        with self.assertRaises(OSError):
            self.check(directory)

    def test_rescan_recovery_requires_xhci_on_every_channel(self):
        from scripts.test_guest_crash import lost_guest

        for channel in PROFILES:
            for bus in ("xhci", "uhci"):
                directory = self.make_dir(channel, bus)
                previous = directory / "guest-crash"
                previous.mkdir()
                for filename in ("commit.txt", "apk.sha256"):
                    (previous / filename).write_bytes((directory / filename).read_bytes())
                (directory / "guest-replacement.txt").write_text("guest-crash")
                lost_guest(previous, "test_clear_ventoy_to_exfat_and_unallocated")
                with self.subTest(channel=channel, bus=bus):
                    if bus == "xhci":
                        self.assertEqual(self.check(directory, channel, bus), _default_cases(bus)[0])
                    else:
                        with self.assertRaisesRegex(ValueError, "outside xHCI"):
                            self.check(directory, channel, bus)

    def test_accepts_ui_tests_skipped_or_omitted_on_xhci(self):
        passed, _ = _default_cases("xhci")
        skipped = {name: "UI runs on UHCI" for name in sorted(UI_TESTS)}
        directory = self.make_dir("stable", "xhci", passed=passed, skipped=skipped)
        timings = self.check(directory, "stable", "xhci")
        self.assertEqual(passed, timings)

    def test_ignores_optional_store_screenshots_junit_even_if_broken(self):
        directory = self.make_dir("stable", "uhci")
        (directory / "store-screenshots-junit.xml").write_text("<not valid xml", encoding="utf-8")
        timings = self.check(directory, "stable", "uhci")
        self.assertIn("test_ventoy_lifecycle_and_firmware", timings)

    def test_accepts_bare_testsuite_root_and_testcase_output_children(self):
        directory = self.make_dir("preview", "xhci")
        passed, _ = _default_cases("xhci")
        xml = _junit_xml(passed, wrap_testsuites=False).replace(
            'name="test_mirror_check_starts_without_age_entry" time="20.748" />',
            'name="test_mirror_check_starts_without_age_entry" time="20.748">'
            "<system-out>ok</system-out><system-err /></testcase>",
        )
        (directory / "junit.xml").write_text(xml, encoding="utf-8")
        timings = self.check(directory, "preview", "xhci")
        self.assertEqual(passed, timings)

    def test_accepts_binary_mode_sha256_line(self):
        directory = self.make_dir("preview", "xhci")
        (directory / "apk.sha256").write_text(f"{APK_SHA256} *app-foss-preview.apk\n", encoding="utf-8")
        self.assertIn("test_ventoy_lifecycle_and_firmware", self.check(directory))

    def test_missing_required_files_raise_os_error(self):
        for filename in ("commit.txt", "apk.sha256", "package.txt", "junit.xml"):
            with self.subTest(filename=filename):
                directory = self.make_dir("preview", "xhci")
                (directory / filename).unlink()
                with self.assertRaises(OSError):
                    self.check(directory)

    def test_rejects_commit_mismatch_or_malformed_commit_file(self):
        cases = (
            ("b" * 40 + "\n", "commit.txt mismatch"),
            ("not-a-sha\n", "40-hex commit SHA"),
            ("", "40-hex commit SHA"),
            (f"{COMMIT}\n{COMMIT}\n", "40-hex commit SHA"),
        )
        for content, expected_error in cases:
            with self.subTest(content=content):
                directory = self.make_dir("preview", "xhci")
                (directory / "commit.txt").write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    self.check(directory)
                self.assertIn(expected_error, str(caught.exception))

    def test_rejects_invalid_or_multi_line_apk_sha256(self):
        cases = (
            ("0" * 64 + "  ../apk/app-foss-preview.apk\n", "apk.sha256 mismatch"),
            (f"{APK_SHA256}  ../apk/a.apk\n{APK_SHA256}  ../apk/b.apk\n", "exactly 1 SHA-256 line"),
            ("", "exactly 1 SHA-256 line"),
            (f"{APK_SHA256}  ../apk/not-an-apk.txt\n", "must hash an .apk path"),
            (f"{APK_SHA256.upper()}  ../apk/app-foss-preview.apk\n", "Malformed apk.sha256"),
        )
        for content, expected_error in cases:
            with self.subTest(content=content):
                directory = self.make_dir("preview", "xhci")
                (directory / "apk.sha256").write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    self.check(directory)
                self.assertIn(expected_error, str(caught.exception))

    def test_rejects_package_identity_version_and_user0_errors(self):
        profile = PROFILES["preview"]
        valid_user0 = "    User 0: ceDataInode=4252 installed=true hidden=false"
        bad_dumps = (
            (
                _package_dump("io.github.other.app", profile.version(BASE_VERSION), VERSION_CODE),
                "package mismatch",
            ),
            (
                _package_dump(profile.package, BASE_VERSION, VERSION_CODE),
                "versionName mismatch",
            ),
            (
                _package_dump(profile.package, profile.version(BASE_VERSION), "41"),
                "versionCode mismatch",
            ),
            (
                _package_dump(
                    profile.package,
                    profile.version(BASE_VERSION),
                    VERSION_CODE,
                    user0_lines=("    User 0: ceDataInode=4252 installed=false hidden=false",),
                ),
                "does not report User 0 installed=true",
            ),
            (
                # Truncated before User 0 inside Packages; Queries' User 0 line must not satisfy it.
                _package_dump(profile.package, profile.version(BASE_VERSION), VERSION_CODE, user0_lines=()),
                "exactly one User 0 entry in Packages, found 0",
            ),
            (
                _package_dump(
                    profile.package,
                    profile.version(BASE_VERSION),
                    VERSION_CODE,
                    user0_lines=(valid_user0, valid_user0),
                ),
                "exactly one User 0 entry in Packages, found 2",
            ),
            (
                "Unable to find package: io.github.xntso.vendroid\n",
                "exactly one Packages section, found 0",
            ),
            (
                (
                    "Packages:\n"
                    f"  Package [{profile.package}] (1):\n    versionCode={VERSION_CODE}\n"
                    f"    versionName={profile.version(BASE_VERSION)}\n{valid_user0}\n"
                    f"  Package [{profile.package}] (2):\n    versionCode={VERSION_CODE}\n"
                    f"    versionName={profile.version(BASE_VERSION)}\n{valid_user0}\n"
                ),
                "exactly one Package block, found 2",
            ),
            (
                (
                    "Packages:\n"
                    f"  Package [{profile.package}] (1):\n    versionCode={VERSION_CODE}\n"
                    f"    versionCode={VERSION_CODE}\n"
                    f"    versionName={profile.version(BASE_VERSION)}\n{valid_user0}\n"
                ),
                "exactly one versionCode entry, found 2",
            ),
            (
                (
                    "Packages:\n"
                    f"  Package [{profile.package}] (1):\n    versionCode={VERSION_CODE}\n"
                    f"    versionName={profile.version(BASE_VERSION)}\n"
                    f"    versionName={profile.version(BASE_VERSION)}\n{valid_user0}\n"
                ),
                "exactly one versionName entry, found 2",
            ),
        )
        for dump, expected_error in bad_dumps:
            with self.subTest(expected_error=expected_error):
                directory = self.make_dir("preview", "xhci")
                (directory / "package.txt").write_text(dump, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    self.check(directory)
                self.assertIn(expected_error, str(caught.exception))

    def test_rejects_malformed_truncated_or_inconsistent_junit_xml(self):
        valid_xhci = _junit_xml(*_default_cases("xhci"))
        bad_xmls = (
            ("", "junit.xml is empty"),
            ("<testsuites><testsuite", "Malformed junit.xml"),
            ("<results />", "Unexpected root element"),
            ('<testsuites name="empty" />', "one or more <testsuite>"),
            (
                '<testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" /></testsuites>',
                "recorded 0 tests",
            ),
            (valid_xhci.replace('tests="6"', 'tests="7"'), "tests=7 does not match observed 6"),
            (valid_xhci.replace('errors="0"', 'errors="1"'), "errors=1 does not match observed 0"),
            (valid_xhci.replace('failures="0"', 'failures="1"'), "failures=1 does not match observed 0"),
            (valid_xhci.replace('skipped="0"', 'skipped="1"'), "skipped=1 does not match observed 0"),
            (valid_xhci.replace('time="20.748"', 'time="-1.0"'), "non-finite or negative time"),
            (valid_xhci.replace('time="20.748"', 'time="NaN"'), "non-finite or negative time"),
            (valid_xhci.replace('classname="tests.test_qemu"', 'classname=""', 1), "Missing or blank testcase classname"),
        )
        for xml, expected_error in bad_xmls:
            with self.subTest(expected_error=expected_error):
                directory = self.make_dir("preview", "xhci")
                (directory / "junit.xml").write_text(xml, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    self.check(directory)
                self.assertIn(expected_error, str(caught.exception))

    def test_rejects_failed_or_errored_junit_cases(self):
        for kind in ("failures", "errors"):
            with self.subTest(kind=kind):
                passed, _ = _default_cases("xhci")
                del passed["test_mirror_check_starts_without_age_entry"]
                directory = self.make_dir("preview", "xhci")
                (directory / "junit.xml").write_text(
                    _junit_xml(passed, **{kind: {"test_mirror_check_starts_without_age_entry": "boom"}}),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as caught:
                    self.check(directory)
                self.assertIn("test_mirror_check_starts_without_age_entry", str(caught.exception))
                self.assertIn("boom", str(caught.exception))

    def test_teardown_failure_appears_before_pytest_count_mismatch(self):
        # A deferred firmware check can fail after the last test has passed.
        # Pytest counts the error separately but nests it under that testcase.
        name = "test_mirror_check_starts_without_age_entry"
        passed, _ = _default_cases("xhci")
        del passed[name]
        run = "/home/runner/work/vm-outputs/validation/boot-healthy-repair/firmware-1"
        error = FirmwareBootError({
            "checkpoint": {"name": "boot-after-healthy-repair", "previous_probe_pass": "boot-after-install"},
            "report_path": f"{run}/report.json",
            "modes": {
                "bios": {"passed": False, "timed_out": True, "timeout_seconds": 180,
                         "screenshot": f"{run}/bios/screen.ppm"},
                "uefi": {"passed": True},
            },
        })
        message = f"failed on teardown with &quot;vendroid.firmware_validation.FirmwareBootError: {error}&quot;"
        xml = _junit_xml(passed, errors={name: message}).replace('tests="6"', 'tests="7"')
        directory = self.make_dir()
        (directory / "junit.xml").write_text(xml, encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.check(directory)
        detail = str(caught.exception)
        # The Actions summary truncates long diagnostics.
        self.assertIn("boot-after-healthy-repair failed (BIOS timed out after 180s", detail[:280])
        self.assertIn("bios/screen.ppm", detail[:280])
        self.assertIn("Same image passed boot-after-install.", detail[:280])
        self.assertNotIn("UEFI", detail)
        self.assertLess(detail.index(error.report["report_path"]), detail.index("tests=7 does not match observed 6"))

    def test_keeps_original_failure_when_teardown_also_fails(self):
        # Pytest can emit separate testcases for a failure and its teardown,
        # then two errors in one testcase when setup and teardown both fail.
        first = f"test_large_sparse_drive_policy[{LARGE_DRIVE_BYTES}]"
        last = "test_mirror_check_starts_without_age_entry"
        xml = _junit_xml(
            {"test_ventoy_lifecycle_and_firmware": 1.0},
            failures={first: "socket hang up"},
            errors={first: "USB attach timed out", last: "setup lost ADB"},
        ).replace('errors="2"', 'errors="3"').replace(
            "</testcase></testsuite>", '<error message="teardown lost ADB"/></testcase></testsuite>',
        )
        directory = self.make_dir()
        (directory / "junit.xml").write_text(xml, encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.check(directory)
        detail = str(caught.exception)
        self.assertIn("socket hang up", detail[:280])
        for message in ("USB attach timed out", "setup lost ADB", "teardown lost ADB",
                        "Duplicate testcase", "Multiple outcome elements"):
            self.assertIn(message, detail)

    def test_rejects_missing_required_tests_on_both_controllers(self):
        for controller in ("uhci", "xhci"):
            required = set(COMMON_REQUIRED_TESTS)
            required |= XHCI_ONLY_TESTS if controller == "xhci" else UI_TESTS
            for missing in sorted(required):
                with self.subTest(controller=controller, missing=missing):
                    passed, skipped = _default_cases(controller)
                    del passed[missing]
                    directory = self.make_dir("preview", controller, passed=passed, skipped=skipped)
                    with self.assertRaises(ValueError) as caught:
                        self.check(directory, "preview", controller)
                    self.assertIn("missing required passing tests", str(caught.exception))
                    self.assertIn(missing, str(caught.exception))

    def test_rejects_unexpected_skips_skip_types_and_missing_expected_uhci_skips(self):
        # Skipping an xHCI-only storage test on xHCI fails closed.
        passed, _ = _default_cases("xhci")
        del passed["test_clear_ventoy_to_exfat_and_unallocated"]
        directory = self.make_dir(
            "preview", "xhci", passed=passed,
            skipped={"test_clear_ventoy_to_exfat_and_unallocated": "wrong bus env"},
        )
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "xhci")
        self.assertIn("missing required passing tests", str(caught.exception))

        # Skipping a UI test on UHCI fails closed.
        passed, skipped = _default_cases("uhci")
        ui_test = sorted(UI_TESTS)[0]
        del passed[ui_test]
        skipped[ui_test] = "accidental skip"
        directory = self.make_dir("preview", "uhci", passed=passed, skipped=skipped)
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "uhci")
        self.assertIn("missing required passing tests", str(caught.exception))

        # Skipping a newly added test fails closed.
        passed, skipped = _default_cases("xhci")
        skipped["test_new_feature_not_yet_wired"] = "skipped"
        directory = self.make_dir("preview", "xhci", passed=passed, skipped=skipped)
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "xhci")
        self.assertIn("unexpected skipped tests", str(caught.exception))
        self.assertIn("test_new_feature_not_yet_wired", str(caught.exception))

        # Omitting an expected xHCI-only skip on UHCI fails closed.
        passed, skipped = _default_cases("uhci")
        del skipped["test_card_reader_installs_only_on_selected_slot"]
        directory = self.make_dir("preview", "uhci", passed=passed, skipped=skipped)
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "uhci")
        self.assertIn("missing expected skips", str(caught.exception))

        # Both xfail and untyped <skipped> fail closed.
        for bad_type in ("pytest.xfail", None):
            with self.subTest(bad_type=bad_type):
                passed, skipped = _default_cases("uhci")
                directory = self.make_dir("preview", "uhci")
                (directory / "junit.xml").write_text(
                    _junit_xml(passed, skipped, skip_type=bad_type), encoding="utf-8"
                )
                with self.assertRaises(ValueError) as caught:
                    self.check(directory, "preview", "uhci")
                self.assertIn("Expected skip type 'pytest.skip'", str(caught.exception))

    def test_rejects_wrong_large_drive_parameter_and_duplicate_testcase_names(self):
        passed, _ = _default_cases("xhci")
        del passed[f"test_large_sparse_drive_policy[{LARGE_DRIVE_BYTES}]"]
        passed["test_large_sparse_drive_policy[1024]"] = 5.0
        directory = self.make_dir("preview", "xhci", passed=passed)
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "xhci")
        self.assertIn(f"test_large_sparse_drive_policy[{LARGE_DRIVE_BYTES}]", str(caught.exception))

        directory = self.make_dir("preview", "xhci")
        xml = _junit_xml(*_default_cases("xhci"))
        duplicate = (
            '<testcase classname="tests.test_qemu" '
            'name="test_mirror_check_starts_without_age_entry" time="1.000" />'
        )
        xml = xml.replace('tests="6"', 'tests="7"').replace("</testsuite>", duplicate + "</testsuite>")
        (directory / "junit.xml").write_text(xml, encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "xhci")
        self.assertIn("Duplicate testcase", str(caught.exception))

    def test_ui_controller_placement_is_configurable_and_invalid_controller_rejected(self):
        directory = self.make_dir("preview", "xhci")
        with self.assertRaises(ValueError) as caught:
            self.check(directory, "preview", "ehci")
        self.assertIn("Unsupported USB controller", str(caught.exception))

        # Moving UI tests to xHCI requires them on xHCI and makes them optional on UHCI.
        with mock.patch.object(ci_evidence, "UI_TEST_CONTROLLERS", frozenset({"xhci"})):
            with self.assertRaises(ValueError) as caught:
                self.check(directory, "preview", "xhci")
            self.assertIn("missing required passing tests", str(caught.exception))

            xhci_passed, _ = _default_cases("xhci")
            for ui_test in UI_TESTS:
                xhci_passed[ui_test] = 20.0
            xhci_dir = self.make_dir("preview", "xhci", passed=xhci_passed)
            self.assertEqual(xhci_passed, self.check(xhci_dir, "preview", "xhci"))

            uhci_passed, uhci_skipped = _default_cases("uhci")
            for ui_test in UI_TESTS:
                del uhci_passed[ui_test]
            uhci_dir = self.make_dir("preview", "uhci", passed=uhci_passed, skipped=uhci_skipped)
            self.assertEqual(uhci_passed, self.check(uhci_dir, "preview", "uhci"))


if __name__ == "__main__":
    unittest.main()
