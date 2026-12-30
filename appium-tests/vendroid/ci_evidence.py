"""Fail-closed identity and JUnit evidence verification for QEMU validation runs."""

from __future__ import annotations

import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from vendroid.guest_crash import verify_guest_crash
from vendroid.validation_profiles import LARGE_DRIVE_BYTES, ValidationProfile


SUPPORTED_CONTROLLERS: frozenset[str] = frozenset({"uhci", "xhci"})

COMMON_REQUIRED_TESTS: frozenset[str] = frozenset({
    "test_ventoy_lifecycle_and_firmware",
    "test_mirror_check_starts_without_age_entry",
})
XHCI_ONLY_TESTS: frozenset[str] = frozenset({
    f"test_large_sparse_drive_policy[{LARGE_DRIVE_BYTES}]",
    "test_card_reader_installs_only_on_selected_slot",
    "test_clear_ventoy_to_exfat_and_unallocated",
    "test_secure_boot_toggle_detection_and_preservation",
})
UI_TESTS: frozenset[str] = frozenset({
    "test_language_choice_persists_and_arabic_mirrors_the_actual_home_ui",
    "test_home_identity_and_privacy_policy_action",
})
# Controller(s) where USB-independent UI tests must pass per channel.
UI_TEST_CONTROLLERS: frozenset[str] = frozenset({"uhci"})

_SHA1_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_CODE_RE = re.compile(r"[1-9][0-9]*")
_SHA256_LINE_RE = re.compile(r"([0-9a-f]{64}) [ *](.+)")
_PACKAGE_HEADER_RE = re.compile(r"^\s+Package \[([^\]]+)\](?:\s+\([^)]+\))?:\s*$")
_VERSION_CODE_LINE_RE = re.compile(r"^\s+versionCode=(\d+)(?:\s|$)")
_VERSION_NAME_LINE_RE = re.compile(r"^\s+versionName=(\S.*)$")
_USER0_LINE_RE = re.compile(r"^\s+User 0:")
_SUITE_COUNT_ATTRS = ("tests", "errors", "failures", "skipped")
_OUTCOME_ATTRS: dict[str, str] = {
    "failure": "failures",
    "error": "errors",
    "skipped": "skipped",
}
_ALLOWED_TESTCASE_CHILDREN = frozenset({*_OUTCOME_ATTRS, "system-out", "system-err", "properties"})
_THREADTIME = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+\d+\s+\d+\s+")
_PROCESS_FAULT = re.compile(
    r"(?:(E\s+ActivityManager\s*:\s*ANR in)|E\s+AndroidRuntime\s*:\s*Process:|"
    r"F\s+DEBUG\s*:\s*(?:Cmdline:|pid:.*?>>>))\s+([\w.]+)(?=[\s,:]|$)"
)


def expected_junit_policy(
    controller: str,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Return (required_passed, required_skipped, allowed_skipped) for one controller."""
    if controller not in SUPPORTED_CONTROLLERS:
        raise ValueError(f"Unsupported USB controller: {controller!r}")
    required_passed = set(COMMON_REQUIRED_TESTS)
    if controller == "xhci":
        required_passed |= XHCI_ONLY_TESTS
    if controller in UI_TEST_CONTROLLERS:
        required_passed |= UI_TESTS
    required_skipped = XHCI_ONLY_TESTS if controller == "uhci" else frozenset()
    optional_skipped = UI_TESTS if controller not in UI_TEST_CONTROLLERS else frozenset()
    return (
        frozenset(required_passed),
        required_skipped,
        required_skipped | optional_skipped,
    )


def check_commit_file(path: Path, expected_commit: str) -> str:
    """Verify commit.txt contains one 40-hex commit matching expected_commit."""
    if not isinstance(expected_commit, str) or not _SHA1_RE.fullmatch(expected_commit):
        raise ValueError(f"Invalid expected commit SHA: {expected_commit!r}")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) != 1 or not _SHA1_RE.fullmatch(lines[0]):
        raise ValueError(f"{path.name} must contain exactly one 40-hex commit SHA")
    if lines[0] != expected_commit:
        raise ValueError(f"{path.name} mismatch: expected {expected_commit}, got {lines[0]}")
    return lines[0]


def check_apk_sha256_file(path: Path, expected_sha256: str) -> str:
    """Verify apk.sha256 contains exactly one sha256sum line matching expected_sha256."""
    if not isinstance(expected_sha256, str) or not _SHA256_RE.fullmatch(expected_sha256):
        raise ValueError(f"Invalid expected APK SHA-256: {expected_sha256!r}")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) != 1:
        raise ValueError(f"{path.name} must contain exactly 1 SHA-256 line, got {len(lines)}")
    match = _SHA256_LINE_RE.fullmatch(lines[0])
    if match is None:
        raise ValueError(f"Malformed {path.name} line: {lines[0]!r}")
    digest, apk_path = match.group(1), match.group(2)
    if apk_path.strip() != apk_path or not apk_path.endswith(".apk"):
        raise ValueError(f"{path.name} must hash an .apk path, got {apk_path!r}")
    if digest != expected_sha256:
        raise ValueError(f"{path.name} mismatch: expected {expected_sha256}, got {digest}")
    return digest


def check_package_dump(
    path: Path,
    *,
    expected_package: str,
    expected_version_name: str,
    expected_version_code: str,
) -> None:
    """Verify dumpsys package output matches the expected installed package and version."""
    if not expected_package or expected_package.strip() != expected_package:
        raise ValueError(f"Invalid expected package name: {expected_package!r}")
    if not expected_version_name or expected_version_name.strip() != expected_version_name:
        raise ValueError(f"Invalid expected versionName: {expected_version_name!r}")
    if not isinstance(expected_version_code, str) or not _VERSION_CODE_RE.fullmatch(expected_version_code):
        raise ValueError(f"Invalid expected versionCode: {expected_version_code!r}")

    lines = path.read_text(encoding="utf-8").splitlines()
    in_packages = False
    packages_sections = 0
    packages: list[str] = []
    version_codes: list[str] = []
    version_names: list[str] = []
    user0_entries: list[str] = []

    for line in lines:
        if line and not line[0].isspace():
            if line.rstrip() == "Packages:":
                packages_sections += 1
                in_packages = True
            else:
                in_packages = False
            continue
        if not in_packages:
            continue
        header = _PACKAGE_HEADER_RE.match(line)
        if header is not None:
            packages.append(header.group(1))
            continue
        if not packages:
            continue
        code_match = _VERSION_CODE_LINE_RE.match(line)
        if code_match is not None:
            version_codes.append(code_match.group(1))
            continue
        name_match = _VERSION_NAME_LINE_RE.match(line)
        if name_match is not None:
            version_names.append(name_match.group(1).rstrip())
            continue
        if _USER0_LINE_RE.match(line):
            user0_entries.append(line.strip())

    if packages_sections != 1:
        raise ValueError(f"{path.name} must contain exactly one Packages section, found {packages_sections}")
    if len(packages) != 1:
        raise ValueError(f"{path.name} must contain exactly one Package block, found {len(packages)}")
    if packages[0] != expected_package:
        raise ValueError(f"{path.name} package mismatch: expected {expected_package}, got {packages[0]}")
    if len(version_codes) != 1:
        raise ValueError(f"{path.name} must contain exactly one versionCode entry, found {len(version_codes)}")
    if version_codes[0] != expected_version_code:
        raise ValueError(
            f"{path.name} versionCode mismatch: expected {expected_version_code}, got {version_codes[0]}"
        )
    if len(version_names) != 1:
        raise ValueError(f"{path.name} must contain exactly one versionName entry, found {len(version_names)}")
    if version_names[0] != expected_version_name:
        raise ValueError(
            f"{path.name} versionName mismatch: expected {expected_version_name}, got {version_names[0]}"
        )
    if len(user0_entries) != 1:
        raise ValueError(
            f"{path.name} must contain exactly one User 0 entry in Packages, found {len(user0_entries)}"
        )
    if "installed=true" not in user0_entries[0].split():
        raise ValueError(f"{path.name} does not report User 0 installed=true: {user0_entries[0]!r}")


def _parse_non_negative_int(element: ET.Element, attr: str, label: str) -> int:
    raw = element.get(attr)
    if raw is None or not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"Malformed {label} attribute {attr!r}: {raw!r}")
    return int(raw)


def _parse_duration(element: ET.Element, label: str) -> float:
    raw = element.get("time")
    if raw is None:
        raise ValueError(f"Missing time attribute on {label}")
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"Invalid time attribute on {label}: {raw!r}") from error
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"Invalid non-finite or negative time on {label}: {raw!r}")
    return value


def check_junit_report(path: Path, controller: str) -> dict[str, float]:
    """Parse junit.xml, enforce required passes and allowed skips, return passed timings."""
    required_passed, required_skipped, allowed_skipped = expected_junit_policy(controller)
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"{path.name} is empty")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ValueError(f"Malformed {path.name}: {error}") from error

    if root.tag == "testsuites":
        suites = list(root)
        if not suites or any(child.tag != "testsuite" for child in suites):
            raise ValueError(f"{path.name} <testsuites> must contain one or more <testsuite> elements")
    elif root.tag == "testsuite":
        suites = [root]
    else:
        raise ValueError(f"Unexpected root element <{root.tag}> in {path.name}")

    passed: dict[str, float] = {}
    skipped: set[str] = set()
    failed: list[str] = []
    problems: list[str] = []
    seen: set[str] = set()

    for suite in suites:
        declared = {attr: _parse_non_negative_int(suite, attr, "<testsuite>") for attr in _SUITE_COUNT_ATTRS}
        if suite.get("time") is not None:
            _parse_duration(suite, "<testsuite>")
        if declared["tests"] == 0:
            raise ValueError(f"{path.name} <testsuite> recorded 0 tests")

        observed = dict.fromkeys(_SUITE_COUNT_ATTRS, 0)
        for child in suite:
            if child.tag in ("properties", "system-out", "system-err"):
                continue
            if child.tag != "testcase":
                raise ValueError(f"Unexpected element <{child.tag}> inside <testsuite> in {path.name}")
            observed["tests"] += 1
            name = child.get("name")
            classname = child.get("classname")
            if not name or name.strip() != name:
                raise ValueError(f"Missing or blank testcase name in {path.name}")
            if not classname or classname.strip() != classname:
                raise ValueError(f"Missing or blank testcase classname for {name!r} in {path.name}")
            if name in seen:
                problems.append(f"Duplicate testcase {name!r}")
            seen.add(name)
            duration = _parse_duration(child, f"testcase {name!r}")

            outcome_tags: list[ET.Element] = []
            for grand in child:
                if grand.tag not in _ALLOWED_TESTCASE_CHILDREN:
                    raise ValueError(f"Unexpected element <{grand.tag}> in testcase {name!r}")
                if grand.tag in _OUTCOME_ATTRS:
                    outcome_tags.append(grand)
            if len(outcome_tags) > 1:
                problems.append(f"Multiple outcome elements in testcase {name!r}")

            if not outcome_tags:
                passed[name] = duration
            for outcome in outcome_tags:
                observed[_OUTCOME_ATTRS[outcome.tag]] += 1
                if outcome.tag == "skipped":
                    skip_type = outcome.get("type")
                    if skip_type != "pytest.skip":
                        problems.append(f"Expected skip type 'pytest.skip' for testcase {name!r}, got {skip_type!r}")
                    skipped.add(name)
                else:
                    detail = outcome.get("message") or outcome.tag
                    failed.append(f"{name} ({outcome.tag}: {detail})")

        for attr in _SUITE_COUNT_ATTRS:
            if observed[attr] != declared[attr]:
                problems.append(f"<testsuite> {attr}={declared[attr]} does not match observed {observed[attr]}")

    # Pytest can count a teardown error separately from its testcase. Keep the
    # actual error first so the short Actions summary still identifies it.
    if failed:
        problems.insert(0, f"has failing tests: {', '.join(failed)}")
    if problems:
        raise ValueError(f"{path.name} " + ". ".join(problems))
    missing_passed = sorted(required_passed - passed.keys())
    if missing_passed:
        raise ValueError(f"{path.name} missing required passing tests for {controller}: {', '.join(missing_passed)}")
    missing_skips = sorted(required_skipped - skipped)
    if missing_skips:
        raise ValueError(f"{path.name} missing expected skips for {controller}: {', '.join(missing_skips)}")
    unexpected_skips = sorted(skipped - allowed_skipped)
    if unexpected_skips:
        raise ValueError(f"{path.name} has unexpected skipped tests for {controller}: {', '.join(unexpected_skips)}")
    return passed


def check_guest_logs(directory: Path, profile: ValidationProfile, controller: str) -> dict[str, int]:
    """Check required cases' raw logcat even when Android removed an alert before Appium saw it."""
    counts = {"com.android.launcher3": 0, "com.android.systemui": 0, "buffer_timeouts": 0}
    # Derive file names from the trusted test policy, never from downloaded XML.
    required, _, _ = expected_junit_policy(controller)
    for name in sorted(required):
        path = directory / "logcat" / f"{name}.log"
        saw_app = False
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                header = _THREADTIME.match(line)
                if not header:
                    continue
                saw_app |= profile.package in line
                if line.startswith("W OpenGLRenderer: dequeueBuffer failed, error = -110;", header.end()):
                    counts["buffer_timeouts"] += 1
                fault = _PROCESS_FAULT.match(line, header.end())
                if not fault:
                    continue
                anr, process = fault.groups()
                if process == profile.package or process == "io.appium" or process.startswith("io.appium."):
                    event = "ANR" if anr else "crash"
                    raise ValueError(f"{process} {event} in {path.name} at {line[:18]}")
                if anr and process in ("com.android.launcher3", "com.android.systemui"):
                    counts[process] += 1
        if not saw_app:
            raise ValueError(f"No {profile.package} activity in raw logcat {path.name}")
    return counts


def check_vm_evidence(
    directory: Path,
    profile: ValidationProfile,
    controller: str,
    *,
    commit: str,
    base_version: str,
    version_code: str,
    apk_sha256: str,
) -> dict[str, float]:
    """Validate one downloaded qemu-diagnostics-* directory and return passed test durations."""
    if not isinstance(base_version, str) or not base_version or base_version.strip() != base_version:
        raise ValueError(f"Invalid base_version: {base_version!r}")
    expected_junit_policy(controller)
    root = Path(directory)
    previous = root / "guest-crash"
    marker = root / "guest-replacement.txt"
    if previous.exists() or marker.exists():
        if not previous.is_dir() or not marker.is_file() or marker.read_text().strip() != previous.name:
            raise ValueError("Missing replacement marker or original guest diagnostics")
        if controller != "xhci":
            raise ValueError("Unexpected replacement outside xHCI")
        check_commit_file(previous / "commit.txt", commit)
        check_apk_sha256_file(previous / "apk.sha256", apk_sha256)
        verify_guest_crash(previous)
    check_commit_file(root / "commit.txt", commit)
    check_apk_sha256_file(root / "apk.sha256", apk_sha256)
    check_package_dump(
        root / "package.txt",
        expected_package=profile.package,
        expected_version_name=profile.version(base_version),
        expected_version_code=version_code,
    )
    return check_junit_report(root / "junit.xml", controller)
