#!/usr/bin/env bash
# Run one headless Android guest for the selected channel and USB controller.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
: "${VM_DIR:?Missing prepared Bliss image directory}"
output="$PWD/../vm-outputs"
stick="$VM_DIR/usb-storage.qcow2"
fresh=""
if [[ ${1:-} == --fresh ]]; then
    # The first launcher has reaped QEMU. Its RAM and all managed test disks
    # are gone. Never reattach its writable stick or reuse its monitor sockets.
    fresh="$(mktemp -d /tmp/vendroid-guest.XXXXXXXX)"
    export QEMU_QMP_PATH="$fresh/qmp.sock" QEMU_MONITOR_PATH="$fresh/monitor.sock"
    stick="$fresh/usb-storage.qcow2"
    qemu-img create -f qcow2 "$stick" 2G
fi
qmp="${QEMU_QMP_PATH:-/tmp/qmp.sock}"
monitor="${QEMU_MONITOR_PATH:-/tmp/qemu-monitor.sock}"
mkdir -p "$output/logcat" "$output/validation"

# Keep the guest and its cleanup in this shell. Never install an X11 desktop or
# launch an external screen recorder. Preview uses Appium's own MJPEG stream.
qemu-system-x86_64 \
    -enable-kvm -cpu host -m 4096 -smp 4 \
    -kernel "$VM_DIR/kernel" -initrd "$VM_DIR/initrd.img" \
    -append 'root=/dev/ram0 androidboot.selinux=permissive console=ttyS0 FFMPEG_CODEC=1 FFMPEG_PREFER_C2=1' \
    -chardev "file,id=char0,path=$output/serial.log" -serial chardev:char0 \
    -netdev user,id=network,hostfwd=tcp:127.0.0.1:5556-:5555 -device virtio-net-pci,netdev=network \
    -device virtio-vga -display none \
    -drive "index=0,if=virtio,id=system,file=$VM_DIR/system.efs,format=raw,readonly=on" \
    -usb -device usb-tablet,bus=usb-bus.0 \
    -device nec-usb-xhci,id=xhci -device ich9-usb-uhci1,id=uhci \
    -drive "if=none,id=usbstick,file=$stick,format=qcow2" \
    -device usb-storage,id=usbstick,bus=xhci.0,drive=usbstick,removable=on \
    -qmp "unix:$qmp,server=on,wait=off" \
    -monitor "unix:$monitor,server=on,wait=off" > "$output/qemu.log" 2>&1 &
guest_pid=$!
guest_alive() {
    kill -0 "$guest_pid" 2>/dev/null || return 1
    if [[ -d /proc ]]; then
        local stat rest
        { IFS= read -r stat < "/proc/$guest_pid/stat"; } 2>/dev/null || return 1
        rest="${stat##*) }"
        [[ "${rest%% *}" != Z ]]
    fi
}
stop_guest() {
    local deadline=$((SECONDS + ${QEMU_STOP_TIMEOUT_SECONDS:-10}))
    if guest_alive; then
        kill -TERM "$guest_pid" 2>/dev/null || true
        while guest_alive && (( SECONDS < deadline )); do
            sleep 0.2
        done
        if guest_alive; then
            echo "Bliss QEMU ($guest_pid) did not stop on SIGTERM; sending SIGKILL" >&2
            kill -KILL "$guest_pid" 2>/dev/null || true
        fi
    fi
    wait "$guest_pid" 2>/dev/null || true
    if [[ -n "$fresh" ]]; then
        rm -f -- "$stick" "$qmp" "$monitor"
        rmdir "$fresh" || true
    fi
    tail -n 30 "$output/qemu.log" 2>/dev/null || true
}
trap stop_guest EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

export LOGCAT_DIR="$output/logcat"
./scripts/wait-vm-startup.sh "$guest_pid"
test -S "$qmp"
test -S "$monitor"
adb install -r ../apk/*.apk
sha256sum ../apk/*.apk > "$output/apk.sha256"
git rev-parse HEAD > "$output/commit.txt"
adb shell dumpsys package "$VENDROID_PACKAGE_NAME" | tee "$output/package.txt"
grep -q "versionName=${VENDROID_EXPECTED_VERSION}$" "$output/package.txt"
adb logcat -d > "$LOGCAT_DIR/0_before.log" 2>&1
if [[ ${GITHUB_EVENT_NAME:-} == workflow_dispatch && ${GITHUB_REF_NAME:-} == ci/bliss-recovery-drill-a2bd444 &&
      $VM_DIR == /appium-vm && $VENDROID_TEST_CHANNEL == preview && $VENDROID_TEST_USB_BUS == xhci.0 &&
      ${1:-} != --fresh ]]; then
    echo "::notice::Recovery drill only. Running a real lifecycle before replaying the failed disconnect from 52623007692."
    uv run --locked --no-dev pytest -sv tests/test_qemu.py::test_ventoy_lifecycle_and_firmware \
      --tb=native --junit-xml="$output/first-lifecycle.xml"
    python3 - <<'PY'
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from scripts.test_guest_crash import lost_guest
output = Path("../vm-outputs")
with TemporaryDirectory() as tmp:
    path = Path(tmp)
    lost_guest(path)
    shutil.copy(path / "junit.xml", output)
    shutil.copytree(path / "logcat", output / "logcat", dirs_exist_ok=True)
(output / "drill.txt").write_text("Only the disconnect XML and failure trace are synthetic. See first-lifecycle.xml and validation/.")
PY
    exit 1
fi
# The home and locale suites use the same APK and initial VM on either controller.
# The longer xHCI suite keeps its channel-specific storage and firmware coverage.
if [ "$VENDROID_TEST_USB_BUS" = uhci.0 ]; then
  uv run --locked --no-dev pytest -sv tests/test_languages.py tests/test_qemu.py tests/test_vendroid_smoke.py \
    --durations=10 --tb=native --junit-xml="$output/junit.xml"
else
  uv run --locked --no-dev pytest -sv tests/test_qemu.py \
    --durations=10 --tb=native --junit-xml="$output/junit.xml"
fi
if [ "$VENDROID_TEST_USB_BUS" = xhci.0 ] && [ "$VENDROID_TEST_CHANNEL" != gpt-candidate ]; then
  uv run --locked --no-dev pytest -sv tests/test_store_screenshots.py \
    --tb=native --junit-xml="$output/store-screenshots-junit.xml"
fi
