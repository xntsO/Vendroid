"""Stdlib-only tests for the background firmware boot queue, without QEMU or Android."""

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from vendroid import boot_queue
from vendroid.boot_queue import BootQueue, run_lifecycle
from vendroid.firmware_validation import FirmwareBootError


ONE_GIB = 1024**3


def _dummy_disk_bytes(seed: int = 1) -> bytes:
    """512-byte regular disk image with a valid MBR signature and one partition entry."""
    return bytes([seed]) * 446 + b"\x01" + b"\x00" * 63 + b"\x55\xaa"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(os.name == "posix" and Path("/proc").is_dir(), "Boot queue checks require Linux")
class BootQueueTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.disk = self.root / "usb.img"
        self.disk.write_bytes(_dummy_disk_bytes(1))
        self.evidence = self.root / "evidence"
        self.evidence.mkdir()

    def exercise(self, queue):
        queue.submit("boot-after-install", "boot-install")
        return {"passed": False, "checkpoints": []}

    def test_deferred_results_survive_disk_teardown_and_finish_once(self):
        report = self.evidence / "lifecycle.json"
        release = threading.Event()

        def boot(clone, *args, **kwargs):
            self.assertTrue(release.wait(timeout=5))
            self.assertEqual(clone.read_bytes(), _dummy_disk_bytes())
            return {"passed": True}

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=boot), ExitStack() as pending:
            run_lifecycle(self.disk, self.evidence, self.exercise, defer_to=pending)
            self.disk.unlink()
            self.assertFalse(report.exists())
            release.set()
            pending.close()  # An additional Secure Boot test needs exclusive access.
            outcome = json.loads(report.read_text())
            self.assertTrue(outcome["passed"])
            self.assertGreaterEqual(outcome["firmware_wait_seconds"], 0)
            self.assertEqual([step["name"] for step in outcome["checkpoints"]], ["boot-after-install"])

    def test_failed_deferred_boot_fails_module_teardown_without_passing_evidence(self):
        with mock.patch.object(boot_queue, "verify_firmware_boot", return_value={"passed": False}):
            with self.assertRaisesRegex(RuntimeError, "boot-after-install"):
                with ExitStack() as pending:
                    run_lifecycle(self.disk, self.evidence, self.exercise, defer_to=pending)
        self.assertFalse((self.evidence / "lifecycle.json").exists())

    def test_direct_lifecycle_requires_boot_results_before_returning(self):
        with self.assertRaisesRegex(RuntimeError, "No lifecycle"):
            run_lifecycle(self.disk, self.evidence, lambda queue: {})
        with mock.patch.object(boot_queue, "verify_firmware_boot", return_value={"passed": True}):
            run_lifecycle(self.disk, self.evidence, self.exercise)
        self.assertTrue(json.loads((self.evidence / "lifecycle.json").read_text())["passed"])

    def test_submission_order_provenance_and_source_mutation_isolation(self):
        first_bytes = _dummy_disk_bytes(1)
        second_bytes = _dummy_disk_bytes(2)
        final_bytes = _dummy_disk_bytes(3)
        self.disk.write_bytes(first_bytes)
        seen: list[dict] = []

        def fake_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            self.assertNotEqual(self.disk.resolve(), clone.resolve())
            self.assertIsInstance(cancel, threading.Event)
            self.assertFalse(cancel.is_set())
            seen.append({
                "name": checkpoint["name"],
                "clone": clone,
                "clone_bytes": clone.read_bytes(),
                "output_path": output_path,
                "checkpoint": dict(checkpoint),
            })
            return {"passed": True, "checkpoint": checkpoint["name"], "output": str(output_path)}

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=fake_verify):
            with BootQueue(self.disk, self.evidence) as queue:
                queue.submit("boot-after-install", "boot-install")
                # Mutate the original detached disk after submission to simulate later repairs.
                self.disk.write_bytes(second_bytes)
                queue.submit("boot-after-healthy-repair", "boot-healthy-repair")
                self.disk.write_bytes(final_bytes)
                results = queue.results()

        self.assertEqual(["boot-after-install", "boot-after-healthy-repair"], list(results.keys()))
        self.assertEqual(2, len(seen))
        expected = [
            ("boot-after-install", "boot-install", first_bytes),
            ("boot-after-healthy-repair", "boot-healthy-repair", second_bytes),
        ]
        for entry, (name, directory, data) in zip(seen, expected):
            digest = _sha256_bytes(data)
            self.assertEqual(name, entry["name"])
            self.assertEqual(self.evidence / directory, entry["output_path"])
            self.assertEqual(data, entry["clone_bytes"])
            self.assertEqual(digest, entry["checkpoint"]["source_sha256"])
            self.assertEqual(digest, entry["checkpoint"]["copy_sha256"])
            self.assertNotIn("previous_probe_pass", entry["checkpoint"])
            self.assertEqual(len(data), entry["checkpoint"]["image_bytes"])
            self.assertGreaterEqual(entry["checkpoint"]["preparation_seconds"], 0.0)
            self.assertFalse(entry["clone"].exists(), "Private clone must be removed on exit")

    def test_serializes_boot_pairs_so_only_one_verifier_runs_at_once(self):
        lock = threading.Lock()
        active = 0
        max_active = 0
        order: list[str] = []
        first_started = threading.Event()
        release_first = threading.Event()

        def fake_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                order.append(checkpoint["name"])
            try:
                if checkpoint["name"] == "boot-after-install":
                    first_started.set()
                    self.assertTrue(release_first.wait(timeout=5))
                return {"passed": True, "checkpoint": checkpoint}
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=fake_verify):
            with BootQueue(self.disk, self.evidence) as queue:
                queue.submit("boot-after-install", "boot-install")
                self.assertTrue(first_started.wait(timeout=5))
                queue.submit("boot-after-healthy-repair", "boot-healthy-repair")
                queue.submit("boot-after-update", "boot-update")
                release_first.set()
                results = queue.results()

        expected_order = ["boot-after-install", "boot-after-healthy-repair", "boot-after-update"]
        self.assertEqual(1, max_active)
        self.assertEqual(expected_order, order)
        self.assertEqual(expected_order, list(results.keys()))
        self.assertNotIn("previous_probe_pass", results["boot-after-install"]["checkpoint"])
        for name in ("boot-after-healthy-repair", "boot-after-update"):
            self.assertEqual("boot-after-install", results[name]["checkpoint"]["previous_probe_pass"])

    def test_alpine_fixture_prepared_only_on_clone_after_hash_check_and_only_for_linux_submission(self):
        original_bytes = _dummy_disk_bytes(7)
        original_sha = _sha256_bytes(original_bytes)
        self.disk.write_bytes(original_bytes)
        alpine_iso = self.root / "alpine.iso"
        alpine_iso.write_bytes(b"alpine-fixture")
        mount_root = self.root / "mount"
        mount_root.mkdir()

        mounted_calls: list[tuple[Path, bool]] = []
        prepared_calls: list[tuple[Path, Path]] = []
        linux_checkpoints: list[dict] = []
        firmware_checkpoints: list[dict] = []
        clones: list[Path] = []

        @contextmanager
        def fake_mount(image_path: Path, writable: bool = False):
            mounted_calls.append((Path(image_path), writable))
            yield mount_root

        def fake_prepare_linux(root: Path, iso: Path):
            prepared_calls.append((Path(root), Path(iso)))
            # Mutating the clone during Alpine preparation must happen after SHA verification.
            clone = mounted_calls[-1][0]
            clone.write_bytes(_dummy_disk_bytes(99))
            return {"linux_iso": str(iso)}

        def fake_linux_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            clones.append(clone)
            linux_checkpoints.append(dict(checkpoint))
            self.assertEqual(self.evidence / "linux-boot-install", output_path)
            self.assertEqual(_dummy_disk_bytes(99), clone.read_bytes())
            return {"passed": True, "kind": "linux"}

        def fake_firmware_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            clones.append(clone)
            firmware_checkpoints.append(dict(checkpoint))
            self.assertEqual(self.evidence / checkpoint["name"].replace("-after-", "-"), output_path)
            self.assertEqual(original_bytes, clone.read_bytes())
            return {"passed": True, "kind": "firmware"}

        with (
            mock.patch.object(boot_queue, "mounted_data_partition", side_effect=fake_mount),
            mock.patch.object(boot_queue, "prepare_linux_boot_files", side_effect=fake_prepare_linux),
            mock.patch.object(boot_queue, "verify_linux_boot", side_effect=fake_linux_verify),
            mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=fake_firmware_verify),
        ):
            with BootQueue(self.disk, self.evidence) as queue:
                queue.submit("boot-after-install", "boot-install")
                queue.submit("linux-boot-after-install", "linux-boot-install", linux_iso=alpine_iso)
                queue.submit("boot-after-healthy-repair", "boot-healthy-repair")
                results = queue.results()

        self.assertEqual(["boot-after-install", "linux-boot-after-install", "boot-after-healthy-repair"], list(results))
        self.assertEqual(1, len(mounted_calls))
        self.assertNotEqual(self.disk.resolve(), mounted_calls[0][0].resolve())
        self.assertTrue(mounted_calls[0][1])
        self.assertEqual([(mount_root, alpine_iso)], prepared_calls)
        self.assertEqual(1, len(linux_checkpoints))
        self.assertEqual(original_sha, linux_checkpoints[0]["source_sha256"])
        self.assertEqual(original_sha, linux_checkpoints[0]["copy_sha256"])
        self.assertNotIn("previous_probe_pass", linux_checkpoints[0])
        self.assertEqual(2, len(firmware_checkpoints))
        self.assertNotIn("previous_probe_pass", firmware_checkpoints[0])
        self.assertEqual("boot-after-install", firmware_checkpoints[1]["previous_probe_pass"])
        self.assertEqual(original_bytes, self.disk.read_bytes())
        for clone in clones:
            self.assertFalse(clone.exists())

    def test_copy_uses_gnu_sparse_reflink_flags_and_rejects_corrupted_copy_before_boot(self):
        commands: list[list[str]] = []

        def recording_cp(command, *args, **kwargs):
            commands.append(list(command))
            shutil.copyfile(Path(command[-2]), Path(command[-1]))
            return subprocess.CompletedProcess(command, 0)

        with (
            mock.patch.object(boot_queue.subprocess, "run", side_effect=recording_cp),
            mock.patch.object(boot_queue, "verify_firmware_boot", return_value={"passed": True}),
        ):
            with BootQueue(self.disk, self.evidence) as queue:
                queue.submit("boot-after-install", "boot-install")
                queue.results()

        self.assertEqual(1, len(commands))
        self.assertEqual("cp", commands[0][0])
        self.assertIn("--reflink=auto", commands[0])
        self.assertIn("--sparse=always", commands[0])

        corrupted_clones: list[Path] = []

        def corrupting_cp(command, *args, **kwargs):
            destination = Path(command[-1])
            corrupted_clones.append(destination)
            data = bytearray(Path(command[-2]).read_bytes())
            data[0] ^= 0xFF
            destination.write_bytes(bytes(data))
            return subprocess.CompletedProcess(command, 0)

        with (
            mock.patch.object(boot_queue.subprocess, "run", side_effect=corrupting_cp),
            mock.patch.object(boot_queue, "verify_firmware_boot") as verify,
        ):
            with BootQueue(self.disk, self.evidence) as queue:
                with self.assertRaises(ValueError):
                    queue.submit("boot-after-install", "boot-install")
        verify.assert_not_called()
        self.assertEqual(1, len(corrupted_clones))
        self.assertFalse(corrupted_clones[0].exists())

    def test_rejects_attached_disk_duplicate_names_oversize_image_and_seventh_submission(self):
        # Attached disk is refused before copying or starting a verifier.
        with (
            mock.patch.object(boot_queue, "_check_detached_disk", side_effect=ValueError("still attached")),
            mock.patch.object(boot_queue, "verify_firmware_boot") as verify,
        ):
            with BootQueue(self.disk, self.evidence) as queue:
                with self.assertRaisesRegex(ValueError, "still attached"):
                    queue.submit("boot-after-install", "boot-install")
        verify.assert_not_called()

        # Oversize (>1 GiB) sparse disk is refused before copying or booting.
        oversize = self.root / "oversize.img"
        with oversize.open("wb") as stream:
            stream.write(_dummy_disk_bytes(4))
            stream.truncate(ONE_GIB + 512)
        with mock.patch.object(boot_queue, "verify_firmware_boot") as verify:
            with BootQueue(oversize, self.evidence) as queue:
                with self.assertRaises(ValueError):
                    queue.submit("boot-after-install", "boot-install")
        verify.assert_not_called()

        # Duplicate checkpoint names and >6 submissions are rejected without harming valid entries.
        with mock.patch.object(boot_queue, "verify_firmware_boot", return_value={"passed": True}) as verify:
            with BootQueue(self.disk, self.evidence) as queue:
                queue.submit("boot-1", "dir-1")
                with self.assertRaises(ValueError):
                    queue.submit("boot-1", "dir-dup")
                for index in range(2, 7):
                    queue.submit(f"boot-{index}", f"dir-{index}")
                with self.assertRaises(ValueError):
                    queue.submit("boot-7", "dir-7")
                results = queue.results()
        self.assertEqual([f"boot-{i}" for i in range(1, 7)], list(results.keys()))
        self.assertEqual(6, verify.call_count)

    def test_verifier_failure_propagates_never_fakes_pass_and_cleans_up_clones(self):
        clones: list[Path] = []
        failure = FirmwareBootError({
            "passed": False,
            "modes": {"bios": {"passed": False}, "uefi": {"passed": True}},
            "report_path": str(self.evidence / "boot-install" / "report.json"),
        })

        def failing_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            clones.append(clone)
            if checkpoint["name"] == "boot-after-install":
                raise failure
            return {"passed": True}

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=failing_verify):
            with self.assertRaises(FirmwareBootError) as caught:
                with BootQueue(self.disk, self.evidence) as queue:
                    queue.submit("boot-after-install", "boot-install")
                    queue.submit("boot-after-healthy-repair", "boot-healthy-repair")
                    queue.results()
        self.assertIs(failure, caught.exception)
        self.assertTrue(clones)
        for clone in clones:
            self.assertFalse(clone.exists())

        # Even a non-raising verifier returning passed=False must fail closed, never pass.
        with mock.patch.object(boot_queue, "verify_firmware_boot", return_value={"passed": False}):
            with self.assertRaises(RuntimeError):
                with BootQueue(self.disk, self.evidence) as queue:
                    queue.submit("boot-after-install", "boot-install")
                    queue.results()

    def test_body_exception_sets_cancel_joins_worker_skips_queued_work_and_cleans_up(self):
        started = threading.Event()
        saw_cancel = threading.Event()
        worker_done = threading.Event()
        ran: list[str] = []
        clones: list[Path] = []

        def blocking_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            clones.append(clone)
            ran.append(checkpoint["name"])
            if checkpoint["name"] == "boot-after-install":
                started.set()
                if cancel.wait(timeout=5):
                    saw_cancel.set()
                worker_done.set()
            return {"passed": True}

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=blocking_verify):
            with self.assertRaisesRegex(RuntimeError, "android repair failed"):
                with BootQueue(self.disk, self.evidence) as queue:
                    queue.submit("boot-after-install", "boot-install")
                    self.assertTrue(started.wait(timeout=5))
                    queue.submit("boot-after-healthy-repair", "boot-healthy-repair")
                    raise RuntimeError("android repair failed")

        self.assertTrue(saw_cancel.is_set(), "__exit__ must set cancel on body failure")
        self.assertTrue(worker_done.is_set(), "__exit__ must join the worker before returning")
        self.assertEqual(["boot-after-install"], ran)
        for clone in clones:
            self.assertFalse(clone.exists())

    def test_missing_results_drain_raises_runtime_error_on_nonempty_queue_only(self):
        # Empty context needs no drain.
        with BootQueue(self.disk, self.evidence):
            pass

        # Nonempty context without collecting results() fails closed and still joins/cleans up.
        clones: list[Path] = []
        started = threading.Event()
        worker_done = threading.Event()

        def fake_verify(clone: Path, output_path: Path, *, checkpoint: dict, cancel: threading.Event):
            clones.append(clone)
            started.set()
            worker_done.set()
            return {"passed": True}

        with mock.patch.object(boot_queue, "verify_firmware_boot", side_effect=fake_verify):
            with self.assertRaises(RuntimeError):
                with BootQueue(self.disk, self.evidence) as queue:
                    queue.submit("boot-after-install", "boot-install")
                    self.assertTrue(started.wait(timeout=5))

        self.assertTrue(worker_done.is_set())
        self.assertEqual(1, len(clones))
        self.assertFalse(clones[0].exists())


if __name__ == "__main__":
    unittest.main()
