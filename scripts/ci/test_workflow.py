"""Guard the actual Actions graph, including PR coverage and distribution boundaries."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

import benchmark


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "appium-tests"))
from vendroid.android_evidence import VARIANTS
from vendroid.ci_evidence import SUPPORTED_CONTROLLERS, UI_TEST_CONTROLLERS
from vendroid.validation_profiles import PROFILES


def workflow(filename):
    # Keep "on", "true" and "false" as strings, including unquoted YAML keys.
    text = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    return yaml.load(text, Loader=yaml.BaseLoader)


CI = workflow(benchmark.WORKFLOW)
JOBS = CI["jobs"]
PLAY = workflow("publish-google-play.yml")


class WorkflowTest(unittest.TestCase):
    def test_signed_and_unsigned_inputs_use_the_tested_payload(self):
        self.assertEqual(CI["env"]["VENTOY_VERSION"], PLAY["env"]["VENTOY_VERSION"])
        for job in (JOBS["validation-tools"], JOBS["android-inputs"], JOBS["signed-apk"], PLAY["jobs"]["bundle"]):
            commands = "\n".join(step.get("run", "") for step in job["steps"])
            fetch = commands.index("bash scripts/ci/ventoy-payload.sh fetch ")
            if "base64 --decode" in commands:
                self.assertLess(fetch, commands.index("base64 --decode"))

    def test_corrupt_payload_is_rejected_without_downloading_a_replacement(self):
        version = CI["env"]["VENTOY_VERSION"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / f"ventoy-{version}-linux.tar.gz"
            path.write_bytes(b"corrupt")
            result = subprocess.run(["bash", ROOT / "scripts/ci/ventoy-payload.sh", "verify", directory],
                                    env={**os.environ, "VENTOY_VERSION": version}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"FAILED", result.stdout)
            self.assertEqual(path.read_bytes(), b"corrupt")

    def test_every_main_pr_revision_and_main_push_is_covered(self):
        for event in ("pull_request", "push"):
            trigger = CI["on"][event]
            self.assertIn("main", trigger["branches"])
            self.assertIn("release/*", trigger["branches"])
            self.assertFalse({"paths", "paths-ignore"}.intersection(trigger))
        self.assertLessEqual({"opened", "reopened", "synchronize"}, set(CI["on"]["pull_request"]["types"]))
        self.assertIn("workflow_dispatch", CI["on"])
        self.assertIn("workflow_call", CI["on"])
        self.assertNotIn("\n", CI["run-name"])
        self.assertTrue(CI["run-name"].endswith("}} ${{ inputs.validation_id || github.sha }}"))
        self.assertIn("github.ref", CI["concurrency"]["group"])
        self.assertIn("github.run_id", CI["concurrency"]["group"])
        self.assertEqual(CI["concurrency"]["cancel-in-progress"],
                         "${{ github.event_name == 'pull_request' || github.event_name == 'push' }}")

    def test_betas_verify_on_publication_and_signing_requires_validation(self):
        self.assertEqual(CI["on"]["push"]["tags"], ["v*", "!v[0-9]+.[0-9]+.[0-9]+-beta.[0-9]+"])
        self.assertIn("published", PLAY["on"]["release"]["types"])
        verify = PLAY["jobs"]["verification"]
        self.assertEqual(verify["uses"], "./.github/workflows/build-test-debug.yml")
        self.assertNotIn("secrets", verify)
        self.assertIn("github.event.release.prerelease", verify["if"])
        self.assertIn("verification", PLAY["jobs"]["bundle"]["needs"])
        self.assertEqual("needs.plan.outputs.execute == 'true'", PLAY["jobs"]["bundle"]["if"])
        self.assertIn("validation-summary", JOBS["signed-apk"]["needs"])
        self.assertIn("refs/tags/v", JOBS["signed-apk"]["if"])
        self.assertNotIn("pull_request", JOBS["signed-apk"]["if"])
        for name, job in JOBS.items():
            if name not in {"signed-apk", "export-play-signing-key"}:
                self.assertNotIn("secrets.", str(job))

    def test_one_build_per_profile_and_two_controller_installations(self):
        apk = JOBS["build-apks"]["strategy"]
        vm = JOBS["qemu-tests"]["strategy"]
        for strategy in (apk, vm):
            self.assertEqual(strategy["fail-fast"], "false")
        variants = {row["channel"]: row["variant"] for row in apk["matrix"]["include"]}
        self.assertEqual(variants, VARIANTS)
        self.assertCountEqual(variants, PROFILES)
        self.assertCountEqual(variants, benchmark.CHANNELS)
        self.assertCountEqual(vm["matrix"]["channel"], PROFILES)
        self.assertCountEqual(vm["matrix"]["controller"], SUPPORTED_CONTROLLERS)
        self.assertCountEqual([row["channel"] for row in vm["matrix"]["include"]], PROFILES)
        for row in vm["matrix"]["include"]:
            profile = PROFILES[row["channel"]]
            self.assertEqual(row["package"], profile.package)
            self.assertEqual(row["version_suffix"], profile.version_suffix)
            self.assertEqual(row["partition_style"], profile.partition_style)
            self.assertEqual(row["artifact"], f"vendroid-e2e-{profile.channel}-apk")
        self.assertEqual(UI_TEST_CONTROLLERS, {"uhci"})

    def test_complete_gate_never_waits_for_distribution_or_allows_missing_inputs(self):
        required = {"android-inputs", "build-apks", "unit-tests-and-lint", "validation-tools",
                    "third-party-source", "qemu-tests"}
        gate = JOBS["validation-summary"]
        self.assertEqual(gate["name"], benchmark.GATE)
        self.assertLessEqual(required, set(gate["needs"]))
        self.assertIn("always()", gate["if"])
        self.assertNotIn("unit-tests-and-lint", JOBS["qemu-tests"]["needs"])
        self.assertLessEqual({"android-inputs", "build-apks", "validation-tools"}, set(JOBS["qemu-tests"]["needs"]))
        for name in required | {"validation-summary"}:
            self.assertNotIn("continue-on-error", JOBS[name])
            for step in JOBS[name]["steps"]:
                if "continue-on-error" in step:
                    self.assertEqual(name, "validation-summary")
                    self.assertIn("timing", step["name"])
                if "upload-artifact" in step.get("uses", "") and "continue-on-error" not in step:
                    self.assertEqual(step["with"]["if-no-files-found"], "error")
                    # A retried producer replaces its own output, never a sibling's.
                    self.assertEqual(step["with"]["overwrite"], "true")
                    for axis in JOBS[name].get("strategy", {}).get("matrix", {}):
                        if axis != "include":
                            self.assertIn(f"matrix.{axis}", step["with"]["name"])

    def test_every_appium_test_module_has_an_execution_path(self):
        appium = ROOT / "appium-tests"
        harness = "\n".join(step.get("run", "") for step in JOBS["validation-tools"]["steps"]
                            if step.get("working-directory") == "appium-tests")
        guest = (appium / "scripts/run-bliss.sh").read_text(encoding="utf-8")
        for path in (appium / "tests").rglob("test_*.py"):
            relative = path.relative_to(appium).as_posix()
            scheduled = relative in guest or (path.parent == appium / "tests" and f"-p {path.name} " in harness)
            self.assertTrue(scheduled, f"Schedule {relative} in validation-tools or run-bliss.sh")

    def test_background_installations_are_joined_before_use(self):
        for job in JOBS.values():
            pending = set()
            for step in job["steps"]:
                if step.get("background") == "true":
                    pending.add(step["id"])
                if "wait" in step:
                    pending.remove(step["wait"])
                if "run-bliss.sh" in step.get("run", "") or "check_mjpeg_recording" in step.get("run", ""):
                    self.assertFalse(pending)
            self.assertFalse(pending)
