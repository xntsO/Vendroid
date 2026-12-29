#!/usr/bin/env bash
# Use exactly the Linux archive exercised by the USB tests for every APK and bundle.
set -euo pipefail
payload="ventoy-${VENTOY_VERSION:?}-linux.tar.gz"
sha256=d86ff9de63d94c8b8f1f6b14d23c55af4b88e8207bf2893890892a6a97b1ad54
case "$1" in
    fetch)
        mkdir -p "$2"
        curl --fail --location --retry 3 --connect-timeout 15 --max-time 300 \
            --output "$2/$payload" "https://github.com/ventoy/Ventoy/releases/download/v${VENTOY_VERSION}/$payload"
        ;;
    verify) ;;
    *) echo "Usage: $0 fetch|verify directory" >&2; exit 2 ;;
esac
printf '%s  %s\n' "$sha256" "$2/$payload" | sha256sum --check --strict
