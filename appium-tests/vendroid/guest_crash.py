"""Recognize the Bliss graphics crash seen during the large-drive rescan in run 52623007692."""

import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

TEST_NAME = re.compile(r"test_[a-z0-9_]+(?:\[\d+\])?")
LIFECYCLE = "test_ventoy_lifecycle_and_firmware"
DISCONNECT = ("WebDriverException: Message: Could not proxy command to the remote server. "
              "Original error: socket hang up")


def note_disconnect(logs: Path, case: str):
    """Bound the log at the failed call, before screenshots, teardown and later cases."""
    if TEST_NAME.fullmatch(case) and case != LIFECYCLE:
        size = (logs / f"{case}.log").stat().st_size
        (logs / "disconnect.txt").write_text(f"{case}\n{size}\n", encoding="utf-8")


def _transport_error(message: str, same_test: bool) -> bool:
    if same_test and message.startswith('failed on teardown with "TimeoutError: Android did not announce '
                                        'the new QEMU USB drive in '):
        return True
    if not re.match(r'failed on (setup|teardown) with "selenium.common.exceptions.WebDriverException: '
                    r'Message: Error executing adbExec\.', message):
        return False
    if "adb: device offline" in message:
        return True
    if message.startswith("failed on teardown"):
        return "settings delete global hidden_api_policy" in message and "timed out after" in message
    # Without a per-case blank-stick restore, the next setup can reach adbd
    # while Android services are dying, before the transport reports offline.
    return "pm clear io.github.xntso.vendroid" in message and any(reason in message for reason in (
        "timed out after", "error: closed", "device not found", "device 'localhost:5556' not found",
        "Can't find service: package",
    ))


def verify_guest_crash(root: Path):
    """Require the original evidence again at the gate. An ADB timeout alone never qualifies."""
    logs = root / "logcat"
    case, offset = (logs / "disconnect.txt").read_text(encoding="utf-8").splitlines()
    if not TEST_NAME.fullmatch(case) or case == LIFECYCLE:
        raise ValueError("Unexpected test for a Bliss rescan failure")
    suite, = ET.parse(root / "junit.xml").getroot().findall("testsuite")
    failures = suite.findall(".//failure")
    errors = suite.findall(".//error")
    if (len(failures) != 1 or suite.get("failures") != "1" or suite.get("skipped") != "0"
            or suite.get("errors") != str(len(errors)) or suite.findall(".//skipped")
            or len(errors) != len(suite.findall("testcase/error"))):
        raise ValueError("Expected one lost connection and consistent test errors")
    message = failures[0].get("message", "")
    function = re.escape(case.partition("[")[0])
    frame = rf"^  tests/test_qemu\.py:\d+ in {function}\n +restart_and_scan\(driver(?:, drive)?\)$"
    if not message.startswith(DISCONNECT) or not re.search(frame, message, re.MULTILINE):
        raise ValueError("Failure did not occur during the post-write rescan")
    lifecycle_complete = seen = lost_setup = False
    for test in suite.findall("testcase"):
        if test.get("classname") != "tests.test_qemu":
            raise ValueError("Unexpected suite for a Bliss guest replacement")
        if test.get("name") == LIFECYCLE and not seen:
            lifecycle_complete = test.find("failure") is None and test.find("error") is None
        same = test.get("name") == case
        if test.find("failure") is not None:
            seen = same and lifecycle_complete
        for error in test.findall("error"):
            detail = error.get("message", "")
            if not seen or not _transport_error(detail, same):
                raise ValueError("Unexpected test or cleanup failure")
            if not same and detail.startswith("failed on setup"):
                lost_setup = True
    if not seen or not lost_setup:
        raise ValueError("Expected a successful lifecycle, a lost rescan and subsequent ADB setup failure")

    raw = (logs / f"{case}.log").read_bytes()
    if not 0 < int(offset) <= len(raw):
        raise ValueError("Invalid guest log boundary")
    before = raw[:int(offset)].decode("utf-8", errors="replace")
    # The signal must precede the failed call. adb can still be flushing the
    # native backtrace when Appium reports the closed socket.
    signal = re.search(r"F libc\s*: Fatal signal 11 \(SIGSEGV\).* \(ImageManager\), pid (\d+) \(surfaceflinger\)",
                       before)
    if not signal:
        raise ValueError("No SurfaceFlinger crash before the disconnect")
    after_signal = raw.decode("utf-8", errors="replace")[signal.end():]
    trace = [r"F DEBUG\s*: Cmdline: /system/bin/surfaceflinger\r?$",
             rf"F DEBUG\s*: pid: {signal[1]}, tid: \d+, name: ImageManager\s+>>> /system/bin/surfaceflinger <<<",
             r"F DEBUG\s*:\s+#00 pc \w+ +/system/vendor/lib64/dri/libgallium_dri\.so",
             r"F DEBUG\s*:\s+#\d+ pc \w+ +/system/vendor/lib64/egl/libEGL_mesa\.so",
             r"F DEBUG\s*:.* /system/bin/surfaceflinger \(android::renderengine::gl::GLImage::setNativeWindowBuffer",
             r"ComposerService remote \(surfaceflinger\) died"]
    if not all(re.search(pattern, after_signal, re.MULTILINE) for pattern in trace):
        raise ValueError("Missing Bliss SurfaceFlinger/Mesa crash details")
    app_fault = re.compile(r"(?:ANR in |AndroidRuntime: Process: |Cmdline: |>>> )"
                           r"io\.(?:github\.xntso\.vendroid|appium\.)")
    for path in logs.glob("test_*.log"):
        if ".app." in path.name:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if app_fault.search(text) or text.count("Fatal signal ") != int(path.name == f"{case}.log"):
            raise ValueError("Another crash or app failure was recorded")
    evidence = root / "validation"
    lifecycle = json.loads((evidence / "lifecycle.json").read_bytes())
    secure = json.loads((evidence / "secure-boot.json").read_bytes())
    if (secure.get("passed") is not True or lifecycle.get("passed") is not True or not lifecycle.get("checkpoints")
            or any(item.get("passed") is not True for item in lifecycle["checkpoints"])):
        raise ValueError("Incomplete lifecycle or firmware checks")
    if case == "test_card_reader_installs_only_on_selected_slot":
        reader = json.loads((evidence / "card-reader.json").read_bytes())
        if not reader.get("installed") or reader.get("selected_lun") != 2:
            raise ValueError("Missing detached card installation checks")
        for lun in ("1", "2", "3"):
            card = reader["cards"][lun]
            if (card["before_sha256"] != card["after_sha256"]) != (lun == "2"):
                raise ValueError("Unexpected card change before a guest replacement")
    if case == "test_secure_boot_toggle_detection_and_preservation":
        policy = json.loads((evidence / "secure-boot-policy.json").read_bytes())
        if policy["boot"].get("passed") is not True or policy["vtoyefi"].get("state") != "disabled":
            raise ValueError("Missing Secure Boot checks before the rescan")
    for path in evidence.rglob("*.json"):
        data = json.loads(path.read_bytes())
        if isinstance(data, dict) and data.get("passed", True) is not True:
            raise ValueError("Failed firmware or storage evidence")


def archive_guest(root: Path):
    verify_guest_crash(root)
    # Retain the failed attempt without allowing any of its results into the new one.
    archive = root / "guest-crash"
    archive.mkdir()
    for item in list(root.iterdir()):
        if item.name not in {archive.name, "cpu.txt", "run-id.txt", "bliss-preparation.log"}:
            item.rename(archive / item.name)
    (root / "guest-replacement.txt").write_text(f"{archive.name}\n", encoding="utf-8")
    print("::warning::Bliss SurfaceFlinger crashed in Mesa. Replacing the guest and its disks once.")


if __name__ == "__main__":
    archive_guest(Path(sys.argv[1]))
