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
        self.stub("uv", 'echo "$*" >> "$VM_DIR/calls"; exit "$TEST_EXIT"')
        self.stub("adb", """if [[ "$1" == connect && ! -S "$QEMU_QMP_PATH" ]]; then exit 1; fi
if [[ "$*" == *"dumpsys package"* ]]; then echo "versionName=1"; fi
exit 0""")
        self.stub("sleep", "/bin/sleep 0.05")
        self.stub("qemu-system-x86_64", """exec python3 - <<'PY'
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

    def launch(self, channel="preview", controller="uhci", exit_code=0, extra_env=None):
        env = {
            **os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
            "QEMU_QMP_PATH": str(self.root / "qmp"),
            "QEMU_MONITOR_PATH": str(self.root / "monitor"),
            "VENDROID_EXPECTED_VERSION": "1", "VENDROID_PACKAGE_NAME": "stub",
            "VENDROID_TEST_USB_BUS": f"{controller}.0", "VENDROID_TEST_CHANNEL": channel,
            "VM_DIR": str(self.root), "TEST_EXIT": str(exit_code),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["bash", str(self.scripts / "run-bliss.sh")], timeout=15,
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

    def test_guest_start_failure_does_not_wait_for_adb_or_run_tests(self):
        self.stub("qemu-system-x86_64", "exit 1")
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited before ADB", result.stderr)
        self.assertFalse((self.root / "calls").exists())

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
