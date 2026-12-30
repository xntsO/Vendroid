import appium.webdriver
import re
import time
from contextlib import contextmanager
from appium.webdriver.common.appiumby import AppiumBy
from pathlib import Path
from selenium.common import (
    ElementNotVisibleException,
    NoSuchElementException,
    StaleElementReferenceException,
)
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.support.wait import WebDriverWait
from typing import Any

# One accessibility read can span a four-second Bliss render stall. This
# bounds required controls without adding a sleep when the first poll works.
CONTROL_TIMEOUT_SECONDS = 15


def execute_script(driver: appium.webdriver.Remote, script: str, *args: Any) -> Any:
    return driver.execute_script(script, *args)


def start_android_session(*, options, client_config):
    """Bliss can take longer than the Android driver's fixed five seconds to start its helper."""
    try:
        return appium.webdriver.Remote(options=options, client_config=client_config)
    except WebDriverException as error:
        if "Appium Settings app is not running after 5000ms" not in str(error):
            raise
        print("Appium Settings did not start in five seconds. Retrying session setup once.")
    return appium.webdriver.Remote(options=options, client_config=client_config)


def capture_failure_screen(driver, evidence_dir, name):
    destination = Path(evidence_dir) / "failure-screens"
    for suffix, capture in (
        ("xml", lambda path: path.write_text(driver.page_source, encoding="utf-8")),
        ("png", lambda path: driver.save_screenshot(str(path))),
    ):
        try:
            destination.mkdir(parents=True, exist_ok=True)
            capture(destination / f"{name}.{suffix}")
        except Exception as error:
            # Diagnostics must not replace the original test failure.
            print(f"Could not capture failure {suffix}: {error}")


def get_wait(
    driver: appium.webdriver.Remote,
    timeout: float = CONTROL_TIMEOUT_SECONDS,
    *,
    poll_frequency: float = 0.5,
) -> WebDriverWait:
    """

    :rtype: object
    """
    return WebDriverWait(
        driver,
        timeout,
        poll_frequency=poll_frequency,
        ignored_exceptions=(
            ElementNotVisibleException,
            NoSuchElementException,
            StaleElementReferenceException,
        ),
    )


def wait_for_element(
    driver: appium.webdriver.Remote,
    xpath: str,
    timeout: float = CONTROL_TIMEOUT_SECONDS,
    *,
    poll_frequency: float = 0.5,
) -> appium.webdriver.WebElement:
    wait = get_wait(driver, timeout, poll_frequency=poll_frequency)
    return wait.until(
        lambda x: x.find_element(
            by=AppiumBy.XPATH,
            value=xpath,
        )
    )


def get_adb_udid(driver: appium.webdriver.Remote) -> str:
    return driver.capabilities["deviceUDID"]


@contextmanager
def guest_usb_attachment(logcat: Path | None, timeout: float = 30, *, during_probe=None):
    """Wait for Bliss to publish this hotplug, even if the old address lingered after QMP detach."""
    offset = logcat.stat().st_size if logcat else 0
    yield
    if logcat:
        deadline = time.monotonic() + timeout
        with logcat.open("rb") as stream:
            while True:
                # A log line may span reads. Ignore all entries before this attachment.
                stream.seek(offset)
                added = re.search(
                    rb"UsbHostManager:\s+Added device UsbDevice\[mName=(/dev/bus/usb/\d+/\d+),"
                    rb"[^\n]*?mProductName=QEMU USB HARDDRIVE,",
                    stream.read(),
                )
                if added:
                    print(f"Android attached {added[1].decode()}")
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Android did not announce the new QEMU USB drive in {logcat}")
                time.sleep(0.25)
    # Keep the full probe interval before we select a drive. After a confirmed
    # attach the app can restart during this interval without touching the USB.
    if logcat and during_probe:
        started = time.monotonic()
        during_probe()
        overlap = min(time.monotonic() - started, 3)
        print(f"App restart overlapped {overlap:.3f}s of USB probing")
        if overlap < 3:
            time.sleep(3 - overlap)
    else:
        time.sleep(3)
        if during_probe:
            during_probe()


def run_adb_command(
    driver: appium.webdriver.Remote,
    command: str,
    *args: str,
    include_stderr: bool = True,
    timeout: float = 5,
) -> dict:
    """
    Run an adb command on the device.

    :param driver: The Appium driver instance.
    :param command: The adb command to run.
    :param args: Additional arguments for the adb command.
    :param include_stderr: Whether to include stderr in the output.
    :param timeout: Timeout for the adb command.
    :return: The result of the adb command.
    """

    result = execute_script(
        driver,
        "mobile: shell",
        {
            "command": command,
            "args": args,
            "includeStderr": include_stderr,
            "timeout": timeout * 1000,
        },
    )
    if not result:
        raise RuntimeError("Failed to run adb command")
    return result


def hide_touch_indicators(driver, originals):
    """Save each setting before changing it so even a partial setup can be restored."""
    for name in ("pointer_location", "show_touches"):
        originals[name] = run_adb_command(driver, "settings", "get", "system", name)["stdout"].strip()
        run_adb_command(driver, "settings", "put", "system", name, "0")


def restore_touch_indicators(driver, originals):
    errors = []
    for name, value in originals.items():
        try:
            if value == "null":
                run_adb_command(driver, "settings", "delete", "system", name)
            else:
                run_adb_command(driver, "settings", "put", "system", name, value)
        except Exception as error:
            errors.append(f"{name} restore failed: {type(error).__name__}")
    return errors


# threadtime format: "MM-DD HH:MM:SS.mmm  PID  TID LEVEL TAG: msg"
_LOGCAT_PID = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+(\d+)\s+\d+\s+\S")


def write_app_filtered_logcat(full_log: Path, out_log: Path, package: str) -> None:
    """
    Write a copy of a full threadtime logcat containing only lines relevant to the app:
    its own log lines (matched by PID, discovered from "Start proc <pid>:<package>"
    lines, which also covers clearApp/restarts) and any line naming the package.

    Native crash tombstones are logged by debuggerd under the crash_dump PID, not the
    app's, so they can't be matched by PID. Instead, each contiguous block of "F DEBUG"
    tombstone lines is kept as a whole iff the block references the package — this keeps
    the full backtrace (including non-package frames) while excluding unrelated system
    crashes (e.g. media.swcodec aborting on boot).
    """
    start_proc = re.compile(r"Start proc (\d+):" + re.escape(package))
    text = full_log.read_text(errors="replace")
    app_pids = set(start_proc.findall(text))

    out: list[str] = []
    block: list[str] = []

    def flush_block() -> None:
        if block and any(package in line for line in block):
            out.extend(block)
        block.clear()

    block_pid: str | None = None
    for line in text.splitlines(keepends=True):
        m = _LOGCAT_PID.match(line)
        if " F DEBUG " in line:  # native tombstone line (debuggerd, Fatal level, tag DEBUG)
            pid = m.group(1) if m else None
            if block and pid != block_pid:  # new tombstone (different process)
                flush_block()
            block_pid = pid
            block.append(line)
            continue
        flush_block()
        if (m and m.group(1) in app_pids) or package in line:
            out.append(line)
    flush_block()

    out_log.write_text("".join(out))


# logcat threadtime format: "MM-DD HH:MM:SS.mmm  PID  TID  P  TAG: message"
_LOGCAT_FULL = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+\d+\s+\d+\s+([VDIWEF])\s+([^:]*?):\s?(.*)$")

# Tags that are pure environment noise on these emulator/CI runs. Substring match on
# the tag, case-insensitive.
_NOISE_TAGS = (
    "audiosystem-jni", "audiomanager", "as.audioservice", "audioflinger",
    "c2store", "ccodec", "ccodecconfig", "ccodecbuffers", "codec2",
    "mediaswcodec", "mediacodec", "bufferpoolaccessor",
    "thermal", "compatibilityinfo", "compatibilitychangereporter",
    "providerscache", "carriersvcbindhelper", "openglrenderer",
    "connectivityservice", "ethernetnetworkfactory", "networkfactory",
    "phoneswitcher", "windowmanager", "inputmanager-jni", "bpbinder",
    "ringtoneplayer", "nlservice", "b/260135164",
    "mediaprovider", "parcel", "ashmem", "taskpersister",
    "bptransactioncompletedlistener", "activitytaskmanager", "activitymanager",
    "gms", "appsfilter",
    # graphics / vsync noise that survives app-scoped filtering
    "egl-main", "choreographer", "frameevents", "colorutils",
    "hidlservicemanagement", "trafficstats", "usagestatsservice",
)

# Lines this strong always survive filtering, even with a noisy tag, and are never
# dropped by the byte budget — this is the crash signal we care about.
_ALWAYS_KEEP = re.compile(
    r"sigsegv|fatal signal|libusb|libaums|jahnen|backtrace|app died|"
    r"androidruntime|has died|\bF DEBUG\b|tombstone",
    re.IGNORECASE,
)


def denoise_logcat(text: str, max_bytes: int = 20000) -> str:
    """
    Denoise a threadtime logcat so a small LLM can ingest it: keep the signal (errors,
    fatals, app crashes), drop the audio/codec/compat firehose, collapse consecutive
    duplicates and truncate to a byte budget (default ~6K tokens). Crash/backtrace
    lines are always emitted in full regardless of the budget.

    Intended as a thin second pass after write_app_filtered_logcat (the pid-scoped
    filter), but works on any logcat. Lossy on purpose — the full logs remain alongside.
    """
    # Pass 1: keep signal lines, collapse consecutive duplicates, tag each as "critical"
    # (the crash/backtrace) or "normal". The crash happens late in the file, so plain
    # top-down truncation would drop it — instead we guarantee criticals in pass 2.
    kept: list[tuple[str, bool]] = []
    prev_key = None
    dup = 0

    def flush_dup() -> None:
        nonlocal dup
        if dup > 1 and kept:
            kept.append((f"    ... (x{dup} repeated)\n", kept[-1][1]))
        dup = 0

    for line in text.splitlines(keepends=True):
        critical = bool(_ALWAYS_KEEP.search(line))
        m = _LOGCAT_FULL.match(line)
        if m:
            prio, tag, msg = m.group(1), m.group(2), m.group(3)
            if not critical:
                if any(n in tag.strip().lower() for n in _NOISE_TAGS):
                    continue
                if prio not in ("E", "F", "W"):
                    continue
            key = (tag.strip(), msg.strip())
        else:
            if not critical:  # non-threadtime banner lines: only if they carry signal
                continue
            key = ("_raw", line.strip())

        if key == prev_key:
            dup += 1
            continue
        flush_dup()
        prev_key = key
        kept.append((line, critical))
    flush_dup()

    # Pass 2: always emit criticals; fill the remaining budget with normals in order.
    budget = max_bytes - sum(len(t) for t, c in kept if c)
    out: list[str] = []
    truncated = False
    for line, critical in kept:
        if critical:
            out.append(line)
        elif budget - len(line) >= 0:
            out.append(line)
            budget -= len(line)
        else:
            truncated = True
    if truncated:
        out.append("\n[... non-critical lines truncated to byte budget; "
                   "crash/backtrace lines retained in full ...]\n")
    return "".join(out)
