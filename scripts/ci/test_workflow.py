"""Guard the actual Actions graph, including PR coverage and distribution boundaries."""

import hashlib
import os
from pathlib import Path
import re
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
    def test_unit_stalls_have_a_deadline_and_retain_partial_reports(self):
        job = JOBS["unit-tests-and-lint"]
        tests, = [step for step in job["steps"] if "testFossDebugUnitTest" in step.get("run", "")]
        self.assertLess(int(tests["timeout-minutes"]), int(job["timeout-minutes"]))
        self.assertIn("--init-script scripts/ci/unit-tests.init.gradle", tests["run"])
        self.assertIn("verifyDependencyLicenses testFossDebugUnitTest", tests["run"])
        upload, = [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")]
        self.assertEqual(upload["if"], "always()")
        self.assertIn("app/build/test-results/", upload["with"]["path"].splitlines())
        self.assertIn("app/build/reports/", upload["with"]["path"].splitlines())

    def test_only_unsigned_assembly_uses_gradle_task_outputs(self):
        setup = ROOT / ".github/actions/setup-validation-build/action.yml"
        action = yaml.load(setup.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(action["inputs"]["warm-branch-cache"]["default"], "false")
        steps = action["runs"]["steps"]
        gradle, = [step for step in steps if step.get("uses", "").startswith("gradle/actions/setup-gradle@")]
        self.assertEqual(" ".join(gradle["with"]["cache-read-only"].split()),
                         "${{ github.ref != 'refs/heads/main' && (github.event_name != 'workflow_dispatch' "
                         "|| github.ref_type != 'branch' || inputs.warm-branch-cache != 'true') }}")
        for name, job in {**JOBS, **PLAY["jobs"]}.items():
            commands = [step.get("run", "") for step in job.get("steps", [])]
            cached = [task for task in commands if "--build-cache" in task]
            writers = [step for step in job.get("steps", [])
                       if step.get("uses") == "./.github/actions/setup-validation-build"
                       and step.get("with", {}).get("warm-branch-cache") == "true"]
            self.assertEqual(len(writers), len(cached), name)
            if name.startswith("build-"):
                self.assertEqual(len(cached), 1)
                self.assertIn("assembleFoss", cached[0])
            else:
                self.assertFalse(cached)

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
        self.assertCountEqual(PROFILES, VARIANTS)
        self.assertCountEqual(PROFILES, benchmark.CHANNELS)
        for channel, profile in PROFILES.items():
            apk = JOBS[f"build-{channel}"]
            vm = JOBS[f"qemu-{channel}"]
            self.assertEqual(apk["needs"], "android-inputs")
            self.assertCountEqual(vm["needs"], ["android-inputs", f"build-{channel}", "validation-tools"])
            self.assertEqual(vm["strategy"]["fail-fast"], "false")
            matrix = vm["strategy"]["matrix"]
            self.assertCountEqual(matrix["controller"], SUPPORTED_CONTROLLERS)
            self.assertEqual(matrix["include"], apk["strategy"]["matrix"]["include"])
            row, = matrix["include"]
            self.assertEqual(row["channel"], channel)
            self.assertEqual(row["variant"], VARIANTS[channel])
            self.assertEqual(row["version_suffix"], profile.version_suffix)
            self.assertEqual(row["partition_style"], profile.partition_style)
            self.assertEqual(vm["env"]["VENDROID_PACKAGE_NAME"], profile.package)
            self.assertEqual(vm["env"]["VENDROID_APP_NAME"], profile.app_name)
            artifact = "vendroid-e2e-${{ matrix.channel }}-apk"
            for job, action in ((apk, "upload-artifact"), (vm, "download-artifact")):
                self.assertIn(artifact, [step["with"]["name"] for step in job["steps"]
                                         if action in step.get("uses", "")])
        self.assertEqual(UI_TEST_CONTROLLERS, {"uhci"})

    def test_complete_gate_never_waits_for_distribution_or_allows_missing_inputs(self):
        required = {"android-inputs", "unit-tests-and-lint", "validation-tools", "third-party-source"}
        required.update(f"{role}-{channel}" for role in ("build", "qemu") for channel in PROFILES)
        gate = JOBS["validation-summary"]
        self.assertEqual(gate["name"], benchmark.GATE)
        self.assertLessEqual(required, set(gate["needs"]))
        self.assertIn("always()", gate["if"])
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
                    if name.startswith(("build-", "qemu-")):
                        self.assertIn("matrix.channel", step["with"]["name"])
                    if name.startswith("qemu-"):
                        self.assertIn("matrix.controller", step["with"]["name"])

    def test_every_appium_test_module_has_an_execution_path(self):
        appium = ROOT / "appium-tests"
        harness = "\n".join(step.get("run", "") for step in JOBS["validation-tools"]["steps"]
                            if step.get("working-directory") == "appium-tests")
        guest = (appium / "scripts/run-bliss.sh").read_text(encoding="utf-8")
        for path in (appium / "tests").rglob("test_*.py"):
            relative = path.relative_to(appium).as_posix()
            scheduled = relative in guest or (path.parent == appium / "tests" and f"-p {path.name} " in harness)
            self.assertTrue(scheduled, f"Schedule {relative} in validation-tools or run-bliss.sh")

    def test_only_one_clean_guest_can_replace_a_confirmed_graphics_crash(self):
        for channel in PROFILES:
            steps = JOBS[f"qemu-{channel}"]["steps"]
            initial, replacement = [s for s in steps if "run-bliss.sh" in s.get("run", "")]
            self.assertEqual(initial["id"], "guest")
            self.assertIn('-m vendroid.guest_crash vm-outputs || exit "$status"', initial["run"])
            self.assertEqual(replacement["name"], benchmark.REPLACEMENT)
            self.assertEqual(replacement["if"], "steps.guest.outputs.replace == 'true'")
            self.assertEqual(replacement["run"], "bash appium-tests/scripts/run-bliss.sh --fresh")
            self.assertIn("vm-outputs/guest-crash/", steps[-1]["with"]["path"])

    def test_linux_iso_reconnects_only_on_transfer_failure_and_always_checks_the_digest(self):
        vm = JOBS["qemu-preview"]
        step, = [s for s in vm["steps"] if s.get("id") == "linux-iso"]
        self.assertEqual("true", step["background"])
        filename = Path(vm["env"]["VENDROID_LINUX_BOOT_ISO"]).name
        # Keep the workflow's command, but pin it to a tiny local fixture instead.
        command, pins = re.subn(r"[a-f0-9]{64}", hashlib.sha256(b"good").hexdigest(), step["run"])
        self.assertEqual(pins, 1)
        mock = """
        curl() {
            echo "$*" >> calls
            if [[ "$SCENARIO" == slow* && "$*" == *--speed-limit* ]]; then
                printf partial > "$VENDROID_LINUX_BOOT_ISO"
                return 28
            fi
            if [[ "$SCENARIO" == *corrupt ]]; then
                printf corrupt > "$VENDROID_LINUX_BOOT_ISO"
            else
                printf good > "$VENDROID_LINUX_BOOT_ISO"
            fi
        }
        """
        for scenario, bus, count, success in (
            ("fast", "uhci.0", 0, True), ("fast", "xhci.0", 1, True), ("slow", "xhci.0", 2, True),
            ("corrupt", "xhci.0", 1, False), ("slow-corrupt", "xhci.0", 2, False),
        ):
            with self.subTest(bus=bus, scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                calls = Path(tmp, "calls")
                calls.touch()
                env = dict(os.environ, VENDROID_LINUX_BOOT_ISO=str(Path(tmp, filename)),
                           VENDROID_TEST_USB_BUS=bus, SCENARIO=scenario)
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", mock + command],
                                        env=env, cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                attempts = calls.read_text().splitlines()
                self.assertEqual(len(attempts), count)
                if attempts:
                    self.assertIn("--speed-time 10", attempts[0])
                    self.assertTrue(all(line.endswith("/" + filename) for line in attempts))
                if count == 2:
                    self.assertIn("--max-time 600", attempts[1])
                    self.assertIn("--retry 3", attempts[1])
                    self.assertIn("--retry-max-time 300", attempts[1])
                    self.assertNotIn("--speed-limit", attempts[1])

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
