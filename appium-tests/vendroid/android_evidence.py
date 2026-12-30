"""Verify archived Android reports before accepting the USB results."""

import hashlib
import json
import math
from pathlib import Path
import re
from typing import NamedTuple
import xml.etree.ElementTree as ET

from vendroid.ci_evidence import check_commit_file


VARIANTS = {"stable": "optimized", "preview": "preview", "gpt-candidate": "gptCandidate"}
SOURCE_LOCK = Path(__file__).resolve().parents[2] / "scripts/native/source-lock.json"


class UnitTestResults(NamedTuple):
    count: int
    slowest: list[tuple[float, str]]


def check_unit_tests(directory: Path) -> UnitTestResults:
    """Require every archived suite, including those with no failing test cases."""
    reports = list(directory.glob("TEST-*.xml"))
    index = (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    actual = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}" for path in reports]
    if not reports or sorted(index) != sorted(actual):
        raise ValueError("Missing or changed Gradle test results")
    total = 0
    timings = []
    for path in reports:
        suite = ET.parse(path).getroot()
        cases = suite.findall("testcase")
        if (suite.tag != "testsuite" or not cases or suite.get("tests") != str(len(cases))
                or any(suite.get(attr) != "0" for attr in ("errors", "failures", "skipped"))
                or any(suite.find(f".//{tag}") is not None for tag in ("error", "failure", "skipped"))
                or any(not case.get("name") or not case.get("classname") for case in cases)):
            raise ValueError(f"Failed, skipped or incomplete unit tests in {path.name}")
        total += len(cases)
        for case in cases:
            # Timing is optional. Missing or malformed times cannot change a test result.
            try:
                seconds = float(case.get("time", ""))
            except ValueError:
                continue
            if math.isfinite(seconds) and seconds >= 0:
                owner = case.get("classname").rsplit(".", 1)[-1]
                timings.append((seconds, f"{owner}.{case.get('name')}"))
    return UnitTestResults(total, sorted(timings, reverse=True)[:5])


def check_lint(path: Path) -> int:
    root = ET.parse(path).getroot()
    if root.tag != "issues" or not root.get("by", "").startswith("lint "):
        raise ValueError("Missing Android lint report")
    for issue in root:
        if issue.tag != "issue" or issue.get("severity") not in {"Warning", "Information", "Hint"}:
            raise ValueError(f"Invalid or blocking lint result for {issue.get('id')}")
    return sum(issue.get("severity") == "Warning" for issue in root)


def check_apk_reports(reports: Path, variant: str, *, commit: str, ventoy_version: str) -> str:
    """Return the verified APK hash to compare with both installations."""
    native = reports / "native"
    check_commit_file(native / "commit.txt", commit)
    lock = SOURCE_LOCK.read_bytes()
    provenance = json.loads((native / "provenance.json").read_bytes())
    if (provenance["source_lock"] != json.loads(lock)
            or provenance["source_lock_sha256"] != hashlib.sha256(lock).hexdigest()):
        raise ValueError("Unexpected native source lock")
    expected = {f"me.jahnen.libaums:{name}:{spec['version']}"
                for name, spec in provenance["source_lock"]["artifacts"].items()}
    if not expected or {item["coordinates"] for item in provenance["artifacts"]} != expected:
        raise ValueError("Incomplete rebuilt native inputs")
    alignment = json.loads((native / f"{variant}.json").read_bytes())
    licenses = json.loads((reports / "licenses" / f"{variant}.json").read_bytes())
    if (alignment["artifact_type"] != "apk" or alignment["native_16kb_passed"] is not True
            or not alignment["libraries"] or alignment["foreign_binaries"] != []):
        raise ValueError("Incomplete APK native library verification")
    if (licenses["artifact_type"] != "apk" or licenses["ventoy_licenses_passed"] is not True
            or licenses["notices_passed"] is not True or licenses["ventoy_version"] != ventoy_version):
        raise ValueError("Incomplete APK licensing or notices verification")
    digest = alignment["sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or digest != licenses["sha256"]:
        raise ValueError("Native and license reports must identify the same APK")
    return digest
