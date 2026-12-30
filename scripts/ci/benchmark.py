"""Measure GitHub Actions validation using the same end point for live and finished runs."""

import argparse
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import xml.etree.ElementTree as ET


WORKFLOW = "build-test-debug.yml"
GATE = "Validate collected evidence"
REPLACEMENT = "Replace crashed Bliss guest"
VM_PREFIX = "Appium tests in QEMU ("
LEGACY_BUILD = "Build optimized, beta, and GPT candidate APKs"
PREPARE = "Prepare checked Android inputs"
FIXTURES = "Verify disk inspector and build boot probe"
CHANNELS = ("stable", "preview", "gpt-candidate")
APK_JOBS = {f"Build test APK ({channel})" for channel in CHANNELS}
VM_JOBS = {f"{VM_PREFIX}{channel}, {bus})" for channel in CHANNELS for bus in ("uhci", "xhci")}
OTHER_REQUIRED = {"Unit tests, lint, and debug build", FIXTURES, "Verify third-party source for releases"}
LIFECYCLE = "test_ventoy_lifecycle_and_firmware"
LINUX_BOOT = "linux-boot-after-install"
WRITES = ("install", "healthy-repair", "primary-gpt-repair", "backup-gpt-repair", "update")
# GitHub drops fractions of a second from step times, so real reports can appear to end just after their step.
CLOCK_SLACK = timedelta(seconds=2)
BASELINE = Path(__file__).with_name("baseline.json")
METRICS = {
    "ready": "Validation inputs ready",
    "queue": "Initial queue",
    "build": "APK build wave",
    "vm": "Slowest USB job",
    "runner": "Total runner time before evidence review",
}


def api(path):
    repo = os.environ.get("GITHUB_REPOSITORY", "xntsO/Vendroid")
    result = subprocess.run(["gh", "api", f"repos/{repo}/actions/{path}"],
                            check=True, capture_output=True, timeout=20)
    return json.loads(result.stdout)


def job_list(run):
    jobs = []
    for page in range(1, 11):
        result = api(f"runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100&page={page}")
        jobs.extend(result["jobs"])
        if len(jobs) == result["total_count"]:
            return jobs
        if not result["jobs"]:
            break
    raise ValueError("Incomplete Actions job list")


def seconds(start, end):
    delta = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    if delta < 0:
        raise ValueError("Inconsistent Actions timestamps")
    return int(delta)


def duration(item):
    return seconds(item["started_at"], item["completed_at"])


class ReplacedGuest(ValueError):
    """Recovery makes this a poor comparison with single-attempt runs."""


def measure(run, jobs, *, live=False):
    # The gate itself is still running in CI. Stop at the last upstream completion
    # for both live and historical figures, excluding signing and post-gate work.
    if run["run_attempt"] != 1:
        raise ValueError("Reruns may reuse earlier jobs")
    if not live and run["conclusion"] != "success":
        raise ValueError("Unsuccessful or unfinished run")
    gate = [job for job in jobs if job["name"] == GATE]
    if len(gate) != 1 or (not live and gate[0]["conclusion"] != "success"):
        raise ValueError("Missing validation gate")
    upstream = [job for job in jobs if job["name"] not in
                {GATE, "Signed Vendroid APK", "Encrypt existing signing key for Google Play"}]
    if any(job["conclusion"] != "success" for job in upstream):
        raise ValueError("Validation jobs did not all succeed")
    if any(step["name"] == REPLACEMENT and step["conclusion"] != "skipped"
           for job in upstream for step in job["steps"]):
        raise ReplacedGuest("A Bliss guest was replaced during validation")
    names = {job["name"] for job in upstream}
    if len(names) != len(upstream) or not (VM_JOBS | OTHER_REQUIRED) <= names:
        raise ValueError("Duplicate or incomplete validation matrix")
    # Time the entire path, including the shared native preparation now done in
    # a separate job. The previous single job included that work.
    build_names = {LEGACY_BUILD} if LEGACY_BUILD in names else APK_JOBS | {PREPARE}
    if names & (APK_JOBS | {PREPARE, LEGACY_BUILD}) != build_names:
        raise ValueError("Incomplete or mixed APK build matrix")
    builds = [job for job in upstream if job["name"] in build_names]
    vms = [job for job in upstream if job["name"].startswith(VM_PREFIX)]
    start = run["created_at"]
    result = {
        "id": run["id"], "event": run["event"], "head_sha": run["head_sha"],
        "ready": seconds(start, max(job["completed_at"] for job in upstream)),
        "queue": seconds(start, min(job["started_at"] for job in upstream)),
        "runner": sum(map(duration, upstream)),
        "build": seconds(min(job["started_at"] for job in builds), max(job["completed_at"] for job in builds)),
        "vm": max(map(duration, vms)),
    }
    if not live:
        result["workflow"] = seconds(start, run["updated_at"])
    result["jobs"] = [{
        "name": job["name"], "seconds": duration(job), "offset": seconds(start, job["started_at"]),
        "steps": [{"name": step["name"], "seconds": duration(step)}
                  for step in job["steps"] if step["conclusion"] == "success" and step.get("completed_at")],
    } for job in sorted(upstream, key=duration, reverse=True)]
    # A fast channel used to wait for the slowest APK. Calculate its delay
    # from its own prerequisites, including the shared fixtures on a cold run.
    by_name = {row["name"]: row for row in result["jobs"]}
    for channel in CHANNELS:
        apk = by_name[LEGACY_BUILD if LEGACY_BUILD in names else f"Build test APK ({channel})"]
        ready = max(job["offset"] + job["seconds"] for job in (apk, by_name[FIXTURES]))
        for bus in ("uhci", "xhci"):
            vm = by_name[f"{VM_PREFIX}{channel}, {bus})"]
            vm["wait_after_inputs"] = max(0, vm["offset"] - ready)
    return result


def read_row(directory, bus, job):
    steps = [step for step in job["steps"] if step["conclusion"] == "success" and step.get("completed_at")]
    total = 0
    for path in [directory / "junit.xml", *directory.glob("*-junit.xml")]:
        for suite in ET.parse(path).iter("testsuite"):
            spent = float(suite.get("time"))
            start = datetime.fromisoformat(suite.get("timestamp"))
            end = start + timedelta(seconds=spent)
            if not any(datetime.fromisoformat(step["started_at"]) - CLOCK_SLACK <= start
                       and end <= datetime.fromisoformat(step["completed_at"]) + CLOCK_SLACK for step in steps):
                raise ValueError(f"{directory.name}/{path.name} was not recorded by this run")
            total += spent
    lifecycle = [float(case.get("time")) for case in ET.parse(directory / "junit.xml").iter("testcase")
                 if case.get("name") == LIFECYCLE]
    report = json.loads((directory / "validation/lifecycle.json").read_text(encoding="utf-8"))
    # Each value is the wall time of one BIOS and UEFI pair, not the sum of its two boots.
    pairs = {item["name"]: item["details"]["elapsed_seconds"] for item in report["checkpoints"]
             if item["name"] == LINUX_BOOT or item["name"].startswith("boot-after-")}
    alpine = pairs.pop(LINUX_BOOT, None)
    if len(lifecycle) != 1 or not pairs or (alpine is None) != (bus == "uhci"):
        raise ValueError(f"{directory.name} has incomplete timings")
    cpu = None  # Older runs did not record it.
    if (directory / "cpu.txt").exists():
        model, count = (directory / "cpu.txt").read_text(encoding="utf-8").splitlines()
        cpu = f"{model.partition(':')[2].strip()}, {int(count)} CPUs"
    row = {"job": job["name"], "cpu": cpu, "pytest": round(total, 1), "lifecycle": round(lifecycle[0], 1),
           "grub": round(sum(pairs.values()), 1), "grub_pairs": len(pairs),
           "alpine": alpine if alpine is None else round(alpine, 1),
           "firmware_wait": report.get("firmware_wait_seconds")}
    if "write_seconds" in report:  # Older archives predate per-operation timing.
        writes = report["write_seconds"]
        expected = {name.removeprefix("boot-after-") for name in pairs}
        if (not isinstance(writes, dict) or writes.keys() != expected
                or any(type(t) not in (float, int) or not math.isfinite(t) or t < 0 for t in writes.values())
                or sum(writes.values()) > lifecycle[0] + 0.01):
            raise ValueError(f"{directory.name} has inconsistent write timings")
        row["write_seconds"] = writes
    return row


def read_phases(root, run, jobs, *, tested_commit=None):
    """Read test phases from the downloaded diagnostics of one run, without API calls.

    tested_commit is GITHUB_SHA in CI. For a finished PR run the API gives only the head commit,
    not the merge commit that was tested. Check run IDs and require every pytest
    report to fit inside a step of its own job, including older jobs without IDs.
    """
    if tested_commit is None and run["event"] != "pull_request":
        tested_commit = run["head_sha"]
    rows = {(channel, bus): root / f"qemu-diagnostics-{channel}-{bus}"
            for channel in CHANNELS for bus in ("uhci", "xhci")}
    ids = [directory / "run-id.txt" for directory in rows.values()]
    has_ids = any(path.exists() for path in ids)
    if has_ids and not all(path.is_file() and path.read_text().strip() == str(run["id"]) for path in ids):
        raise ValueError("The diagnostics belong to another run or have incomplete run IDs")
    commits = {(directory / "commit.txt").read_text(encoding="utf-8").strip() for directory in rows.values()}
    commit = commits.pop()
    if commits or not re.fullmatch(r"[0-9a-f]{40}", commit) or tested_commit not in (None, commit):
        raise ValueError("The evidence belongs to another revision")
    by_name = {job["name"]: job for job in jobs}
    return {"commit": commit, "commit_checked": tested_commit is not None, "run_id_checked": has_ids,
            "additive": False,
            "rows": [read_row(directory, bus, by_name[f"{VM_PREFIX}{channel}, {bus})"])
                     for (channel, bus), directory in rows.items()]}


def stats(samples, key):
    values = sorted(sample[key] for sample in samples)
    return statistics.median(values), values[math.ceil(len(values) * 0.9) - 1]


def elapsed(value):
    minutes, seconds = divmod(round(value), 60)
    return f"{minutes}m {seconds:02d}s"


def label(name):
    return re.sub(r"[^\w .()/,+-]", "", name)[:100]


def render_phases(phases):
    lines = ["", "### USB test phases", "",
             "**These times overlap. Do not add them.** Pytest includes the lifecycle test, and firmware boots can "
             "run while other work continues. BIOS and UEFI boot together, so each pair counts once. "
             "On xHCI the lifecycle test can finish before its boots. Firmware wait measures the time still "
             "needed at the next firmware check or module teardown. Compare total pytest time across runs.", "",
             f"Read from the diagnostics of commit {phases['commit'][:12]}."]
    if phases["run_id_checked"]:
        lines[-1] += " All six run IDs match."
    elif not phases["commit_checked"]:
        lines[-1] += " These older PR reports lack run IDs, so only the test times tie them to this run."
    lines.extend(["", "| Job | Runner CPU | All pytest | Lifecycle test | GRUB boot pairs | Alpine boot pair | Firmware wait |",
                  "|---|---|---:|---:|---:|---:|---:|"])
    for row in phases["rows"]:
        alpine = "—" if row["alpine"] is None else elapsed(row["alpine"])
        wait = "—" if row["firmware_wait"] is None else elapsed(row["firmware_wait"])
        lines.append(f"| {label(row['job'])} | {label(row['cpu'] or 'Not recorded')} | {elapsed(row['pytest'])} | "
                     f"{elapsed(row['lifecycle'])} | {elapsed(row['grub'])} ({row['grub_pairs']}) | {alpine} | {wait} |")
    if any("write_seconds" in row for row in phases["rows"]):
        lines.extend(["", "### Lifecycle writes", "",
                      "Measured after the confirmation tap until the success screen, including Android prompts. "
                      "These intervals are part of the lifecycle time above. Only GPT has header repairs.", "",
                      "| Job | Install | Healthy repair | Primary GPT repair | Backup GPT repair | Update |",
                      "|---|---:|---:|---:|---:|---:|"])
        for row in phases["rows"]:
            writes = row.get("write_seconds", {})
            values = [f"{writes[name]:.1f}s" if name in writes else "—" for name in WRITES]
            lines.append(f"| {label(row['job'])} | " + " | ".join(values) + " |")
    return lines


def render(samples, baseline):
    lines = ["## CI performance", "",
             f"{len(samples)} measured run(s) compared with {len(baseline)} baseline runs. "
             "Durations stop when all inputs to the evidence check are ready. "
             "Runner time adds parallel jobs and excludes the evidence check and signing.", "",
             "| Metric | Baseline median | Current median | Current p90 | Speedup |",
             "|---|---:|---:|---:|---:|"]
    for key, title in METRICS.items():
        before, _ = stats(baseline, key)
        current, p90 = stats(samples, key)
        speed = f"{before / current:.2f}×" if current and before else "—"
        lines.append(f"| {title} | {elapsed(before)} | {elapsed(current)} | {elapsed(p90)} | {speed} |")
    if all("workflow" in sample for sample in samples):
        lines.extend(["", f"Completed workflow median including final jobs: {elapsed(stats(samples, 'workflow')[0])}."])
    sample = samples[0]
    longest_wait = max(sample["jobs"], key=lambda job: job.get("wait_after_inputs", -1))
    lines.extend(["", f"### Job timings for run {sample['id']}", "",
                  f"Longest wait after the APK and USB fixtures were ready was "
                  f"{elapsed(longest_wait['wait_after_inputs'])} for {label(longest_wait['name'])}.", "",
                  "| Job | Start after trigger | Duration | Longest step |",
                  "|---|---:|---:|---|"])
    for job in sample["jobs"]:
        longest = max(job["steps"], key=lambda step: step["seconds"], default=None)
        detail = f"{label(longest['name'])} ({elapsed(longest['seconds'])})" if longest else "—"
        lines.append(f"| {label(job['name'])} | {elapsed(job['offset'])} | {elapsed(job['seconds'])} | {detail} |")
    if "phases" in sample:
        lines.extend(render_phases(sample["phases"]))
    return "\n".join(lines) + "\n"


def recent(count):
    runs = api(f"workflows/{WORKFLOW}/runs?per_page=100")["workflow_runs"]
    eligible = [run for run in runs if run["event"] in {"push", "pull_request"}
                and run["conclusion"] == "success" and run["run_attempt"] == 1
                and (run["event"] == "pull_request" or run["head_branch"] == "main")]
    samples = []
    for run in eligible:
        try:
            samples.append(measure(run, job_list(run)))
        except ReplacedGuest:
            continue
        if len(samples) == count:
            return samples
    raise ValueError(f"Only {len(samples)} comparable runs in the most recent 100")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=int, nargs="+", help="Completed Build and test run IDs, newest first")
    mode.add_argument("--recent", type=int, choices=range(1, 21), metavar="N", help="Last N successful PR/main runs")
    mode.add_argument("--live", action="store_true", help="Run in the Actions validation gate")
    parser.add_argument("--evidence", type=Path, metavar="DIR",
                        help="Add test phases from the downloaded diagnostics of this one run")
    parser.add_argument("--output", type=Path, help="Write full job and step timings in seconds")
    parser.add_argument("--save-baseline", type=Path, help="Write compact reference data for review")
    args = parser.parse_args()
    if args.evidence and not args.live and len(args.run or ()) != 1:
        parser.error("--evidence needs --live or exactly one --run")
    if args.live:
        if args.save_baseline or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
            print("Skipping benchmark for a partial rerun.")
            return
        runs = [api(f"runs/{int(os.environ['GITHUB_RUN_ID'])}")]
    else:
        runs = [api(f"runs/{number}") for number in dict.fromkeys(args.run or ())]
    try:
        samples = recent(args.recent) if args.recent else []
    except ValueError as error:
        raise SystemExit(f"Cannot collect comparable runs. {error}.") from None
    for run in runs:
        try:
            jobs = job_list(run)
            samples.append(measure(run, jobs, live=args.live))
        except ValueError as error:
            if args.live and isinstance(error, ReplacedGuest):
                print(f"Skipping benchmark. {error}.")
                return
            raise SystemExit(f"Cannot benchmark run {run['id']}. {error}.") from None
    rejected = None
    if args.evidence:
        try:
            samples[0]["phases"] = read_phases(args.evidence, runs[0], jobs,
                                               tested_commit=os.environ["GITHUB_SHA"] if args.live else None)
        except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as error:
            rejected = f"Test phases rejected: {error}"  # Report the job timings first, then fail.
    if args.output:
        args.output.write_text(json.dumps(samples, indent=2) + "\n", encoding="utf-8")
    if args.save_baseline:
        compact = [{k: v for k, v in sample.items() if k not in ("jobs", "phases")} for sample in samples]
        args.save_baseline.write_text(json.dumps(compact, indent=2) + "\n", encoding="utf-8")
    summary = render(samples, json.loads(BASELINE.read_text(encoding="utf-8")))
    if rejected:
        summary += "\nThe USB test phases were rejected. See the log of this step.\n"
    print(summary)
    if args.live:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(summary)
    if rejected:
        raise SystemExit(rejected)


if __name__ == "__main__":
    main()
