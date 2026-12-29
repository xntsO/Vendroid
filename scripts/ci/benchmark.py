"""Measure GitHub Actions validation using the same end point for live and finished runs."""

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess


WORKFLOW = "build-test-debug.yml"
GATE = "Validate collected evidence"
VM_PREFIX = "Appium tests in QEMU ("
LEGACY_BUILD = "Build optimized, beta, and GPT candidate APKs"
PREPARE = "Prepare checked Android inputs"
CHANNELS = ("stable", "preview", "gpt-candidate")
APK_JOBS = {f"Build test APK ({channel})" for channel in CHANNELS}
VM_JOBS = {f"{VM_PREFIX}{channel}, {bus})" for channel in CHANNELS for bus in ("uhci", "xhci")}
OTHER_REQUIRED = {"Unit tests, lint, and debug build", "Verify disk inspector and build boot probe",
                  "Verify third-party source for releases"}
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
    names = {job["name"] for job in upstream}
    if len(names) != len(upstream) or not VM_JOBS | OTHER_REQUIRED <= names:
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
    return result


def stats(samples, key):
    values = sorted(sample[key] for sample in samples)
    return statistics.median(values), values[math.ceil(len(values) * 0.9) - 1]


def elapsed(value):
    minutes, seconds = divmod(round(value), 60)
    return f"{minutes}m {seconds:02d}s"


def label(name):
    return re.sub(r"[^\w .()/,+-]", "", name)[:100]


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
    lines.extend(["", f"### Job timings for run {sample['id']}", "",
                  "| Job | Start after trigger | Duration | Longest step |",
                  "|---|---:|---:|---|"])
    for job in sample["jobs"]:
        longest = max(job["steps"], key=lambda step: step["seconds"], default=None)
        detail = f"{label(longest['name'])} ({elapsed(longest['seconds'])})" if longest else "—"
        lines.append(f"| {label(job['name'])} | {elapsed(job['offset'])} | {elapsed(job['seconds'])} | {detail} |")
    return "\n".join(lines) + "\n"


def recent(count):
    runs = api(f"workflows/{WORKFLOW}/runs?per_page=100")["workflow_runs"]
    eligible = [run for run in runs if run["event"] in {"push", "pull_request"}
                and run["conclusion"] == "success" and run["run_attempt"] == 1
                and (run["event"] == "pull_request" or run["head_branch"] == "main")]
    if len(eligible) < count:
        raise ValueError(f"Only {len(eligible)} comparable runs in the most recent 100")
    return eligible[:count]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=int, nargs="+", help="Completed Build and test run IDs, newest first")
    mode.add_argument("--recent", type=int, choices=range(1, 21), metavar="N", help="Last N successful PR/main runs")
    mode.add_argument("--live", action="store_true", help="Run in the Actions validation gate")
    parser.add_argument("--output", type=Path, help="Write full job and step timings in seconds")
    parser.add_argument("--save-baseline", type=Path, help="Write compact reference data for review")
    args = parser.parse_args()
    if args.live:
        if args.save_baseline or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
            print("Skipping benchmark for a partial rerun.")
            return
        runs = [api(f"runs/{int(os.environ['GITHUB_RUN_ID'])}")]
    elif args.run:
        runs = [api(f"runs/{number}") for number in dict.fromkeys(args.run)]
    else:
        runs = recent(args.recent)
    samples = [measure(run, job_list(run), live=args.live) for run in runs]
    if args.output:
        args.output.write_text(json.dumps(samples, indent=2) + "\n", encoding="utf-8")
    if args.save_baseline:
        compact = [{k: v for k, v in sample.items() if k != "jobs"} for sample in samples]
        args.save_baseline.write_text(json.dumps(compact, indent=2) + "\n", encoding="utf-8")
    summary = render(samples, json.loads(BASELINE.read_text(encoding="utf-8")))
    print(summary)
    if args.live:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(summary)


if __name__ == "__main__":
    main()
