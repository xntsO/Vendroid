"""Exercise immediate image-node reuse against real QEMU, without Android."""

import hashlib
from pathlib import Path
import subprocess
import tempfile
import time

from vendroid.qemu import QEMUController


def main():
    with tempfile.TemporaryDirectory(prefix="vendroid-qmp-check-") as directory:
        root = Path(directory)
        disk = root / "usb.img"
        with disk.open("wb") as output:
            output.write(b"Vendroid QMP lifecycle regression\n")
            output.truncate(8 * 1024 * 1024)
        before = hashlib.sha256(disk.read_bytes()).hexdigest()
        qmp, monitor = root / "qmp.sock", root / "monitor.sock"
        with (root / "qemu.log").open("w+") as log:
            process = subprocess.Popen([
                "qemu-system-x86_64", "-no-user-config", "-nodefaults",
                "-machine", "pc", "-accel", "tcg", "-m", "128",
                "-display", "none", "-S", "-nic", "none",
                "-device", "qemu-xhci,id=xhci", "-device", "ich9-usb-uhci1,id=uhci",
                "-qmp", f"unix:{qmp},server=on,wait=off",
                "-monitor", f"unix:{monitor},server=on,wait=off",
            ], stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 10
                while not (qmp.exists() and monitor.exists()):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("QEMU did not expose its control sockets")
                    time.sleep(0.05)
                with QEMUController(str(qmp), str(monitor)) as controller:
                    for bus in ("uhci.0", "xhci.0"):
                        for _ in range(25):
                            controller.add_managed_usb_drive("reuse-usb", file=disk, bus=bus)
                            controller.detach_usb_drive("reuse-usb", managed_node=True)
                    # Exercise multi-LUN usb-bot card reader attach/detach (empty CD slot on LUN 0,
                    # writable card on LUN 1, write-protected card on LUN 2).
                    readonly_disk = root / "readonly.img"
                    with readonly_disk.open("wb") as output:
                        output.write(b"Read-only SD fixture\n")
                        output.truncate(4 * 1024 * 1024)
                    ro_before = hashlib.sha256(readonly_disk.read_bytes()).hexdigest()
                    slots = [
                        {"lun": 0, "driver": "scsi-cd"},
                        {"lun": 1, "file": disk},
                        {"lun": 2, "file": readonly_disk, "read_only": True},
                    ]
                    # Fail after creating both image nodes. The same reader,
                    # IDs and files must be reusable immediately afterwards.
                    try:
                        controller.add_managed_usb_card_reader(
                            "card-reader", bus="xhci.0",
                            slots=[*slots, {"lun": 3, "file": root / "missing-card.img"}],
                        )
                    except Exception as error:
                        if "missing-card.img" not in str(error):
                            raise
                    else:
                        raise AssertionError("QEMU accepted a missing slot image")
                    for _ in range(5):
                        controller.add_managed_usb_card_reader("card-reader", bus="xhci.0", slots=slots)
                        controller.detach_usb_card_reader("card-reader", luns_with_media=[1, 2])
                    assert hashlib.sha256(readonly_disk.read_bytes()).hexdigest() == ro_before
                assert hashlib.sha256(disk.read_bytes()).hexdigest() == before
                print("Passed 50 immediate USB detach/reattach cycles and 5 multi-LUN usb-bot cycles")
            except BaseException:
                log.flush()
                log.seek(0)
                print(log.read())
                raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    main()
