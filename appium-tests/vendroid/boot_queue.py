"""Overlap Android work with one paired BIOS/UEFI boot at a time."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from vendroid.disk_validation import mounted_data_partition
from vendroid.validation_profiles import LIFECYCLE_BYTES
from vendroid.firmware_validation import (
    _check_detached_disk, prepare_linux_boot_files, verify_firmware_boot, verify_linux_boot,
)


def _sha256(image: Path):
    with image.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class BootQueue:
    """Accept only the small lifecycle disk after confirmed QMP/loop detachment.

    The caller may reattach it as soon as submit returns. No worker touches that
    disk, the Appium driver or the lifecycle report. Only the main test records
    completed results. One worker bounds the firmware guests to two per runner.
    """

    def __init__(self, image: Path, evidence: Path):
        self.image = image
        self.evidence = evidence
        self.pending = {}
        self.cancel = threading.Event()
        self.collected = False

    def __enter__(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="vendroid-checkpoints-")
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="firmware")
        return self

    def __exit__(self, exc_type, *_):
        self.cancel.set()
        try:
            self.worker.shutdown(wait=True, cancel_futures=True)
        finally:
            self.scratch.cleanup()
        if exc_type is None and self.pending and not self.collected:
            raise RuntimeError("Firmware results must be collected before validation passes")

    def submit(self, name: str, directory: str, *, linux_iso: Path | None = None):
        # Limit even an accidental call with the sparse 3 TiB policy fixture.
        if self.collected or name in self.pending or len(self.pending) >= 6:
            raise ValueError(f"Duplicate or unexpected boot checkpoint: {name}")
        for task in self.pending.values():
            if task.done():
                task.result()  # Stop before another write if an earlier boot failed.

        started = time.monotonic()
        _check_detached_disk(self.image)
        size = self.image.stat().st_size
        if size > max(LIFECYCLE_BYTES.values()):
            raise ValueError("Only lifecycle disks up to 1 GiB can be queued")
        clone = Path(self.scratch.name) / f"{len(self.pending)}.img"
        subprocess.run(["cp", "--reflink=auto", "--sparse=always", "--", self.image, clone], check=True)
        source_hash, copy_hash = _sha256(self.image), _sha256(clone)
        if copy_hash != source_hash:
            raise ValueError(f"Firmware copy SHA-256 mismatch at {name}")
        verify = verify_firmware_boot
        if linux_iso is not None:
            # Inject only the test fixture into the verified post-install copy.
            # The original keeps its GRUB probe and user files for repair.
            with mounted_data_partition(clone, writable=True) as root:
                prepare_linux_boot_files(root, linux_iso)
            verify = verify_linux_boot
        checkpoint = {"name": name, "source_sha256": source_hash, "copy_sha256": copy_hash,
                      "image_bytes": size, "preparation_seconds": round(time.monotonic() - started, 3)}

        def boot():
            try:
                if self.cancel.is_set():
                    raise RuntimeError("Earlier firmware validation failed")
                report = verify(clone, self.evidence / directory, checkpoint=checkpoint, cancel=self.cancel)
                if report.get("passed") is not True:
                    raise RuntimeError(f"Firmware failed at {name}")
                return report
            except BaseException:
                self.cancel.set()
                raise
            finally:
                clone.unlink(missing_ok=True)

        self.pending[name] = self.worker.submit(boot)

    def results(self) -> dict[str, dict]:
        reports = {name: task.result() for name, task in self.pending.items()}
        self.collected = True
        return reports
