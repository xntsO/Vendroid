"""Reject incomplete evidence and produce a compact GitHub Actions summary."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

# The CLI runs from the repository root; the shared profiles live in appium-tests.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vendroid.firmware_validation import (
    BOOT_MARKER, LINUX_BOOT_CONTROLLER, SECURE_BOOT_CONTROLLER, linux_boot_state, secure_boot_rejections,
)
from vendroid.validation_profiles import CARD_BYTES, LARGE_DRIVE_BYTES, PROFILES, configured_version


COMMON_CHECKPOINTS = {
    "partition-style-policy", "install-and-file-copy", "boot-after-install",
    "idle-usb-reconnect-and-version-detection", "healthy-repair", "boot-after-healthy-repair",
    "old-to-bundled-update", "updated-version-detected", "boot-after-update",
    "newer-version-blocked-and-preserved",
}
GPT_CHECKPOINTS = {
    "primary-gpt-repair", "backup-gpt-repair",
    "boot-after-primary-gpt-repair", "boot-after-backup-gpt-repair",
}
BOOT_DIRECTORIES = {
    "boot-after-install": "boot-install",
    "boot-after-healthy-repair": "boot-healthy-repair",
    "boot-after-primary-gpt-repair": "boot-primary-repair",
    "boot-after-backup-gpt-repair": "boot-backup-repair",
    "boot-after-update": "boot-update",
}


def read_report(path):
    report = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return report


def identity_matches(report, profile, controller, commit, base_version):
    return (report.get("channel") == profile.channel and report.get("package") == profile.package and
            report.get("version") == profile.version(base_version) and report.get("commit") == commit and
            report.get("usb_bus") == f"{controller}.0" and report.get("passed") is True)


def boot_passed(boot, evidence, directory):
    reports = list((evidence / directory).glob("firmware-*/report.json"))
    if len(reports) != 1 or read_report(reports[0]) != boot or boot.get("passed") is not True:
        return False
    for mode in ("bios", "uefi"):
        result = boot["modes"][mode]
        if not all(result.get(key) is True for key in ("passed", "marker_seen", "firmware_seen")):
            return False
        lines = (reports[0].parent / mode / "serial.log").read_text(encoding="utf-8", errors="replace").splitlines()
        firmware = "pc" if mode == "bios" else "efi"
        if BOOT_MARKER not in lines or f"VENDROID_CI_BOOT_FIRMWARE={firmware}" not in lines:
            return False
    return True


LINUX_BOOT_CHECKPOINT = "linux-boot-after-install"
LINUX_BOOT_DIRECTORY = "linux-boot-install"


def linux_boot_passed(boot, evidence):
    reports = list((evidence / LINUX_BOOT_DIRECTORY).glob("linux-*/report.json"))
    if len(reports) != 1 or read_report(reports[0]) != boot or boot.get("passed") is not True:
        return False
    for mode in ("bios", "uefi"):
        result = boot["modes"][mode]
        if not all(result.get(key) is True for key in ("passed", "banner_seen", "login_seen")):
            return False
        # Re-read the guest console instead of trusting the recorded flags.
        lines = (reports[0].parent / mode / "serial.log").read_text(encoding="utf-8", errors="replace").splitlines()
        if not linux_boot_state(lines)["passed"]:
            return False
    return True


def lifecycle_passed(report, profile, controller, commit, base_version, evidence):
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("layout") != profile.layout:
        return False
    checkpoints = report["checkpoints"]
    if not isinstance(checkpoints, list) or any(not isinstance(item, dict) for item in checkpoints):
        return False
    by_name = {item["name"]: item for item in checkpoints if item.get("passed") is True}
    expected = COMMON_CHECKPOINTS | (GPT_CHECKPOINTS if profile.layout == "gpt" else set())
    if controller == LINUX_BOOT_CONTROLLER:
        expected |= {LINUX_BOOT_CHECKPOINT}
    if len(by_name) != len(checkpoints) or not expected <= by_name.keys():
        return False
    policy = by_name["partition-style-policy"]["details"]
    if policy.get("default") != "mbr" or policy.get("gpt_enabled") is not profile.gpt_enabled:
        return False
    if controller == LINUX_BOOT_CONTROLLER and not linux_boot_passed(by_name[LINUX_BOOT_CHECKPOINT]["details"], evidence):
        return False
    return all(boot_passed(by_name[name]["details"], evidence, directory)
               for name, directory in BOOT_DIRECTORIES.items() if name in expected)


def large_drive_passed(report, profile, controller, commit, base_version):
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("bytes") != LARGE_DRIVE_BYTES:
        return False
    if profile.supports_large_drives:
        disk = report["simulated_large_drive"]
        return disk.get("style") == "gpt" and disk.get("size_bytes") == LARGE_DRIVE_BYTES
    return report.get("blocked_without_writes") is True and "simulated_large_drive" not in report


def card_reader_passed(report, profile, controller, commit, base_version):
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("layout") != profile.layout:
        return False
    offered, initial, selected = report["offered_luns"], report["initial_lun"], report["selected_lun"]
    if (offered != [1, 2, 3] or initial != 1 or selected != 2
            or any(type(lun) is not int for lun in (*offered, initial, selected))):
        return False
    cards = report["cards"]
    if cards.keys() != {"1", "2", "3"}:
        return False
    before_hashes = set()
    for lun, card in cards.items():
        if card.get("read_only") is not (lun == "3"):
            return False
        before, after = card["before_sha256"], card["after_sha256"]
        if not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in (before, after)):
            return False
        if (before != after) != (lun == "2"):
            return False
        before_hashes.add(before)
    installed = report["installed"]
    return (len(before_hashes) == 3 and cards["2"]["after_sha256"] not in before_hashes
            and installed.get("style") == profile.layout and installed.get("size_bytes") == CARD_BYTES
            and installed["exfat"].get("label") == "SLOT3" and installed["exfat"].get("cluster_size") == 64 * 1024
            and installed["secure_boot"].get("state") == "enabled")


def clear_ventoy_passed(report, profile, controller, commit, base_version):
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("layout") != profile.layout:
        return False
    if report["installed"].get("style") != profile.layout:
        return False
    exfat, unallocated = report["exfat"], report["unallocated"]
    exfat_ok = (exfat.get("style") == "mbr" and exfat["partition"].get("start_lba") == 2048
                and isinstance(exfat.get("round_trip_files"), list) and len(exfat["round_trip_files"]) > 0)
    unallocated_ok = (unallocated.get("checked_old_vtoyefi") is True
                      and unallocated.get("sfdisk") == "no partition table"
                      and unallocated.get("blkid") == "no signature")
    return (exfat_ok and unallocated_ok and report.get("exfat_rescan") == "existing-partitions"
            and report.get("unallocated_rescan") == "ready-to-install")


SECURE_BOOT_REPORT = "secure-boot.json"
SECURE_BOOT_DIRECTORY = "secure-boot"
SECURE_BOOT_POLICY_REPORT = "secure-boot-policy.json"
SECURE_BOOT_DISABLED_DIRECTORY = "secure-boot-disabled"


def secure_boot_passed(report, profile, controller, commit, base_version, evidence):
    """The installed drive booted under enforced Secure Boot only with its MOK enrolled."""
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("layout") != profile.layout:
        return False
    boot = report["boot"]
    if (report.get("expected_secure_boot") is not True or boot.get("expected_secure_boot") is not True
            or report["vtoyefi"].get("state") != "enabled" or boot["vtoyefi"].get("state") != "enabled"):
        return False
    reports = list((evidence / SECURE_BOOT_DIRECTORY).glob("secureboot-*/report.json"))
    if len(reports) != 1 or read_report(reports[0]) != boot or boot.get("passed") is not True:
        return False
    positive, negative = boot["checks"]["positive"], boot["checks"]["negative"]
    if not (all(positive.get(key) is True for key in ("passed", "marker_seen", "firmware_seen",
                                                      "secure_boot_enforced", "mok_enrolled"))
            and negative.get("passed") is True and negative.get("secure_boot_enforced") is True
            and negative.get("mok_enrolled") is False and negative.get("marker_seen") is False):
        return False
    # Re-read both guest consoles instead of trusting the recorded flags.
    run = reports[0].parent
    lines = (run / "positive" / "serial.log").read_text(encoding="utf-8", errors="replace").splitlines()
    if BOOT_MARKER not in lines or "VENDROID_CI_BOOT_FIRMWARE=efi" not in lines:
        return False
    refused = (run / "negative" / "serial.log").read_text(encoding="utf-8", errors="replace")
    return BOOT_MARKER not in refused and (negative.get("timed_out") is True or bool(secure_boot_rejections(refused)))


def secure_boot_policy_passed(report, profile, controller, commit, base_version, evidence):
    """Preview exercises Secure Boot off, detection, enforced refusal, and Repair preservation; others keep it locked."""
    if not identity_matches(report, profile, controller, commit, base_version) or report.get("layout") != profile.layout:
        return False
    if profile.channel != "preview":
        return report.get("toggle_enabled") is False and report.get("default_checked") is True
    boot = report["boot"]
    if (report.get("toggle_enabled") is not True or report.get("expected_secure_boot") is not False
            or boot.get("expected_secure_boot") is not False
            or report["vtoyefi"].get("state") != "disabled" or boot["vtoyefi"].get("state") != "disabled"
            or report["repaired_vtoyefi"].get("state") != "disabled"
            or report.get("detected_before_repair") != "Secure Boot: Disabled"
            or report.get("detected_after_repair") != "Secure Boot: Disabled"):
        return False
    reports = list((evidence / SECURE_BOOT_DISABLED_DIRECTORY).glob("secureboot-*/report.json"))
    if len(reports) != 1 or read_report(reports[0]) != boot or boot.get("passed") is not True:
        return False
    positive, negative = boot["checks"]["positive"], boot["checks"]["negative"]
    if not (positive.get("passed") is True and positive.get("marker_seen") is True
            and positive.get("firmware_seen") is True and positive.get("secure_boot_enforced") is False
            and positive.get("mok_enrolled") is False
            and negative.get("passed") is True and negative.get("secure_boot_enforced") is True
            and negative.get("mok_enrolled") is False and negative.get("marker_seen") is False):
        return False
    run = reports[0].parent
    lines = (run / "positive" / "serial.log").read_text(encoding="utf-8", errors="replace").splitlines()
    if BOOT_MARKER not in lines or "VENDROID_CI_BOOT_FIRMWARE=efi" not in lines:
        return False
    refused = (run / "negative" / "serial.log").read_text(encoding="utf-8", errors="replace")
    return BOOT_MARKER not in refused and (negative.get("timed_out") is True or bool(secure_boot_rejections(refused)))


def summarize(root: Path, *, expected_commit=None, base_version=None) -> tuple[str, bool]:
    expected_commit = expected_commit or os.environ.get("GITHUB_SHA")
    base_version = base_version or configured_version()
    rows = ["# Vendroid automated validation", "",
            "| App | Layout | USB controller | Lifecycle and BIOS/UEFI boot | 3 TiB policy | USB card reader "
            "| Clear Ventoy | Enforced Secure Boot |",
            "|---|---|---|---|---|---|---|---|"]
    passed = True
    commits = set()
    for profile in PROFILES.values():
        for controller in ("uhci", "xhci"):
            directory = root / f"qemu-diagnostics-{profile.channel}-{controller}"
            evidence = directory / "validation"
            lifecycle_ok = False
            large_result = "Not scheduled"
            reader_result = "Not scheduled"
            clear_result = "Not scheduled"
            secure_result = "Not scheduled"
            commit = None
            try:
                commit = (directory / "commit.txt").read_text(encoding="utf-8").strip()
                if not re.fullmatch(r"[0-9a-f]{40}", commit) or (expected_commit and commit != expected_commit):
                    raise ValueError("Evidence belongs to another revision")
                commits.add(commit)
                report = read_report(evidence / "lifecycle.json")
                lifecycle_ok = lifecycle_passed(report, profile, controller, commit, base_version, evidence)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                lifecycle_ok = False
            if controller == "xhci":
                try:
                    large_ok = commit is not None and large_drive_passed(
                        read_report(evidence / "large-drive.json"), profile, controller, commit, base_version,
                    )
                    policy = "Preview GPT" if profile.supports_large_drives else "blocked without writes"
                    large_result = f"Pass: {policy}" if large_ok else "FAIL / incomplete"
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    large_ok = False
                    large_result = "Missing or incomplete"
                passed = passed and large_ok
                try:
                    reader_ok = commit is not None and card_reader_passed(
                        read_report(evidence / "card-reader.json"), profile, controller, commit, base_version,
                    )
                    reader_result = "Pass: only Slot 3 changed" if reader_ok else "FAIL / incomplete"
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    reader_ok = False
                    reader_result = "Missing or incomplete"
                passed = passed and reader_ok
                try:
                    clear_ok = commit is not None and clear_ventoy_passed(
                        read_report(evidence / "clear-ventoy.json"), profile, controller, commit, base_version,
                    )
                    clear_result = "Pass: exFAT and unallocated" if clear_ok else "FAIL / incomplete"
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    clear_ok = False
                    clear_result = "Missing or incomplete"
                passed = passed and clear_ok
            if controller == SECURE_BOOT_CONTROLLER:
                try:
                    secure_ok = commit is not None and secure_boot_passed(
                        read_report(evidence / SECURE_BOOT_REPORT), profile, controller, commit, base_version,
                        evidence,
                    )
                    policy_ok = commit is not None and secure_boot_policy_passed(
                        read_report(evidence / SECURE_BOOT_POLICY_REPORT), profile, controller, commit, base_version,
                        evidence,
                    )
                    label = "MOK + SB off/repair" if profile.channel == "preview" else "MOK + beta gate"
                    secure_result = f"Pass: {label}" if (secure_ok and policy_ok) else "FAIL / incomplete"
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    secure_ok = False
                    policy_ok = False
                    secure_result = "Missing or incomplete"
                passed = passed and secure_ok and policy_ok
            passed = passed and lifecycle_ok
            rows.append(f"| {profile.channel} | {profile.layout.upper()} | {controller} | "
                        f"{'Pass' if lifecycle_ok else 'FAIL / incomplete'} | {large_result} | {reader_result} | "
                        f"{clear_result} | {secure_result} |")
    passed = passed and len(commits) == 1
    rows.extend(["", f"Overall: {'PASS' if passed else 'FAIL / incomplete evidence'}", "",
                 "All results above use virtual disks and emulated firmware. Secure Boot runs only in QEMU's OVMF "
                 "with Microsoft keys and a pre-enrolled MokList, not vendor firmware or MokManager enrollment. They do "
                 "not establish physical USB, phone/tablet, or arbitrary OS compatibility. The optimized GPT candidate "
                 "uses the stable package and still blocks drives above 2 TiB. Enabling the Secure Boot toggle in "
                 "stable requires enrollment and reboot checks on two real UEFI firmware implementations."])
    return "\n".join(rows) + "\n", passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    summary, passed = summarize(args.root)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(summary)
    raise SystemExit(0 if passed else 1)
