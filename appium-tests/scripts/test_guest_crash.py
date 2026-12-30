"""Replay the lost Bliss guest from Actions run 52623007692 without a device."""

import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from vendroid.guest_crash import archive_guest, note_disconnect, verify_guest_crash


CASE = "test_large_sparse_drive_policy[3298534883328]"
TRACE = """12-29 22:09:51.990   837   965 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0xffffffffffffffe0 in tid 965 (ImageManager), pid 837 (surfaceflinger)
12-29 22:09:52.148  5846  5846 F DEBUG   : Cmdline: /system/bin/surfaceflinger
12-29 22:09:52.148  5846  5846 F DEBUG   : pid: 837, tid: 965, name: ImageManager  >>> /system/bin/surfaceflinger <<<
12-29 22:09:52.148  5846  5846 F DEBUG   : signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0xffffffffffffffe0
12-29 22:09:52.148  5846  5846 F DEBUG   :       #00 pc 000000000135dc60  /system/vendor/lib64/dri/libgallium_dri.so
12-29 22:09:52.148  5846  5846 F DEBUG   :       #05 pc 0000000000033908  /system/vendor/lib64/egl/libEGL_mesa.so
12-29 22:09:52.148  5846  5846 F DEBUG   :       #11 pc 000000000064e8e7  /system/bin/surfaceflinger (android::renderengine::gl::GLImage::setNativeWindowBuffer
12-29 22:09:52.199  5798  5834 W SurfaceComposerClient: ComposerService remote (surfaceflinger) died
"""
DISCONNECT = ("WebDriverException: Message: Could not proxy command to the remote server. "
              "Original error: socket hang up\n  tests/test_qemu.py:418 in test_large_sparse_drive_policy"
              "\n      restart_and_scan(driver)")
OFFLINE = ('failed on setup with "selenium.common.exceptions.WebDriverException: Message: Error executing '
           'adbExec. Original error: pm clear; Command output: adb: device offline"')


def lost_guest(root, case=CASE):
    logs = root / "logcat"
    logs.mkdir(exist_ok=True)
    (logs / f"{case}.log").write_text(TRACE)
    note_disconnect(logs, case)
    evidence = root / "validation"
    evidence.mkdir(exist_ok=True)
    (evidence / "lifecycle.json").write_text('{"passed": true, "checkpoints": [{"passed": true}]}')
    (evidence / "secure-boot.json").write_text('{"passed": true}')
    document = ET.Element("testsuites")
    suite = ET.SubElement(document, "testsuite", tests="4", failures="1", errors="3", skipped="0")

    def testcase(name):
        return ET.SubElement(suite, "testcase", name=name, classname="tests.test_qemu")

    testcase("test_ventoy_lifecycle_and_firmware")
    message = DISCONNECT.replace("test_large_sparse_drive_policy", case.partition("[")[0])
    ET.SubElement(testcase(case), "failure", message=message)
    ET.SubElement(testcase(case), "error",
                  message='failed on teardown with "TimeoutError: Android did not announce the new QEMU USB drive in log"')
    last = testcase("test_mirror_check_starts_without_age_entry")
    ET.SubElement(last, "error", message=OFFLINE)
    ET.SubElement(last, "error", message='failed on teardown with "selenium.common.exceptions.WebDriverException: '
                  'Message: Error executing adbExec. Original error: settings delete global hidden_api_policy '
                  'timed out after 20000ms"')
    ET.ElementTree(document).write(root / "junit.xml")


class GuestCrashTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        lost_guest(self.root)
        self.log = self.root / "logcat" / f"{CASE}.log"

    def test_preserves_the_crashed_guest_but_separates_all_test_results(self):
        (self.root / "cpu.txt").write_text("CPU")
        (self.root / "run-id.txt").write_text("run")
        (self.root / "package.txt").write_text("first guest")
        archive_guest(self.root)
        verify_guest_crash(self.root / "guest-crash")
        self.assertEqual({p.name for p in self.root.iterdir()},
                         {"cpu.txt", "run-id.txt", "guest-crash", "guest-replacement.txt"})
        self.assertEqual((self.root / "guest-crash/package.txt").read_text(), "first guest")
        lost_guest(self.root)
        with self.assertRaises(FileExistsError):
            archive_guest(self.root)

    def test_a_late_or_different_native_failure_cannot_authorize_recovery(self):
        for wrong in ("surfaceflinger", "libgallium_dri", "libEGL_mesa", "ImageManager",
                      "GLImage::setNativeWindowBuffer", "SIGSEGV", "ComposerService remote"):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.log.write_text(TRACE.replace(wrong, "_" * len(wrong)))
                verify_guest_crash(self.root)
        self.log.write_text(" " * len(TRACE) + TRACE)
        with self.assertRaises(ValueError):
            verify_guest_crash(self.root)

    def test_delayed_backtrace_must_match_the_earlier_fatal_signal(self):
        self.log.write_text(TRACE.splitlines()[0] + "\n")
        note_disconnect(self.root / "logcat", CASE)
        self.log.write_bytes(TRACE.replace("\n", "\r\n").encode())
        verify_guest_crash(self.root)
        self.log.write_text(TRACE.replace("pid: 837", "pid: 123"))
        with self.assertRaises(ValueError):
            verify_guest_crash(self.root)

    def test_recognizes_the_rescan_that_reattaches_its_own_drive(self):
        path = self.root / "junit.xml"
        path.write_text(path.read_text().replace("restart_and_scan(driver)", "restart_and_scan(driver, drive)"))
        verify_guest_crash(self.root)

    def test_an_interrupted_card_rescan_still_requires_only_the_selected_card_to_change(self):
        self.log.unlink()
        lost_guest(self.root, "test_card_reader_installs_only_on_selected_slot")
        path = self.root / "validation/card-reader.json"
        cards = {lun: {"before_sha256": lun * 64, "after_sha256": ("4" if lun == "2" else lun) * 64}
                 for lun in ("1", "2", "3")}
        reader = {"cards": cards, "installed": {"style": "gpt"}, "selected_lun": 2}
        path.write_text(json.dumps(reader))
        verify_guest_crash(self.root)
        for lun in cards:
            with self.subTest(lun=lun), self.assertRaises(ValueError):
                bad = json.loads(json.dumps(reader))
                bad["cards"][lun]["after_sha256"] = ("2" if lun == "2" else "f") * 64
                path.write_text(json.dumps(bad))
                verify_guest_crash(self.root)
        reader.pop("installed")
        path.write_text(json.dumps(reader))
        with self.assertRaises(ValueError):
            verify_guest_crash(self.root)

    def test_an_interrupted_policy_rescan_requires_successful_disabled_secure_boot_checks(self):
        self.log.unlink()
        lost_guest(self.root, "test_secure_boot_toggle_detection_and_preservation")
        path = self.root / "validation/secure-boot-policy.json"
        policy = {"boot": {"passed": True}, "vtoyefi": {"state": "disabled"}}
        path.write_text(json.dumps(policy))
        verify_guest_crash(self.root)
        policy["boot"]["passed"] = False
        path.write_text(json.dumps(policy))
        with self.assertRaises(ValueError):
            verify_guest_crash(self.root)

    def test_vendroid_crash_anr_or_other_native_fault_vetoes_recovery(self):
        for other in ("E AndroidRuntime: Process: io.github.xntso.vendroid, PID: 33",
                      "E ActivityManager: ANR in io.appium.uiautomator2.server",
                      "E AndroidRuntime: Process: io.appium.settings, PID: 34",
                      "ANR in io.github.xntso.vendroid", "F libc    : Fatal signal 6 (SIGABRT)"):
            with self.subTest(other=other), self.assertRaises(ValueError):
                (self.root / "logcat/test_other.log").write_text(other)
                verify_guest_crash(self.root)

    def test_only_the_recorded_transport_failure_and_its_cleanup_errors_qualify(self):
        path = self.root / "junit.xml"
        original = path.read_text()
        for before, after in (("socket hang up", "TimeoutException"), ("adb: device offline", "disk corrupt"),
                              ("restart_and_scan", "write_image"), ("TimeoutError", "AssertionError"),
                              ('failures="1"', 'failures="2"'), ("hidden_api_policy", "write_image"),
                              ("test_ventoy_lifecycle_and_firmware", "unrelated_test"),
                              ("tests.test_qemu", "tests.test_languages")):
            with self.subTest(before=before), self.assertRaises(ValueError):
                path.write_text(original.replace(before, after))
                verify_guest_crash(self.root)

    def test_only_transport_loss_during_a_later_app_reset_can_replace_an_offline_reply(self):
        path = self.root / "junit.xml"
        original = path.read_text()
        reset = "pm clear io.github.xntso.vendroid"
        for detail in ("timed out after 20000ms", "error: closed", "device not found",
                       "adb: device 'localhost:5556' not found", "Can't find service: package"):
            with self.subTest(detail=detail):
                path.write_text(original.replace("pm clear; Command output: adb: device offline", f"{reset} {detail}"))
                verify_guest_crash(self.root)
        for command in ("write image timed out after 20000ms", f"{reset} permission denied",
                        f"{reset} adb: device 'another-device' not found"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                path.write_text(original.replace("pm clear; Command output: adb: device offline", command))
                verify_guest_crash(self.root)
        path.write_text(original.replace("failed on setup", "failed on teardown"))
        with self.assertRaises(ValueError):
            verify_guest_crash(self.root)

    def test_failed_firmware_or_storage_does_not_get_a_retry(self):
        (self.root / "validation/secure-boot.json").write_text('{"passed": false}')
        with self.assertRaises(ValueError):
            archive_guest(self.root)
        self.assertTrue(self.log.exists())
        (self.root / "validation/secure-boot.json").unlink()
        with self.assertRaises(OSError):
            archive_guest(self.root)
        (self.root / "validation/secure-boot.json").write_text('{"passed": true}')
        (self.root / "validation/lifecycle.json").write_text('{"passed": true, "checkpoints": [{"passed": false}]}')
        with self.assertRaises(ValueError):
            archive_guest(self.root)
