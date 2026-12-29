"""Run in validation-tools. No API calls, credentials or clocks are required."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import benchmark


def timestamp(offset):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=offset)).isoformat()


def job(name, start, end, conclusion="success"):
    return {"name": name, "started_at": timestamp(start), "completed_at": timestamp(end),
            "conclusion": conclusion, "steps": []}


class BenchmarkTest(unittest.TestCase):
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
        with patch.object(benchmark, "api", return_value={"workflow_runs": runs}):
            self.assertEqual([good], benchmark.recent(1))
            with self.assertRaises(ValueError):
                benchmark.recent(2)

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
