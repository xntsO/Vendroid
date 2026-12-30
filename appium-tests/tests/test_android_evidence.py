"""Exercise Android report validation without a device or a Gradle installation."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from vendroid.android_evidence import SOURCE_LOCK, check_apk_reports, check_lint, check_unit_tests


COMMIT = "a" * 40
APK = "b" * 64
SUITE = ('<testsuite tests="1" failures="0" errors="0" skipped="0">'
         '<testcase classname="Suite" name="test" /></testsuite>')


class AndroidEvidenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write_results(self, text):
        data = text.encode()
        name = "TEST-Suite.xml"
        (self.root / name).write_bytes(data)
        (self.root / "SHA256SUMS").write_text(f"{hashlib.sha256(data).hexdigest()}  {name}\n")

    def test_unit_tests_match_an_exact_inventory_and_all_pass(self):
        self.write_results(SUITE)
        self.assertEqual((1, []), check_unit_tests(self.root))
        self.write_results(SUITE.replace('name="test"', 'name="test2"'))
        (self.root / "TEST-Extra.xml").write_text(SUITE)
        with self.assertRaisesRegex(ValueError, "Missing or changed"):
            check_unit_tests(self.root)
        (self.root / "TEST-Extra.xml").unlink()
        (self.root / "TEST-Suite.xml").write_text(SUITE)
        with self.assertRaisesRegex(ValueError, "Missing or changed"):
            check_unit_tests(self.root)
        (self.root / "TEST-Suite.xml").unlink()
        (self.root / "SHA256SUMS").write_text("")
        with self.assertRaises(ValueError):
            check_unit_tests(self.root)

    def test_many_suites_are_checked_by_digest_and_name_regardless_of_inventory_order(self):
        # Shell glob order, filesystem enumeration and hash order are independent.
        data = [SUITE.replace('name="test"', f'name="test{i}"').encode() for i in range(3)]
        lines = []
        for i, (digest, payload) in enumerate(sorted(
                ((hashlib.sha256(payload).hexdigest(), payload) for payload in data), reverse=True)):
            name = f"TEST-Suite{i}.xml"
            (self.root / name).write_bytes(payload)
            lines.append(f"{digest}  {name}\n")
        manifest = self.root / "SHA256SUMS"
        for order in (lines, lines[::-1], lines[1:] + lines[:1]):
            manifest.write_text("".join(order))
            self.assertEqual(3, check_unit_tests(self.root).count)
        manifest.write_text("".join(lines + [lines[0]]))
        with self.assertRaisesRegex(ValueError, "Missing or changed"):
            check_unit_tests(self.root)

    def test_slowest_cases_use_numeric_times_and_keep_all_cases_in_the_total(self):
        times = ["2", "12.3", "0.05", "9", "8", "0", "1", "-1", "NaN", "inf", "bad"]
        cases = "".join(f'<testcase classname="pkg.Read" name="case{i}" time="{time}" />'
                        for i, time in enumerate(times))
        self.write_results(f'<testsuite tests="{len(times)}" failures="0" errors="0" skipped="0">'
                           f'{cases}</testsuite>')
        result = check_unit_tests(self.root)
        self.assertEqual(len(times), result.count)
        self.assertEqual([(12.3, "Read.case1"), (9, "Read.case3"), (8, "Read.case4"),
                          (2, "Read.case0"), (1, "Read.case6")], result.slowest)

    def test_rejects_incomplete_failed_or_skipped_suites(self):
        for text in ("<testsuite/>", "<broken", SUITE.replace('tests="1"', 'tests="0"'),
                     SUITE.replace('errors="0"', 'errors="1"'),
                     SUITE.replace('skipped="0"', 'skipped="1"'),
                     *(SUITE.replace(" />", f"><{tag}/></testcase>") for tag in ("failure", "error", "skipped"))):
            with self.subTest(text=text), self.assertRaises((ValueError, ET.ParseError)):
                self.write_results(text)
                check_unit_tests(self.root)

    def test_lint_accepts_only_legitimate_nonblocking_issues(self):
        path = self.root / "lint-results-fossDebug.xml"
        ok = '<issues by="lint 9"><issue severity="Warning"/><issue severity="Hint"/></issues>'
        path.write_text(ok)
        self.assertEqual(1, check_lint(path))
        for text in ("<issues/>", "<broken", *(ok.replace("Hint", level) for level in ("Error", "Fatal", ""))):
            with self.subTest(text=text), self.assertRaises((ValueError, ET.ParseError)):
                path.write_text(text)
                check_lint(path)

    def test_apk_checks_link_source_revision_native_inputs_licenses_and_exact_bytes(self):
        native = self.root / "native"
        licenses = self.root / "licenses"
        native.mkdir()
        licenses.mkdir()
        (native / "commit.txt").write_text(COMMIT)
        lock = SOURCE_LOCK.read_bytes()
        data = {
            native / "provenance.json": {
                "source_lock": json.loads(lock), "source_lock_sha256": hashlib.sha256(lock).hexdigest(),
                "artifacts": [{"coordinates": f"me.jahnen.libaums:{name}:{spec['version']}"}
                              for name, spec in json.loads(lock)["artifacts"].items()]},
            native / "optimized.json": {"artifact_type": "apk", "native_16kb_passed": True,
                                        "libraries": ["test.so"], "foreign_binaries": [], "sha256": APK},
            licenses / "optimized.json": {"artifact_type": "apk", "ventoy_licenses_passed": True,
                                          "notices_passed": True, "ventoy_version": "1.2.3", "sha256": APK},
        }

        def check():
            return check_apk_reports(self.root, "optimized", commit=COMMIT, ventoy_version="1.2.3")

        for path, report in data.items():
            path.write_text(json.dumps(report))
        self.assertEqual(APK, check())
        for path, report in data.items():
            for key in report:
                with self.subTest(path=path.name, key=key), self.assertRaises((TypeError, ValueError)):
                    path.write_text(json.dumps({**report, key: None}))
                    check()
            path.write_text(json.dumps(report))
        (native / "commit.txt").write_text("c" * 40)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            check()
