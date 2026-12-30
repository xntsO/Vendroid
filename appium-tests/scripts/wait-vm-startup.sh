#!/usr/bin/env bash
set -euo pipefail

ADB_HOST="localhost:5556"
adb=(adb -s "$ADB_HOST")

adb disconnect "$ADB_HOST" || true

echo "Connecting to ADB on $ADB_HOST"

# Wait for ADB to show up
for _ in {1..60}; do
    if [[ -n "${1:-}" ]] && ! kill -0 "$1" 2>/dev/null; then
        echo "Bliss QEMU exited before ADB became ready" >&2
        exit 1
    fi
    if ! adb connect "$ADB_HOST"; then
        sleep 3
        continue
    fi

    if "${adb[@]}" shell true; then
        break
    fi

    sleep 3
done
echo "Connected to ADB on $ADB_HOST"

if ! "${adb[@]}" shell true; then
    echo "Failed to connect to ADB on $ADB_HOST"
    exit 1
fi

# Fix launcher and go home
"${adb[@]}" shell pm set-home-activity com.android.launcher3
"${adb[@]}" shell input keyevent KEYCODE_HOME

if [[ "${GITHUB_ACTIONS:-}" == true && -n "${VENDROID_TEST_USB_BUS:-}" ]]; then
    # Bliss renders in software. Avoid compositing a debug overlay on every
    # touch and animating window changes on every cold start and USB prompt.
    # Leave in-app animators and Android's error dialogs enabled.
    "${adb[@]}" shell settings put system pointer_location 0
    "${adb[@]}" shell settings put global window_animation_scale 0
    "${adb[@]}" shell settings put global transition_animation_scale 0
else
    "${adb[@]}" shell settings put system pointer_location 1
fi
