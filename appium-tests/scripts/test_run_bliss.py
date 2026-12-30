"""Exercise the CI launcher with stub processes and private sockets."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class BlissLauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.scripts = self.root / "appium-tests/scripts"
        self.scripts.mkdir(parents=True)
        for name in ("run-bliss.sh", "wait-vm-startup.sh"):
            shutil.copy(Path(__file__).with_name(name), self.scripts)
        (self.root / "apk").mkdir()
        (self.root / "apk/test.apk").write_bytes(b"stub")
        self.stub("git", 'echo "test revision"')
        self.stub("qemu-img", 'echo "$*" >> "$VM_DIR/images"; touch "$4"')
        self.stub("uv", """test "$VENDROID_USB_LOG" = "$LOGCAT_DIR/usb-host.log" || exit 70
echo "$*" >> "$VM_DIR/calls"; exit "$TEST_EXIT" """)
        self.stub("adb", """echo "$*" >> "$VM_DIR/adb-calls"
if [[ "$1" == kill-server ]]; then exit "${ADB_RESET_STATUS:-0}"; fi
if [[ "$1" == connect && ! -S "$QEMU_QMP_PATH" ]]; then exit 1; fi
if [[ "$*" == *"dumpsys package"* ]]; then echo "versionName=1"; fi
exit 0""")
        self.stub("sleep", "/bin/sleep 0.05")
        self.stub("qemu-system-x86_64", """echo "$*" >> "$VM_DIR/guests"
exec python3 - <<'PY'
import os, signal, socket
from pathlib import Path
sockets = []
for key in ("QEMU_MONITOR_PATH", "QEMU_QMP_PATH"):
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(os.environ[key])
    sockets.append(sock)
Path(os.environ["VM_DIR"], "guest.pid").write_text(str(os.getpid()))
signal.pause()
PY""")

    def stub(self, name, body):
        script = self.root / name
        script.write_text("#!/usr/bin/env bash\n" + body + "\n")
        script.chmod(0o755)

    def launch(self, channel="preview", controller="uhci", exit_code=0, extra_env=None, fresh=False):
        env = {
            **os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
            "QEMU_QMP_PATH": str(self.root / "qmp"),
            "QEMU_MONITOR_PATH": str(self.root / "monitor"),
            "VENDROID_EXPECTED_VERSION": "1", "VENDROID_PACKAGE_NAME": "stub",
            "VENDROID_TEST_USB_BUS": f"{controller}.0", "VENDROID_TEST_CHANNEL": channel,
            "GITHUB_ACTIONS": "true",
            "VM_DIR": str(self.root), "TEST_EXIT": str(exit_code),
        }
        if extra_env:
            env.update(extra_env)
        args = ["bash", str(self.scripts / "run-bliss.sh")]
        if fresh:
            args.append("--fresh")
        return subprocess.run(args, timeout=15,
                              capture_output=True, text=True, env=env)

    def assert_guest_stopped(self):
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "guest.pid").read_text()), 0)

    def test_ui_and_storage_share_one_uhci_invocation(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (self.root / "calls").read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertIn("tests/test_languages.py tests/test_qemu.py tests/test_vendroid_smoke.py", calls[0])
        self.assertNotIn("SIGKILL", result.stderr)
        self.assert_guest_stopped()

    def test_ci_skips_debug_overlay_and_window_transitions_only(self):
        result = self.launch(controller="xhci")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (self.root / "adb-calls").read_text().splitlines()
        settings = [line for line in calls if "settings put" in line]
        self.assertEqual(settings, [
            "-s localhost:5556 shell settings put system pointer_location 0",
            "-s localhost:5556 shell settings put global window_animation_scale 0",
            "-s localhost:5556 shell settings put global transition_animation_scale 0",
        ])
        self.assertLess(calls.index(settings[-1]), calls.index("-s localhost:5556 install -r ../apk/test.apk"))

    def test_interactive_guest_keeps_pointer_and_default_animations(self):
        result = self.launch(extra_env={"GITHUB_ACTIONS": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (self.root / "adb-calls").read_text().splitlines()
        self.assertEqual([line for line in calls if "settings put" in line],
                         ["-s localhost:5556 shell settings put system pointer_location 1"])

    def test_preview_screenshots_follow_xhci_storage(self):
        result = self.launch(controller="xhci")
        self.assertEqual(result.returncode, 0, result.stderr)
        storage, captures = (self.root / "calls").read_text().splitlines()
        self.assertIn("tests/test_qemu.py", storage)
        self.assertNotIn("test_languages", storage)
        self.assertIn("tests/test_store_screenshots.py", captures)
        self.assert_guest_stopped()

    def test_failed_storage_stops_guest_and_fails_before_optional_captures(self):
        result = self.launch(controller="xhci", exit_code=7)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertNotIn("screenshots", (self.root / "calls").read_text())
        self.assert_guest_stopped()

    def test_replacement_uses_new_disk_and_sockets_and_runs_the_whole_suite(self):
        original = self.root / "usb-storage.qcow2"
        original.write_bytes(b"original")
        self.assertEqual(self.launch(controller="xhci", exit_code=1).returncode, 1)
        self.assert_guest_stopped()
        result = self.launch(controller="xhci", fresh=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_guest_stopped()
        first, second = (self.root / "guests").read_text().splitlines()
        image = Path((self.root / "images").read_text().split()[3])
        self.assertIn(f"file={original},", first)
        self.assertNotIn(str(original), second)
        self.assertIn(f"file={image},", second)
        self.assertIn(f"unix:{image.parent}/qmp.sock,", second)
        self.assertIn(f"unix:{image.parent}/monitor.sock,", second)
        self.assertFalse(image.parent.exists())
        self.assertEqual(original.read_bytes(), b"original")
        adb = (self.root / "adb-calls").read_text().splitlines()
        self.assertEqual(adb.count("kill-server"), 1)
        self.assertEqual(adb.count("-s localhost:5556 install -r ../apk/test.apk"), 2)
        self.assertEqual(adb[adb.index("kill-server") + 1], "disconnect localhost:5556")
        a, b, screenshots = (self.root / "calls").read_text().splitlines()
        self.assertEqual(a, b)
        self.assertIn("tests/test_qemu.py", b)
        self.assertIn("tests/test_store_screenshots.py", screenshots)

    def test_early_disk_failure_removes_the_private_directory_and_never_starts_a_guest(self):
        self.stub("qemu-img", 'echo "$4" > "$VM_DIR/new-disk"; touch "$4"; exit 3')
        self.assertEqual(self.launch(controller="xhci", fresh=True).returncode, 3)
        self.assertFalse(Path((self.root / "new-disk").read_text().strip()).parent.exists())
        self.assertFalse((self.root / "guests").exists())

    def test_absent_adb_server_still_requires_the_replacement_to_come_online(self):
        result = self.launch(fresh=True, extra_env={"ADB_RESET_STATUS": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ADB reset failed", result.stdout)
        adb = (self.root / "adb-calls").read_text().splitlines()
        self.assertLess(adb.index("kill-server"), adb.index("connect localhost:5556"))
        self.assertLess(adb.index("-s localhost:5556 shell true"), adb.index("-s localhost:5556 install -r ../apk/test.apk"))

    def test_replacement_failure_stops_without_a_third_guest(self):
        self.assertEqual(self.launch(controller="xhci", fresh=True, exit_code=1).returncode, 1)
        self.assert_guest_stopped()
        self.assertEqual(len((self.root / "guests").read_text().splitlines()), 1)
        self.assertNotIn("screenshots", (self.root / "calls").read_text())

    def test_guest_start_failure_does_not_wait_for_adb_or_run_tests(self):
        self.stub("qemu-system-x86_64", "exit 1")
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited before ADB", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_usb_log_capture_is_reaped_even_on_a_failed_test(self):
        self.stub("adb", """if [[ "$*" == *"UsbHostManager:D"* ]]; then
    echo $$ > "$VM_DIR/capture.pid"
    exec /bin/sleep 60
fi
if [[ "$1" == connect && ! -S "$QEMU_QMP_PATH" ]]; then exit 1; fi
if [[ "$*" == *"dumpsys package"* ]]; then echo "versionName=1"; fi
exit 0""")
        self.stub("uv", """for i in {1..50}; do
    if [[ -f "$VM_DIR/capture.pid" ]]; then exit 7; fi
    /bin/sleep 0.02
done
exit 70""")
        self.assertEqual(self.launch().returncode, 7)
        self.assert_guest_stopped()
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "capture.pid").read_text()), 0)

    def test_guest_ignoring_sigterm_is_killed_after_bounded_wait(self):
        self.stub("qemu-system-x86_64", """exec python3 - <<'PY'
import os, signal, socket
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
sockets = []
for key in ("QEMU_MONITOR_PATH", "QEMU_QMP_PATH"):
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(os.environ[key])
    sockets.append(sock)
Path(os.environ["VM_DIR"], "guest.pid").write_text(str(os.getpid()))
signal.pause()
PY""")
        result = self.launch(extra_env={"QEMU_STOP_TIMEOUT_SECONDS": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SIGKILL", result.stderr)
        self.assert_guest_stopped()
