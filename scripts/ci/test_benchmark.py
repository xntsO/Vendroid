"""Run in validation-tools. No API calls, credentials or clocks are required."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import benchmark


def timestamp(offset):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=offset)).isoformat()


def job(name, start, end, conclusion="success"):
    return {"name": name, "started_at": timestamp(start), "completed_at": timestamp(end),
            "conclusion": conclusion, "steps": []}


def junit(start, seconds, **tests):
    cases = "".join(f'<testcase name="{name}" time="{spent}" />' for name, spent in tests.items())
    return (f'<testsuites><testsuite time="{seconds}" timestamp="{timestamp(start)}">{cases}'
            "</testsuite></testsuites>")


def boot(name, bios, uefi):
    modes = {"bios": {"elapsed_seconds": bios}, "uefi": {"elapsed_seconds": uefi}}
    return {"name": name, "details": {"elapsed_seconds": max(bios, uefi), "modes": modes}}


class RunFixture(unittest.TestCase):
    def setUp(self):
        self.run_info = {"id": 20, "event": "pull_request", "head_sha": "a" * 40, "run_attempt": 1,
                         "conclusion": "success", "created_at": timestamp(0), "updated_at": timestamp(130)}
        self.jobs = [
            job("Build test APK (stable)", 5, 40), job("Build test APK (preview)", 7, 50),
            job("Build test APK (gpt-candidate)", 10, 45),
            job("Unit tests, lint, and debug build", 3, 44),
            *(job(f"Appium tests in QEMU ({channel}, {bus})", 53, 93 + i)
              for i, channel in enumerate(("stable", "preview", "gpt-candidate")) for bus in ("xhci", "uhci")),
            job(benchmark.PREPARE, 2, 5), job("Verify disk inspector and build boot probe", 4, 25),
            job("Verify third-party source for releases", 4, 14),
            job(benchmark.GATE, 100, 110), job("Signed Vendroid APK", 112, 130),
        ]


class BenchmarkTest(RunFixture):
    def test_elapsed_and_resources_count_parallel_jobs_differently(self):
        result = benchmark.measure(self.run_info, self.jobs)
        self.assertEqual(2, result["queue"])
        self.assertEqual(48, result["build"])
        self.assertEqual(42, result["vm"])
        self.assertEqual(95, result["ready"])
        self.assertEqual(35 + 43 + 35 + 41 + 3 + 21 + 10 + 2 * (40 + 41 + 42), result["runner"])
        self.assertEqual(130, result["workflow"])
        self.assertNotIn("Signed Vendroid APK", [item["name"] for item in result["jobs"]])

    def test_legacy_build_includes_its_own_native_preparation(self):
        old = [job(benchmark.LEGACY_BUILD, 2, 50)]
        old.extend(j for j in self.jobs[3:] if j["name"] != benchmark.PREPARE)
        self.assertEqual(48, benchmark.measure(self.run_info, old)["build"])
        with self.assertRaises(ValueError):
            benchmark.measure(self.run_info, old + self.jobs[:3])

    def test_vm_delay_starts_at_its_own_apk_or_the_shared_fixtures(self):
        def waits():
            sample = benchmark.measure(self.run_info, self.jobs)
            return {row["name"]: row["wait_after_inputs"] for row in sample["jobs"] if "wait_after_inputs" in row}

        self.assertEqual(benchmark.VM_JOBS, waits().keys())
        self.assertEqual(13, waits()["Appium tests in QEMU (stable, uhci)"])
        self.assertEqual(3, waits()["Appium tests in QEMU (preview, xhci)"])
        next(job for job in self.jobs if job["name"] == benchmark.FIXTURES)["completed_at"] = timestamp(52)
        self.assertEqual({1}, set(waits().values()))

    def test_missing_or_duplicate_required_job_cannot_improve_a_result(self):
        for item in self.jobs[:-2]:
            with self.subTest(job=item["name"]), self.assertRaises(ValueError):
                benchmark.measure(self.run_info, [j for j in self.jobs if j is not item])
        self.jobs[4] = self.jobs[5]
        with self.assertRaises(ValueError):
            benchmark.measure(self.run_info, self.jobs)

    def test_live_and_historical_intervals_end_at_the_same_instant(self):
        history = benchmark.measure(self.run_info, self.jobs)
        self.jobs[-2].update(conclusion=None, completed_at=None)
        with self.assertRaises(ValueError):
            benchmark.measure(self.run_info, self.jobs)
        live = benchmark.measure(dict(self.run_info, conclusion=None), self.jobs[:-1], live=True)
        self.assertNotIn("workflow", live)
        self.assertEqual({key: history[key] for key in live}, live)

    def test_faster_incomplete_runs_are_never_counted(self):
        for overrides in ({"run_attempt": 2}, {"conclusion": "cancelled"}, {"conclusion": "failure"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                benchmark.measure(dict(self.run_info, **overrides), self.jobs)
        for status in ("cancelled", "skipped", "failure", None):
            self.jobs[5]["conclusion"] = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                benchmark.measure(self.run_info, self.jobs, live=True)
        with self.assertRaises(ValueError):
            benchmark.measure(self.run_info, self.jobs[:5] + self.jobs[6:])

    def test_recent_excludes_manual_tag_rerun_and_failed_runs(self):
        good = dict(self.run_info, event="push", head_branch="main")
        runs = [dict(good, **overrides) for overrides in (
            {"head_branch": "v1.2.3"}, {"run_attempt": 3}, {"event": "workflow_dispatch"},
            {"conclusion": "failure"}, {"conclusion": "cancelled"}, {},
        )]
        with patch.object(benchmark, "api", return_value={"workflow_runs": runs}), \
                patch.object(benchmark, "job_list", return_value=self.jobs) as jobs:
            self.assertEqual([benchmark.measure(good, self.jobs)], benchmark.recent(1))
            jobs.assert_called_once_with(good)
            with self.assertRaises(ValueError):
                benchmark.recent(2)

    def test_recovered_guests_are_skipped_without_shortening_the_sample(self):
        vm = next(j for j in self.jobs if j["name"] in benchmark.VM_JOBS)
        vm["steps"] = [job(benchmark.REPLACEMENT, 55, 56, "skipped")]
        clean = benchmark.measure(self.run_info, self.jobs)
        recovered = [{**j, "steps": [job(benchmark.REPLACEMENT, 55, 56)]} if j is vm else j
                     for j in self.jobs]
        with self.assertRaises(benchmark.ReplacedGuest):
            benchmark.measure(self.run_info, recovered, live=True)
        runs = [dict(self.run_info, id=21), self.run_info]
        with patch.object(benchmark, "api", return_value={"workflow_runs": runs}), \
                patch.object(benchmark, "job_list", side_effect=[recovered, self.jobs]):
            self.assertEqual([clean], benchmark.recent(1))

    def test_job_pagination_and_nearest_rank_tail(self):
        pages = [{"total_count": 2, "jobs": [i]} for i in (4, 6)]
        with patch.object(benchmark, "api", side_effect=pages) as api:
            self.assertEqual([4, 6], benchmark.job_list(self.run_info))
            self.assertIn("attempts/1/jobs?per_page=100&page=2", api.call_args.args[0])
        self.assertEqual((5.5, 9), benchmark.stats([{"t": i} for i in range(10, 0, -1)], "t"))

    def test_baseline_and_job_summary_compare_like_intervals(self):
        self.jobs[0]["steps"] = [job("Build | APK", 5, 35), job("Skipped", 5, 35, "skipped")]
        sample = benchmark.measure(self.run_info, self.jobs)
        report = benchmark.render([sample], [dict(sample, ready=190)])
        self.assertIn("2.00×", report)
        self.assertIn("Build  APK (0m 30s)", report)
        self.assertNotIn("Skipped", report)
        self.assertNotIn("USB test phases", report)


class EvidenceTest(RunFixture):
    MERGE = "b" * 40  # PR runs test a merge commit, while the API reports the head commit "aaa...".

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.evidence = self.root / "evidence"
        for item in self.jobs:
            if not item["name"].startswith(benchmark.VM_PREFIX):
                continue
            item["steps"] = [job("Run Appium and USB tests", 55, 91)]
            channel, bus = item["name"][len(benchmark.VM_PREFIX):-1].split(", ")
            checkpoints = [boot("boot-after-install", 2, 4), {"name": "healthy-repair", "details": {}},
                           boot("boot-after-update", 3, 5.5)]
            files = {"commit.txt": self.MERGE + "\n",
                     "junit.xml": junit(60, 30, **{benchmark.LIFECYCLE: 20.5, "test_other": 9})}
            if bus == "xhci":
                checkpoints.insert(1, boot(benchmark.LINUX_BOOT, 12, 11))
                files["cpu.txt"] = "model name\t: AMD EPYC 7763 64-Core Processor\n4\n"
                # Ends 1.5 seconds after its step, as whole-second step times can show.
                files["store-screenshots-junit.xml"] = junit(90.5, 2)
            report = {"checkpoints": checkpoints}
            if bus == "xhci":
                report["firmware_wait_seconds"] = 1.25
            files["validation/lifecycle.json"] = json.dumps(report)
            for name, text in files.items():
                self.write(f"{channel}-{bus}/{name}", text)

    def write(self, name, text):
        path = self.evidence / f"qemu-diagnostics-{name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def phases(self, **options):
        return benchmark.read_phases(self.evidence, self.run_info, self.jobs, **options)

    def command(self, *argv, **env):
        """Return the exit value, printed text, JSON output and API paths of one command."""
        calls, output, printed = [], self.root / "timings.json", io.StringIO()
        output.unlink(missing_ok=True)

        def api(path):
            calls.append(path)
            return {"total_count": len(self.jobs), "jobs": self.jobs} if "/jobs?" in path else self.run_info

        with (patch.object(benchmark, "api", api), patch.dict("os.environ", env), redirect_stdout(printed),
              redirect_stderr(printed), patch("sys.argv", ["benchmark.py", *argv, "--output", str(output)])):
            try:
                code = benchmark.main()
            except SystemExit as stop:
                code = stop.code
        return code, printed.getvalue(), json.loads(output.read_text()) if output.exists() else None, calls

    def test_each_row_reports_its_cpu_and_overlapping_phases(self):
        phases = self.phases(tested_commit=self.MERGE)
        self.assertIs(False, phases["additive"])
        rows = {row["job"]: row for row in phases["rows"]}
        self.assertEqual(benchmark.VM_JOBS, rows.keys())
        self.assertEqual(
            {"job": f"{benchmark.VM_PREFIX}preview, xhci)", "cpu": "AMD EPYC 7763 64-Core Processor, 4 CPUs",
             "pytest": 32.0, "lifecycle": 20.5, "grub": 9.5, "grub_pairs": 2, "alpine": 12,
             "firmware_wait": 1.25},
            rows[f"{benchmark.VM_PREFIX}preview, xhci)"])
        uhci = rows[f"{benchmark.VM_PREFIX}stable, uhci)"]
        self.assertEqual((None, 30.0, None), (uhci["cpu"], uhci["pytest"], uhci["alpine"]))
        report = "\n".join(benchmark.render_phases(phases))
        self.assertIn("These times overlap. Do not add them.", report)
        self.assertIn("4 CPUs | 0m 32s | 0m 20s | 0m 10s (2) | 0m 12s | 0m 01s |", report)
        self.assertIn("Not recorded | 0m 30s | 0m 20s | 0m 10s (2) | — | — |", report)

    def test_write_intervals_are_nested_in_the_lifecycle_and_match_the_boot_checkpoints(self):
        path = self.evidence / "qemu-diagnostics-stable-uhci/validation/lifecycle.json"
        report = json.loads(path.read_text())
        self.assertNotIn("Lifecycle writes", "\n".join(benchmark.render_phases(self.phases())))
        report["write_seconds"] = {"install": 6.25, "update": 4.125}
        path.write_text(json.dumps(report))
        phases = self.phases()
        row = next(r for r in phases["rows"] if r["job"].endswith("(stable, uhci)"))
        self.assertEqual(report["write_seconds"], row["write_seconds"])
        self.assertEqual(20.5, row["lifecycle"])
        self.assertIn("6.2s | — | — | — | 4.1s |", "\n".join(benchmark.render_phases(phases)))
        for wrong in (None, {}, {"update": 5}, {"install": 1, "update": 1, "extra": 2},
                      *({"install": value, "update": 5} for value in (-1, True, "3", 16, float("nan")))):
            with self.subTest(writes=wrong), self.assertRaisesRegex(ValueError, "inconsistent write"):
                path.write_text(json.dumps({**report, "write_seconds": wrong}))
                self.phases()

    def test_evidence_must_come_from_the_tested_revision(self):
        with self.assertRaisesRegex(ValueError, "another revision"):
            self.phases(tested_commit=self.run_info["head_sha"])
        for event in ("push", "workflow_dispatch"):
            self.run_info["event"] = event
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, "another revision"):
                self.phases()
        self.run_info["head_sha"] = self.MERGE
        self.assertTrue(self.phases()["commit_checked"])
        for wrong in ("a" * 40, "", "not a commit"):
            self.write("stable-uhci/commit.txt", wrong)
            with self.subTest(commit=wrong), self.assertRaisesRegex(ValueError, "another revision"):
                self.phases()

    def test_run_ids_must_be_consistent_even_for_simultaneous_runs_of_the_same_commit(self):
        self.write("stable-uhci/run-id.txt", "20")
        with self.assertRaisesRegex(ValueError, "incomplete run IDs"):
            self.phases()
        for directory in self.evidence.glob("qemu-diagnostics-*"):
            (directory / "run-id.txt").write_text("20\n")
        self.assertTrue(self.phases()["run_id_checked"])
        self.write("preview-xhci/run-id.txt", "19")
        with self.assertRaisesRegex(ValueError, "another run"):
            self.phases()

    def test_finished_pr_evidence_is_tied_by_time_and_says_so(self):
        phases = self.phases()
        self.assertFalse(phases["commit_checked"])
        self.assertIn("only the test times tie them", "\n".join(benchmark.render_phases(phases)))
        self.assertNotIn("only the test times", "\n".join(
            benchmark.render_phases(self.phases(tested_commit=self.MERGE))))
        for start, spent in ((50, 30), (60, 34), (5000, 30)):
            self.write("preview-uhci/junit.xml", junit(start, spent, **{benchmark.LIFECYCLE: 20}))
            with self.subTest(start=start, spent=spent), self.assertRaisesRegex(ValueError, "not recorded by this run"):
                self.phases(tested_commit=self.MERGE)

    def test_incomplete_evidence_is_rejected(self):
        for name, text in {
            "stable-uhci/junit.xml": junit(60, 30, test_other=9),
            "stable-xhci/validation/lifecycle.json": json.dumps({"checkpoints": [boot("boot-after-install", 2, 4)]}),
            "preview-uhci/validation/lifecycle.json": json.dumps({"checkpoints": []}),
        }.items():
            path = self.evidence / f"qemu-diagnostics-{name}"
            original = path.read_text(encoding="utf-8")
            self.write(name, text)
            with self.subTest(file=name), self.assertRaisesRegex(ValueError, "incomplete timings"):
                self.phases()
            path.write_text(original, encoding="utf-8")
        shutil.rmtree(self.evidence / "qemu-diagnostics-gpt-candidate-xhci")
        with self.assertRaises(FileNotFoundError):
            self.phases()

    def test_excluded_run_identifies_the_run_and_does_not_write_a_sample(self):
        for attempt, outcome, reason in ((2, "success", "Reruns"), (1, "cancelled", "Unsuccessful")):
            with self.subTest(attempt=attempt, outcome=outcome):
                self.run_info.update(run_attempt=attempt, conclusion=outcome)
                code, _, output, _ = self.command("--run", "20")
                self.assertIn("Cannot benchmark run 20", code)
                self.assertIn(reason, code)
                self.assertIsNone(output)

    def test_insufficient_history_explains_why_the_sample_is_unavailable(self):
        with patch.object(benchmark, "recent", side_effect=ValueError("Only 2 comparable runs")):
            code, _, output, _ = self.command("--recent", "8")
        self.assertEqual("Cannot collect comparable runs. Only 2 comparable runs.", code)
        self.assertIsNone(output)

    def test_evidence_only_adds_phases_and_needs_no_api_call(self):
        code, _, plain, calls = self.command("--run", "20")
        self.assertIsNone(code)
        self.assertNotIn("phases", plain[0])
        code, text, detailed, evidence_calls = self.command("--run", "20", "--evidence", str(self.evidence))
        self.assertIsNone(code)
        self.assertIn("USB test phases", text)
        self.assertEqual(6, len(detailed[0].pop("phases")["rows"]))
        self.assertEqual((plain, calls), (detailed, evidence_calls))
        baseline = self.root / "baseline.json"
        self.command("--run", "20", "--evidence", str(self.evidence), "--save-baseline", str(baseline))
        self.assertFalse({"jobs", "phases"} & json.loads(baseline.read_text())[0].keys())

    def test_live_rejection_keeps_job_timings_and_fails_the_step(self):
        summary = self.root / "summary.md"
        env = {"GITHUB_RUN_ID": "20", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_STEP_SUMMARY": str(summary)}
        live = ("--live", "--evidence", str(self.evidence))
        code, _, output, _ = self.command(*live, GITHUB_SHA=self.MERGE, **env)
        self.assertIsNone(code)
        self.assertTrue(output[0]["phases"]["commit_checked"])
        # A PR's head commit is not the merge commit that its jobs tested.
        summary.unlink()
        code, _, output, _ = self.command(*live, GITHUB_SHA=self.run_info["head_sha"], **env)
        self.assertIn("another revision", code)
        self.assertNotIn("phases", output[0])
        self.assertEqual(95, output[0]["ready"])
        report = summary.read_text(encoding="utf-8")
        self.assertIn("Validation inputs ready", report)
        self.assertIn("test phases were rejected", report)

    def test_evidence_belongs_to_exactly_one_named_run(self):
        for mode in (("--recent", "1"), ("--run", "20", "21")):
            with self.subTest(mode=mode):
                code, text, _, calls = self.command(*mode, "--evidence", str(self.evidence))
                self.assertEqual((2, []), (code, calls))
                self.assertIn("exactly one --run", text)
