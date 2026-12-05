"""Stdlib-only synthetic image tests; no Appium, QEMU, mounts, or sudo.

CI: python -m unittest discover -s tests -p test_disk_validation.py
or: python -m pytest tests/test_disk_validation.py
Run from appium-tests. Fixtures encode disk structures directly, independently
of the Android formatter and partition writer.
"""

from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
import lzma
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest import mock
import uuid
import zlib


# Load just the helper so this suite never imports application/device fixtures.
_spec = importlib.util.spec_from_file_location(
    "vendroid_disk_validation",
    Path(__file__).resolve().parents[1] / "vendroid" / "disk_validation.py",
)
dv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dv)

SECTOR = 512
TOTAL = 81920
DATA_START = 2048
DATA_LENGTH = 8192
EFI_START = DATA_START + DATA_LENGTH
EFI_LENGTH = 65536
ROOT_CLUSTER = 5
ROOT_OFFSET = (DATA_START + 32 + (ROOT_CLUSTER - 2) * 8) * SECTOR
LABEL = "TOOLS-\u6d4b"
BASIC_GUID = uuid.UUID("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7").bytes_le
DISK_GUID = uuid.UUID("12345678-1234-4abc-8def-123456789abc").bytes_le


def put(path, offset, data):
    with path.open("r+b") as disk:
        disk.seek(offset)
        disk.write(data)


def take(path, offset, length):
    with path.open("rb") as disk:
        disk.seek(offset)
        return disk.read(length)


def header_crc(header):
    header = bytearray(header)
    length = struct.unpack_from("<I", header, 12)[0]
    struct.pack_into("<I", header, 16, 0)
    struct.pack_into("<I", header, 16, zlib.crc32(header[:length]))
    return header


def gpt_header(lba, other, table_lba, table):
    header = bytearray(SECTOR)
    header[:8] = b"EFI PART"
    struct.pack_into("<IIIIQQQQ", header, 8, 0x10000, 92, 0, 0,
                     lba, other, 34, TOTAL - 34)
    header[56:72] = DISK_GUID
    struct.pack_into("<QIII", header, 72, table_lba, 128, 128, zlib.crc32(table))
    return header_crc(header)


def gpt_table():
    table = bytearray(16384)
    for index, (start, length, name, attrs) in enumerate((
        (DATA_START, DATA_LENGTH, "Ventoy", 0),
        (EFI_START, EFI_LENGTH, "VTOYEFI", 1 << 63),
    )):
        offset = index * 128
        table[offset:offset + 16] = BASIC_GUID
        table[offset + 16:offset + 32] = uuid.UUID(int=index + 10).bytes_le
        struct.pack_into("<QQQ", table, offset + 32, start, start + length - 1, attrs)
        encoded = name.encode("utf-16le")
        table[offset + 56:offset + 56 + len(encoded)] = encoded
    return table


def write_gpt(path, primary=None, backup=None):
    primary = gpt_table() if primary is None else primary
    backup = primary if backup is None else backup
    put(path, 2 * SECTOR, primary)
    put(path, (TOTAL - 33) * SECTOR, backup)
    put(path, SECTOR, gpt_header(1, TOTAL - 1, 2, primary))
    put(path, (TOTAL - 1) * SECTOR, gpt_header(TOTAL - 1, 1, TOTAL - 33, backup))


def checksum_region(region):
    """Fixture implementation of the exFAT rotate-right checksum."""
    checksum = 0
    for index in range(11 * SECTOR):
        if index in (106, 107, 112):
            continue
        checksum = ((checksum // 2) + (0x80000000 if checksum % 2 else 0) + region[index]) % (1 << 32)
    region[11 * SECTOR:] = struct.pack("<I", checksum) * 128
    return region


def exfat_region():
    region = bytearray(12 * SECTOR)
    region[:11] = b"\xeb\x76\x90EXFAT   "
    struct.pack_into("<QQIIIIIIHH", region, 64, DATA_START, DATA_LENGTH,
                     24, 8, 32, 1020, ROOT_CLUSTER, 0xABCD1234, 0x100, 0)
    region[108:113] = bytes([9, 3, 1, 0x80, 0])
    for sector in range(9):
        region[sector * SECTOR + 510:sector * SECTOR + 512] = b"\x55\xaa"
    return checksum_region(region)


def label_entry(label=LABEL):
    entry = bytearray(32)
    encoded = label.encode("utf-16le")
    entry[0:2] = bytes([0x83, len(encoded) // 2])
    entry[2:2 + len(encoded)] = encoded
    return entry


def make_image(path, style="gpt"):
    with path.open("wb") as disk:
        disk.truncate(TOTAL * SECTOR)
    mbr = bytearray(SECTOR)
    mbr[384:400] = bytes(range(16))
    mbr[440:444] = b"\x12\x34\x56\x78"
    mbr[510:512] = b"\x55\xaa"
    if style == "gpt":
        struct.pack_into("<B3xB3xII", mbr, 446, 0, 0xEE, 1, TOTAL - 1)
    else:
        struct.pack_into("<B3xB3xII", mbr, 446, 0x80, 0x07, DATA_START, DATA_LENGTH)
        struct.pack_into("<B3xB3xII", mbr, 462, 0, 0xEF, EFI_START, EFI_LENGTH)
    put(path, 0, mbr)
    if style == "gpt":
        write_gpt(path)
    write_exfat_volume(path)
    return path


def write_exfat_volume(path, length=DATA_LENGTH):
    """Write the fixture exFAT volume at DATA_START, sized to its partition."""
    region = exfat_region()
    if length != DATA_LENGTH:
        struct.pack_into("<Q", region, 72, length)
        checksum_region(region)
    put(path, DATA_START * SECTOR, region)
    put(path, (DATA_START + 12) * SECTOR, region)
    fat = bytearray(8 * SECTOR)
    struct.pack_into("<II", fat, 0, 0xFFFFFFF8, 0xFFFFFFFF)
    struct.pack_into("<I", fat, ROOT_CLUSTER * 4, 0xFFFFFFFF)
    put(path, (DATA_START + 24) * SECTOR, fat)
    # Label is not the first root entry. Deleted labels must be ignored.
    root = bytearray(8 * SECTOR)
    root[0], root[32], root[64] = 0x81, 0x82, 0x03
    root[96:128] = label_entry()
    put(path, ROOT_OFFSET, root)
    return path


def make_archive(path, *, core_length=2047 * SECTOR, efi_length=EFI_LENGTH * SECTOR,
                 duplicate=False, missing=False, symlink=False, bad_xz=False,
                 prefix="./"):
    boot = bytearray(b"B" * SECTOR)
    boot[510:512] = b"\x55\xaa"
    members = [("boot/boot.img", bytes(boot)),
               ("boot/core.img.xz", b"not xz" if bad_xz else lzma.compress(b"C" * core_length))]
    if not missing:
        members.append(("ventoy/ventoy.disk.img.xz", lzma.compress(b"E" * efi_length)))
    if duplicate:
        members.append(members[0])
    with tarfile.open(path, "w:gz") as bundle:
        for suffix, data in members:
            member = tarfile.TarInfo(prefix + "ventoy-1.1.15/" + suffix)
            member.size = len(data)
            if symlink and suffix == "boot/boot.img":
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
                member.size = 0
                bundle.addfile(member)
            else:
                bundle.addfile(member, io.BytesIO(data))
    return path


class ImageInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / "disk.img"

    def assert_invalid(self, message, style="gpt"):
        with self.assertRaisesRegex(ValueError, message):
            dv.inspect_image(self.image, style)

    def test_both_styles_return_stable_json_metadata(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style):
                make_image(self.image, style)
                result = dv.inspect_image(self.image, style)
                self.assertEqual(json.loads(json.dumps(result)), result)
                self.assertEqual(result, dv.image_snapshot(self.image, style))
                self.assertEqual(result["partitions"][0]["start_lba"], DATA_START)
                self.assertEqual(result["partitions"][1]["end_lba"], EFI_START + EFI_LENGTH - 1)
                self.assertEqual(result["identity"]["ventoy_uuid"], bytes(range(16)).hex())
                self.assertEqual(result["identity"]["mbr_disk_signature"], "12345678")
                self.assertEqual(result["exfat"]["label"], LABEL)
                self.assertEqual(result["exfat"]["cluster_size"], 4096)
                self.assertEqual(result["exfat"]["volume_serial"], 0xABCD1234)
                self.assertEqual(result["reserved_bytes"],
                                 (TOTAL - EFI_START - EFI_LENGTH - (33 if style == "gpt" else 0)) * SECTOR)
                if style == "gpt":
                    for copy in ("primary", "backup"):
                        metadata = result["gpt"][copy]
                        self.assertEqual(metadata["header_crc32"], metadata["computed_header_crc32"])
                        self.assertEqual(metadata["table_crc32"], metadata["computed_table_crc32"])

    def test_rejects_directories_devices_symlinks_and_misalignment(self):
        with self.assertRaisesRegex(ValueError, "regular file"):
            dv.inspect_image(self.root, "gpt")
        make_image(self.image)
        with self.image.open("ab") as disk:
            disk.write(b"!")
        self.assert_invalid("aligned")
        self.image.write_bytes(b"\0" * 512)
        self.assert_invalid("geometry")
        if os.name == "posix":
            with self.assertRaisesRegex(ValueError, "regular file"):
                dv.inspect_image("/dev/null", "gpt")
            link = self.root / "link.img"
            link.symlink_to(self.image)
            with self.assertRaisesRegex(ValueError, "regular file"):
                dv.inspect_image(link, "gpt")

    def test_style_and_boot_signature(self):
        make_image(self.image)
        self.assert_invalid("expected_style", "other")
        self.assert_invalid("style", "mbr")
        put(self.image, 510, b"\0\0")
        self.assert_invalid("signature")

    def test_protective_mbr_coverage_and_hybrid_entries(self):
        make_image(self.image)
        put(self.image, 458, struct.pack("<I", TOTAL - 2))
        self.assert_invalid("protective MBR")
        make_image(self.image)
        put(self.image, 462, struct.pack("<B3xB3xII", 0, 7, 100, 20))
        self.assert_invalid("protective MBR")

    def test_each_gpt_header_and_table_crc_is_checked(self):
        for name, lba, table_lba in (("primary", 1, 2), ("backup", TOTAL - 1, TOTAL - 33)):
            for field, offset in (("header", lba * SECTOR + 16), ("table", table_lba * SECTOR + 60)):
                with self.subTest(copy=name, field=field):
                    make_image(self.image)
                    byte = take(self.image, offset, 1)[0]
                    put(self.image, offset, bytes([byte ^ 1]))
                    self.assert_invalid(f"{name} GPT {field} CRC")

    def test_checks_header_geometry_even_with_valid_crc(self):
        for name, lba in (("primary", 1), ("backup", TOTAL - 1)):
            for field, value, fmt in ((24, 10, "<Q"), (32, 10, "<Q"), (40, 35, "<Q"),
                                      (48, TOTAL - 10, "<Q"), (72, 100, "<Q"),
                                      (80, 0xFFFFFFFF, "<I"), (84, 256, "<I")):
                with self.subTest(copy=name, field=field):
                    make_image(self.image)
                    header = bytearray(take(self.image, lba * SECTOR, SECTOR))
                    struct.pack_into(fmt, header, field, value)
                    put(self.image, lba * SECTOR, header_crc(header))
                    self.assert_invalid("geometry")

    def test_individually_valid_gpt_copies_must_agree(self):
        make_image(self.image)
        table = gpt_table()
        table[56:58] = "X".encode("utf-16le")
        write_gpt(self.image, backup=table)
        self.assert_invalid("tables disagree")
        make_image(self.image)
        header = bytearray(take(self.image, (TOTAL - 1) * SECTOR, SECTOR))
        header[56] ^= 1
        put(self.image, (TOTAL - 1) * SECTOR, header_crc(header))
        self.assert_invalid("GUIDs disagree")

    def test_gpt_partition_bounds_overlap_and_identity(self):
        cases = ((32, "<Q", 33, "outside"), (40, "<Q", EFI_START, "overlap"),
                 (128 + 40, "<Q", TOTAL - 1, "outside"),
                 (128 + 48, "<Q", 0, "metadata"))
        for offset, fmt, value, error in cases:
            with self.subTest(offset=offset):
                make_image(self.image)
                table = gpt_table()
                struct.pack_into(fmt, table, offset, value)
                write_gpt(self.image, primary=table)
                self.assert_invalid(error)
        make_image(self.image)
        table = gpt_table()
        table[144:160] = table[16:32]
        write_gpt(self.image, primary=table)
        self.assert_invalid("duplicate")

    def test_mbr_partition_bounds_overlap_and_types(self):
        for offset, value, error in ((470, DATA_START + 1, "overlap"),
                                      (474, TOTAL, "outside"), (458, 0, "Invalid MBR")):
            with self.subTest(offset=offset):
                make_image(self.image, "mbr")
                put(self.image, offset, struct.pack("<I", value))
                self.assert_invalid(error, "mbr")
        make_image(self.image, "mbr")
        put(self.image, 450, b"\x0f")
        self.assert_invalid("Extended", "mbr")

    def test_exfat_checks_both_boot_checksums(self):
        for name, base in (("main", DATA_START), ("backup", DATA_START + 12)):
            with self.subTest(copy=name):
                make_image(self.image)
                put(self.image, base * SECTOR + 200, b"x")
                self.assert_invalid(f"{name} exFAT boot checksum")

    def test_exfat_rejects_valid_checksum_with_invalid_geometry(self):
        for offset, value, fmt in ((64, DATA_START + 1, "<Q"), (72, DATA_LENGTH + 1, "<Q"),
                                   (80, 1, "<I"), (84, 0, "<I"), (88, DATA_LENGTH, "<I"),
                                   (92, 0, "<I"), (96, 2000, "<I"), (108, 12, "<B"),
                                   (109, 30, "<B"), (110, 2, "<B")):
            with self.subTest(offset=offset):
                make_image(self.image)
                region = exfat_region()
                struct.pack_into(fmt, region, offset, value)
                checksum_region(region)
                for base in (DATA_START, DATA_START + 12):
                    put(self.image, base * SECTOR, region)
                self.assert_invalid("exFAT")

    def test_mutable_exfat_flags_and_usage_do_not_change_snapshot(self):
        make_image(self.image)
        baseline = dv.inspect_image(self.image, "gpt")
        put(self.image, DATA_START * SECTOR + 106, b"\x02")
        put(self.image, DATA_START * SECTOR + 112, b"\x25")
        self.assertEqual(baseline, dv.inspect_image(self.image, "gpt"))

    def test_label_can_live_in_second_root_cluster(self):
        make_image(self.image)
        put(self.image, ROOT_OFFSET, b"\x03" + b"\0" * 31)
        put(self.image, ROOT_OFFSET, (b"\x03" + b"\0" * 31) * 128)
        put(self.image, (DATA_START + 24) * SECTOR + ROOT_CLUSTER * 4, struct.pack("<I", 7))
        put(self.image, (DATA_START + 24) * SECTOR + 7 * 4, struct.pack("<I", 0xFFFFFFFF))
        put(self.image, (DATA_START + 32 + (7 - 2) * 8) * SECTOR, label_entry("SECOND"))
        self.assertEqual(dv.inspect_image(self.image, "gpt")["exfat"]["label"], "SECOND")

    def test_root_chain_cycles_and_bad_label_fail(self):
        make_image(self.image)
        put(self.image, ROOT_OFFSET, (b"\x03" + b"\0" * 31) * 128)
        put(self.image, (DATA_START + 24) * SECTOR + ROOT_CLUSTER * 4, struct.pack("<I", ROOT_CLUSTER))
        self.assert_invalid("cyclic")
        make_image(self.image)
        put(self.image, ROOT_OFFSET + 97, b"\x0c")
        self.assert_invalid("label")

    def test_inspection_reads_only_metadata(self):
        make_image(self.image)
        original = dv._read
        spans = []

        def measured(disk, offset, length):
            spans.append((offset, length))
            return original(disk, offset, length)

        with mock.patch.object(dv, "_read", side_effect=measured):
            dv.inspect_image(self.image, "gpt")
        self.assertLess(sum(length for _, length in spans), 64 * 1024)
        self.assertLessEqual(max(length for _, length in spans), 16384)
        self.assertFalse(any(EFI_START * SECTOR <= offset < (EFI_START + EFI_LENGTH) * SECTOR
                             for offset, _ in spans))

    def test_damage_changes_exactly_one_crc_byte_and_refuses_second_damage(self):
        for which, lba in (("primary", 1), ("backup", TOTAL - 1)):
            with self.subTest(which=which):
                make_image(self.image)
                before = dv.inspect_image(self.image, "gpt")
                header = take(self.image, lba * SECTOR, SECTOR)
                with mock.patch.object(dv.os, "fsync", wraps=os.fsync) as sync:
                    self.assertEqual(dv.damage_gpt_header(self.image, which), before)
                    sync.assert_called_once()
                changed = take(self.image, lba * SECTOR, SECTOR)
                self.assertEqual([i for i in range(SECTOR) if header[i] != changed[i]], [16])
                self.assertEqual(changed[16], header[16] ^ 1)
                self.assert_invalid(f"{which} GPT header CRC")
                with self.assertRaisesRegex(ValueError, "CRC"):
                    dv.damage_gpt_header(self.image, "backup" if which == "primary" else "primary")

    def test_damage_rejects_invalid_target_without_writing(self):
        make_image(self.image)
        baseline = dv.inspect_image(self.image, "gpt")
        with self.assertRaisesRegex(ValueError, "which"):
            dv.damage_gpt_header(self.image, "both")
        self.assertEqual(baseline, dv.inspect_image(self.image, "gpt"))


class PreservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_roundtrip_unicode_nested_binary_empty_and_changed_file(self):
        manifest = dv.create_preservation_files(self.root)
        self.assertEqual(len(manifest), 4)
        self.assertTrue(any(not name.isascii() for name in manifest))
        self.assertTrue(any((self.root / name).stat().st_size > 1024 * 1024 for name in manifest))
        self.assertIn(hashlib.sha256(b"").hexdigest(), manifest.values())
        for name, digest in manifest.items():
            self.assertFalse(Path(name).is_absolute())
            self.assertEqual(hashlib.sha256((self.root / name).read_bytes()).hexdigest(), digest)
        dv.verify_preservation_files(self.root, manifest)
        victim = self.root / next(iter(manifest))
        victim.write_bytes(b"corrupted")
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            dv.verify_preservation_files(self.root, manifest)
        victim.unlink()
        with self.assertRaises(FileNotFoundError):
            dv.verify_preservation_files(self.root, manifest)

    def test_creation_refuses_overwrite(self):
        manifest = dv.create_preservation_files(self.root)
        with self.assertRaisesRegex(ValueError, "already exists"):
            dv.create_preservation_files(self.root)
        dv.verify_preservation_files(self.root, manifest)

    def test_manifest_rejects_escape_and_empty_manifest(self):
        for name in ("../outside", "/absolute", "C:/absolute", "a\\..\\outside", ".", ""):
            with self.subTest(name=name), self.assertRaises(ValueError):
                dv.verify_preservation_files(self.root, {name: "0" * 64})
        with self.assertRaises(ValueError):
            dv.verify_preservation_files(self.root, {})

    @unittest.skipUnless(os.name == "posix", "Symlink fixtures require POSIX")
    def test_manifest_and_creation_reject_symlinks(self):
        real = self.root / "real"
        real.mkdir()
        (self.root / "vendroid-preservation").symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            dv.create_preservation_files(self.root)
        (real / "file").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "symlinks"):
            dv.verify_preservation_files(self.root, {"vendroid-preservation/file": "0" * 64})


class LoopDetachWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sys_block = Path(self.temp.name)
        self.backing = self.sys_block / "loop7" / "loop" / "backing_file"
        self.backing.parent.mkdir(parents=True)
        self.backing.write_text("/disk.img\n")

    def test_returns_once_the_kernel_releases_the_device(self):
        timer = threading.Timer(0.1, self.backing.unlink)
        timer.start()
        self.addCleanup(timer.join)

        dv._wait_for_detach("/dev/loop7", self.sys_block, timeout=5)

        self.assertFalse(self.backing.exists())

    def test_device_that_stays_attached_fails_after_the_timeout(self):
        with self.assertRaisesRegex(ValueError, "/dev/loop7 stayed attached"):
            dv._wait_for_detach("/dev/loop7", self.sys_block, timeout=0)


class MountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dv.os, "getuid", return_value=1001, create=True))
        self.enterContext(mock.patch.object(dv.os, "getgid", return_value=1002, create=True))
        # Runners have their own loop devices, so the fake one must not reach real sysfs.
        self.wait_for_detach = self.enterContext(mock.patch.object(dv, "_wait_for_detach"))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = make_image(Path(self.temp.name) / "disk.img")
        self.calls = []
        self.failed_command = None
        self.fsck_status = 0

    def run_command(self, command, **kwargs):
        self.calls.append(command)
        if self.failed_command and self.failed_command in command:
            raise subprocess.CalledProcessError(1, command)
        if "fsck.exfat" in command:
            return subprocess.CompletedProcess(command, self.fsck_status, stdout="check output\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="/dev/loop7\n")

    def context(self, writable=False):
        return dv.mounted_data_partition(self.image, writable=writable)

    def test_readonly_mount_uses_exact_partition_bounds_and_cleans_up(self):
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.context() as root:
                self.assertIsInstance(root, Path)
                self.assertTrue(root.is_dir())
        setup, check, mount, unmount, detach = self.calls
        self.assertEqual(check, ["sudo", "-n", "fsck.exfat", "-n", "/dev/loop7"])
        self.assertEqual(setup[:5], ["sudo", "-n", "losetup", "--find", "--show"])
        self.assertEqual(setup[setup.index("--offset") + 1], str(DATA_START * SECTOR))
        self.assertEqual(setup[setup.index("--sizelimit") + 1], str(DATA_LENGTH * SECTOR))
        self.assertIn("--read-only", setup)
        self.assertIn("/proc/", setup[-1])
        self.assertEqual(mount[:4], ["sudo", "-n", "mount.exfat-fuse", "-o"])
        self.assertEqual(mount[4], "ro,uid=1001,gid=1002,umask=077,allow_other,default_permissions")
        self.assertEqual(mount[5], "/dev/loop7")
        self.assertEqual(unmount, ["sudo", "-n", "umount", str(root)])
        self.assertEqual(detach, ["sudo", "-n", "losetup", "--detach", "/dev/loop7"])
        self.assertFalse(root.exists())

    def test_writable_mount_cleans_up_on_body_exception(self):
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.os, "getuid", return_value=1001, create=True), \
                mock.patch.object(dv.os, "getgid", return_value=1002, create=True), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.assertRaisesRegex(RuntimeError, "body failed"):
                with self.context(writable=True):
                    raise RuntimeError("body failed")
        self.assertNotIn("--read-only", self.calls[0])
        self.assertIn("rw,uid=1001,gid=1002,umask=077,allow_other,default_permissions", self.calls[2])
        self.assertEqual(self.calls[-2][2], "umount")
        self.assertIn("--detach", self.calls[-1])

    def test_filesystem_check_failure_blocks_mount_and_detaches_loop(self):
        self.fsck_status = 4
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.assertRaisesRegex(ValueError, "check output"):
                with self.context():
                    self.fail("must not enter body")
        self.assertFalse(any("mount.exfat-fuse" in command for command in self.calls))
        self.assertIn("--detach", self.calls[-1])

    def test_mount_failure_still_detaches_loop(self):
        self.failed_command = "mount.exfat-fuse"
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.assertRaises(subprocess.CalledProcessError):
                with self.context():
                    self.fail("must not enter body")
        self.assertIn("--detach", self.calls[-1])
        self.assertFalse(any("umount" in command for command in self.calls))

    def test_cleanup_waits_for_the_kernel_after_requesting_detach(self):
        detached = []
        self.wait_for_detach.side_effect = lambda loop: detached.append(
            any("--detach" in command for command in self.calls))
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.context():
                pass
        self.wait_for_detach.assert_called_once_with("/dev/loop7")
        self.assertEqual([True], detached)

    def test_unmount_failure_still_attempts_detach(self):
        self.failed_command = "umount"
        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.subprocess, "run", side_effect=self.run_command):
            with self.assertRaises(subprocess.CalledProcessError):
                with self.context():
                    pass
        self.assertIn("--detach", self.calls[-1])

    def test_invalid_image_never_runs_sudo(self):
        put(self.image, SECTOR + 16, b"\0" * 4)
        with mock.patch.object(dv.sys, "platform", "linux"), mock.patch.object(dv.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                with self.context():
                    self.fail("must not mount invalid image")
            run.assert_not_called()


class PayloadSeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archives = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.archives.cleanup)
        cls.archive = make_archive(Path(cls.archives.name) / "old.tar.gz")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / "disk.img"

    def test_seed_replaces_payload_but_preserves_metadata_and_data(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style):
                make_image(self.image, style)
                before = dv.inspect_image(self.image, style)
                tail = b"T" * (8 * SECTOR)
                put(self.image, 2040 * SECTOR, tail)
                put(self.image, (EFI_START - 1) * SECTOR, b"preserve data" * 20)
                data_before = take(self.image, DATA_START * SECTOR, DATA_LENGTH * SECTOR)
                tables_before = (take(self.image, SECTOR, 33 * SECTOR),
                                 take(self.image, (TOTAL - 33) * SECTOR, 33 * SECTOR))
                result = dv.seed_payload(self.image, self.archive, style)
                self.assertEqual(result["version"], "1.1.15")
                self.assertEqual(result["snapshot"], before)
                self.assertEqual(data_before, take(self.image, DATA_START * SECTOR, DATA_LENGTH * SECTOR))
                self.assertEqual(take(self.image, 0, 32), b"B" * 32)
                self.assertEqual(take(self.image, EFI_START * SECTOR, 128), b"E" * 128)
                self.assertEqual(take(self.image, (EFI_START + EFI_LENGTH) * SECTOR - 128, 128), b"E" * 128)
                self.assertEqual(result["payload_sha256"]["vtoyefi"], hashlib.sha256(b"E" * (EFI_LENGTH * SECTOR)).hexdigest())
                if style == "gpt":
                    self.assertEqual(take(self.image, 92, 1), b"\x22")
                    self.assertEqual(take(self.image, 17908, 1), b"\x23")
                    self.assertEqual(take(self.image, 34 * SECTOR, 32), b"C" * 32)
                    self.assertEqual(take(self.image, 2040 * SECTOR, len(tail)), tail)
                    self.assertEqual(tables_before, (take(self.image, SECTOR, 33 * SECTOR),
                                                     take(self.image, (TOTAL - 33) * SECTOR, 33 * SECTOR)))
                else:
                    self.assertEqual(take(self.image, SECTOR, 32), b"C" * 32)
                    self.assertEqual(take(self.image, 2040 * SECTOR, len(tail)), b"C" * len(tail))

    def test_seed_rejects_malformed_archives_before_any_disk_write(self):
        cases = ({"missing": True}, {"duplicate": True}, {"symlink": True},
                 {"core_length": 2047 * SECTOR - 1}, {"core_length": 2047 * SECTOR + 1},
                 {"efi_length": EFI_LENGTH * SECTOR - 1}, {"efi_length": EFI_LENGTH * SECTOR + 1},
                 {"bad_xz": True}, {"prefix": "../"}, {"prefix": "/"})
        for options in cases:
            with self.subTest(options=options):
                make_image(self.image)
                invalid = make_archive(self.root / "invalid.tar.gz", **options)
                original = dv._open_image

                # Assert write absence in a finally block, including exceptions.
                writes = []

                @dv.contextmanager
                def no_writes(*args, **kwargs):
                    with original(*args, **kwargs) as (disk, size):
                        wrapper = mock.Mock(wraps=disk)
                        try:
                            yield wrapper, size
                        finally:
                            writes.extend(wrapper.write.call_args_list)

                with mock.patch.object(dv, "_open_image", no_writes):
                    with self.assertRaises((ValueError, lzma.LZMAError, EOFError)):
                        dv.seed_payload(self.image, invalid, "gpt")
                self.assertEqual(writes, [])
                self.assertEqual(dv.inspect_image(self.image, "gpt")["identity"]["ventoy_uuid"], bytes(range(16)).hex())

    def test_seed_accepts_archive_without_dot_prefix(self):
        make_image(self.image)
        archive = make_archive(self.root / "plain.tar.gz", prefix="")
        self.assertEqual(dv.seed_payload(self.image, archive, "gpt")["version"], "1.1.15")

    def test_seed_refuses_damaged_baseline(self):
        make_image(self.image)
        dv.damage_gpt_header(self.image, "backup")
        with mock.patch.object(dv.tarfile, "open") as archive_open:
            with self.assertRaisesRegex(ValueError, "backup GPT header CRC"):
                dv.seed_payload(self.image, self.archive, "gpt")
            archive_open.assert_not_called()


MIB_SECTORS = 2048
CLEARED_GPT_END = TOTAL - 34


def cleared_gpt_table(start=DATA_START, end=CLEARED_GPT_END, name="Basic data partition", attrs=0):
    table = bytearray(16384)
    table[0:16] = BASIC_GUID
    table[16:32] = uuid.UUID(int=99).bytes_le
    struct.pack_into("<QQQ", table, 32, start, end, attrs)
    encoded = name.encode("utf-16le")
    table[56:56 + len(encoded)] = encoded
    return table


def make_cleared_exfat_image(path, style="mbr"):
    """Encode what Clear Ventoy's exFAT mode writes, independently of the app."""
    with path.open("wb") as disk:
        disk.truncate(TOTAL * SECTOR)
    mbr = bytearray(SECTOR)
    mbr[440:444] = b"\x9a\xbc\xde\xf0"
    mbr[510:512] = b"\x55\xaa"
    if style == "gpt":
        struct.pack_into("<B3xB3xII", mbr, 446, 0, 0xEE, 1, TOTAL - 1)
        put(path, 0, mbr)
        write_gpt(path, primary=cleared_gpt_table())
        length = CLEARED_GPT_END - DATA_START + 1
    else:
        length = TOTAL - DATA_START
        struct.pack_into("<B3xB3xII", mbr, 446, 0, 0x07, DATA_START, length)
        put(path, 0, mbr)
    return write_exfat_volume(path, length)


def blank_cleared_regions(path, efi_start=EFI_START, efi_length=EFI_LENGTH):
    """Zero what Clear Ventoy's unallocated mode wipes on a fixture Ventoy image."""
    for start, length in ((0, 2 * MIB_SECTORS), (TOTAL - 2 * MIB_SECTORS, 2 * MIB_SECTORS),
                          (efi_start, MIB_SECTORS), (efi_start + efi_length - MIB_SECTORS, MIB_SECTORS)):
        put(path, start * SECTOR, bytes(length * SECTOR))
    return path


class ClearedExFatInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = Path(self.temp.name) / "cleared.img"

    def assert_invalid(self, message):
        with self.assertRaisesRegex(ValueError, message):
            dv.inspect_cleared_exfat(self.image)

    def test_full_drive_exfat_passes_for_both_styles(self):
        for style, end in (("mbr", TOTAL - 1), ("gpt", CLEARED_GPT_END)):
            with self.subTest(style=style):
                make_cleared_exfat_image(self.image, style)
                result = dv.inspect_cleared_exfat(self.image)
                self.assertEqual(json.loads(json.dumps(result)), result)
                self.assertEqual(result["style"], style)
                self.assertEqual(result["partition"]["start_lba"], DATA_START)
                self.assertEqual(result["partition"]["end_lba"], end)
                self.assertEqual(result["exfat"]["partition_offset_lba"], DATA_START)
                self.assertEqual(result["exfat"]["volume_length_sectors"], end - DATA_START + 1)
                self.assertEqual(result["exfat"]["label"], LABEL)
                self.assertEqual(result["mbr_disk_signature"], "9abcdef0")
                self.assertEqual(result["gpt"] is not None, style == "gpt")

    def test_installed_ventoy_is_not_a_cleared_drive(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style):
                make_image(self.image, style)
                # The Ventoy UUID lives in the MBR boot-code area.
                self.assert_invalid("boot code")
                put(self.image, 384, bytes(16))
                self.assert_invalid("exactly one partition")

    def test_ventoy_boot_code_and_core_remnants_are_rejected(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style, remnant="boot.img"):
                make_cleared_exfat_image(self.image, style)
                put(self.image, 0, b"\xeb\x63\x90")
                self.assert_invalid("boot code")
            with self.subTest(style=style, remnant="core.img"):
                make_cleared_exfat_image(self.image, style)
                put(self.image, (MIB_SECTORS - 1) * SECTOR, b"C")
                self.assert_invalid("boot data remains")

    def test_mbr_result_rejects_stale_backup_gpt(self):
        make_cleared_exfat_image(self.image, "mbr")
        put(self.image, (TOTAL - 1) * SECTOR, b"EFI PART")
        self.assert_invalid("Stale GPT")
        make_cleared_exfat_image(self.image, "mbr")
        put(self.image, (TOTAL - 33) * SECTOR + 7, b"\x01")
        self.assert_invalid("Stale GPT")

    def test_mbr_partition_must_be_one_inactive_exfat_entry_from_1_mib(self):
        for offset, data, error in ((446, b"\x80", "inactive"), (450, b"\xef", "0x07"),
                                    (454, struct.pack("<I", 4096), "span"),
                                    (458, struct.pack("<I", TOTAL - DATA_START - 8), "span"),
                                    (462, struct.pack("<B3xB3xII", 0, 0xEF, 100, 100), "exactly one")):
            with self.subTest(offset=offset):
                make_cleared_exfat_image(self.image, "mbr")
                put(self.image, offset, data)
                self.assert_invalid(error)

    def test_gpt_partition_must_be_one_plain_basic_data_entry(self):
        cases = ((cleared_gpt_table(name="VTOYEFI"), "basic data"),
                 (cleared_gpt_table(attrs=1 << 63), "basic data"),
                 (cleared_gpt_table(start=4096), "span"),
                 (cleared_gpt_table(end=CLEARED_GPT_END - 8), "span"))
        for table, error in cases:
            with self.subTest(error=error):
                make_cleared_exfat_image(self.image, "gpt")
                write_gpt(self.image, primary=table)
                self.assert_invalid(error)
        make_cleared_exfat_image(self.image, "gpt")
        table = cleared_gpt_table()
        table[128:256] = gpt_table()[128:256]
        write_gpt(self.image, primary=table)
        self.assert_invalid("exactly one partition")

    def test_both_gpt_copies_are_checked(self):
        for name, lba in (("primary", 1), ("backup", TOTAL - 1)):
            with self.subTest(copy=name):
                make_cleared_exfat_image(self.image, "gpt")
                byte = take(self.image, lba * SECTOR + 16, 1)[0]
                put(self.image, lba * SECTOR + 16, bytes([byte ^ 1]))
                self.assert_invalid(f"{name} GPT header CRC")
        make_cleared_exfat_image(self.image, "gpt")
        write_gpt(self.image, backup=cleared_gpt_table(end=CLEARED_GPT_END - 8))
        self.assert_invalid("tables disagree")

    def test_protective_mbr_must_cover_the_disk(self):
        make_cleared_exfat_image(self.image, "gpt")
        put(self.image, 458, struct.pack("<I", TOTAL - 2))
        self.assert_invalid("protective MBR")

    def test_exfat_volume_must_fill_the_partition(self):
        make_cleared_exfat_image(self.image, "mbr")
        write_exfat_volume(self.image)
        self.assert_invalid("geometry differs")
        make_cleared_exfat_image(self.image, "mbr")
        put(self.image, DATA_START * SECTOR + 3, b"NTFS    ")
        self.assert_invalid("exFAT boot signature")


class ClearedExFatMountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = Path(self.temp.name) / "cleared.img"
        self.volume = Path(self.temp.name) / "volume"
        self.volume.mkdir()
        self.mounts = []
        self.lose_writes = False

    @contextmanager
    def fake_mount(self, path, select_partition, writable):
        """Stand in for losetup, fsck and exfat-fuse; one directory is the volume."""
        with dv._open_image(path) as (disk, size):
            partition = select_partition(disk, size)
        self.mounts.append((writable, partition["start_lba"], partition["sector_count"]))
        if not writable and self.lose_writes:
            root = Path(self.temp.name) / "fresh"
            root.mkdir()
            yield root
        else:
            yield self.volume

    def test_writes_then_reads_back_through_a_second_read_only_mount(self):
        for style, count in (("mbr", TOTAL - DATA_START), ("gpt", CLEARED_GPT_END - DATA_START + 1)):
            with self.subTest(style=style):
                make_cleared_exfat_image(self.image, style)
                self.mounts.clear()
                shutil.rmtree(self.volume)
                self.volume.mkdir()
                with mock.patch.object(dv, "_mounted_partition", self.fake_mount):
                    result = dv.verify_cleared_exfat(self.image, expected_label=LABEL)
                self.assertEqual([(True, DATA_START, count), (False, DATA_START, count)], self.mounts)
                self.assertEqual(result["style"], style)
                self.assertIn("vendroid-preservation/pattern.bin", result["round_trip_files"])
                self.assertTrue((self.volume / "vendroid-preservation" / "readme.txt").is_file())

    def test_lost_writes_fail_the_read_back(self):
        make_cleared_exfat_image(self.image)
        self.lose_writes = True
        with mock.patch.object(dv, "_mounted_partition", self.fake_mount):
            with self.assertRaises(FileNotFoundError):
                dv.verify_cleared_exfat(self.image)

    def test_layout_and_label_are_checked_before_mounting(self):
        make_cleared_exfat_image(self.image)
        with mock.patch.object(dv, "_mounted_partition", self.fake_mount):
            with self.assertRaisesRegex(ValueError, "label"):
                dv.verify_cleared_exfat(self.image, expected_label="Ventoy")
            make_image(self.image, "mbr")
            with self.assertRaisesRegex(ValueError, "boot code"):
                dv.verify_cleared_exfat(self.image)
        self.assertEqual([], self.mounts)

    def test_real_mount_helper_checks_the_cleared_partition_bounds(self):
        make_cleared_exfat_image(self.image, "gpt")
        calls = []

        def run_command(command, **kwargs):
            calls.append(command)
            if "fsck.exfat" in command:
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="/dev/loop7\n")

        with mock.patch.object(dv.sys, "platform", "linux"), \
                mock.patch.object(dv.os, "getuid", return_value=1001, create=True), \
                mock.patch.object(dv.os, "getgid", return_value=1002, create=True), \
                mock.patch.object(dv, "_wait_for_detach"), \
                mock.patch.object(dv.subprocess, "run", side_effect=run_command):
            with dv._mounted_partition(
                    self.image, lambda disk, size: dv._cleared_exfat_layout(disk, size)["partition"],
                    writable=False):
                pass
        setup = calls[0]
        self.assertEqual(setup[setup.index("--offset") + 1], str(DATA_START * SECTOR))
        self.assertEqual(setup[setup.index("--sizelimit") + 1],
                         str((CLEARED_GPT_END - DATA_START + 1) * SECTOR))
        self.assertEqual(calls[1], ["sudo", "-n", "fsck.exfat", "-n", "/dev/loop7"])


class ClearedUnallocatedTests(unittest.TestCase):
    NO_TABLE = "sfdisk: /proc/1/fd/3: does not contain a recognized partition table\n"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = Path(self.temp.name) / "blank.img"
        self.calls = []
        self.sfdisk = subprocess.CompletedProcess([], 1, stdout="", stderr=self.NO_TABLE)
        self.blkid = subprocess.CompletedProcess([], 2, stdout="", stderr="")
        self.enterContext(mock.patch.object(dv.sys, "platform", "linux"))
        self.enterContext(mock.patch.object(dv.subprocess, "run", side_effect=self.run_command))

    def run_command(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self.sfdisk if command[0] == "sfdisk" else self.blkid

    def cleared(self, style):
        """A Ventoy fixture with only the cleared regions zeroed, as the app leaves it."""
        make_image(self.image, style)
        snapshot = dv.inspect_image(self.image, style)
        blank_cleared_regions(self.image)
        return snapshot

    def assert_invalid(self, message, previous=None):
        with self.assertRaisesRegex(ValueError, message):
            dv.verify_cleared_unallocated(self.image, previous)

    def test_cleared_ventoy_images_pass_with_independent_probes(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style):
                self.calls.clear()
                snapshot = self.cleared(style)
                result = dv.verify_cleared_unallocated(self.image, snapshot)
                self.assertEqual(json.loads(json.dumps(result)), result)
                self.assertTrue(result["checked_old_vtoyefi"])
                (sfdisk, sfdisk_options), (blkid, blkid_options) = self.calls
                self.assertEqual(sfdisk[:2], ["sfdisk", "--dump"])
                self.assertEqual(blkid[:4], ["blkid", "--probe", "--output", "export"])
                for command, options in self.calls:
                    self.assertNotIn("sudo", command)
                    self.assertRegex(command[-1], r"^/proc/[0-9]+/fd/[0-9]+$")
                    self.assertEqual(options["env"]["LC_ALL"], "C")

    def test_installed_ventoy_is_rejected_before_probing(self):
        make_image(self.image, "mbr")
        self.assert_invalid("boot signature remains")
        self.assertEqual([], self.calls)

    def test_partition_table_remnants_are_rejected(self):
        for offset, data, error in ((510, b"\x55\xaa", "boot signature remains"),
                                    (SECTOR, b"EFI PART", "Primary GPT"),
                                    ((TOTAL - 1) * SECTOR, b"EFI PART", "Backup GPT"),
                                    (DATA_START * SECTOR + 3, b"EXFAT   ", "first 2 MiB"),
                                    ((TOTAL - 33) * SECTOR, b"\x01", "last 2 MiB")):
            with self.subTest(error=error):
                self.cleared("gpt")
                put(self.image, offset, data)
                self.assert_invalid(error)
                self.assertEqual([], self.calls)

    def test_old_vtoyefi_remnants_are_rejected_when_the_layout_is_known(self):
        for offset in (EFI_START, EFI_START + EFI_LENGTH - 1):
            with self.subTest(offset=offset):
                snapshot = self.cleared("mbr")
                put(self.image, offset * SECTOR, b"\xeb")
                self.assert_invalid("old VTOYEFI", snapshot)
                # Without the earlier layout the verifier cannot locate VTOYEFI.
                self.assertFalse(dv.verify_cleared_unallocated(self.image)["checked_old_vtoyefi"])

    def test_snapshot_of_another_image_is_refused(self):
        snapshot = self.cleared("mbr")
        snapshot["size_bytes"] += SECTOR
        self.assert_invalid("different image size", snapshot)

    def test_probe_findings_fail_verification(self):
        self.cleared("mbr")
        self.sfdisk = subprocess.CompletedProcess([], 0, stdout="label: dos\n", stderr="")
        self.assert_invalid("sfdisk found")
        self.sfdisk = subprocess.CompletedProcess([], 1, stdout="", stderr="sfdisk: cannot open\n")
        self.assert_invalid("sfdisk found")
        self.sfdisk = subprocess.CompletedProcess([], 1, stdout="", stderr=self.NO_TABLE)
        for status, output in ((0, "TYPE=exfat\n"), (2, "PTTYPE=dos\n"), (4, "")):
            with self.subTest(blkid=status):
                self.blkid = subprocess.CompletedProcess([], status, stdout=output, stderr="")
                self.assert_invalid("blkid found")

    def test_requires_linux_probes(self):
        self.cleared("mbr")
        with mock.patch.object(dv.sys, "platform", "win32"):
            self.assert_invalid("requires Linux")
        self.assertEqual([], self.calls)


# VTOYEFI FAT16 fixtures, encoded directly like the exFAT fixtures above.
SHIM_X64 = b"MZ shim x64 .sbat\0sbat,1,SBAT Version,sbat,1\nshim,4,UEFI shim,shim,1,https://github.com/rhboot/shim\n" + bytes(900)
SHIM_IA32 = SHIM_X64.replace(b"x64", b"i32")
GRUB_X64 = b"MZ ventoy grub x64 " * 80
GRUB_IA32 = b"MZ ventoy grub ia32 " * 70
MOK_INNER = b"\x30\x82\x01\x00" + bytes(range(256))
MOK_CERT = b"\x30\x82" + struct.pack(">H", len(MOK_INNER)) + MOK_INNER


def ventoy_efi_files(secure=True, ia32=True):
    """The 1.1.18 VTOYEFI file set, or what `vtoycli partresize -s` leaves."""
    files = {"/grub/grub.cfg": b"set VENTOY_VERSION=\"1.1.18\"\n", "/EFI/BOOT/BOOTAA64.EFI": b"aa64",
             "/EFI/BOOT/fbx64.efi": b"MZ ventoy fallback", "/tool/mount.exfat-fuse_aarch64": b"tool"}
    if secure:
        files.update({dv._BOOTX64: SHIM_X64, dv._GRUBX64_REAL: GRUB_X64, "/EFI/BOOT/mmx64.efi": b"MZ mm x64",
                      dv.MOK_CERTIFICATE_PATH: MOK_CERT})
        if ia32:
            files.update({dv._BOOTIA32: SHIM_IA32, "/EFI/BOOT/grubia32.efi": b"MZ ia32 loader",
                          dv._GRUBIA32_REAL: GRUB_IA32, "/EFI/BOOT/mmia32.efi": b"MZ mm ia32"})
    else:
        files[dv._BOOTX64] = GRUB_X64
        if ia32:
            files[dv._BOOTIA32] = GRUB_IA32
    return files


def fat_short_checksum(short):
    total = 0
    for value in short:
        total = ((total >> 1) | ((total & 1) << 7)) + value
        total &= 0xFF
    return total


def fat_name_entries(name, attributes, cluster, size, serial):
    base, _, extension = name.rpartition(".") if "." in name else (name, "", "")
    plain = len(base) <= 8 and len(extension) <= 3 and all(c.isalnum() or c == "_" for c in base + extension)
    flags = 0
    if plain and (name.upper() == name or name.lower() == name):
        short = base.upper().ljust(8).encode() + extension.upper().ljust(3).encode()
        if name.lower() == name and name.upper() != name:
            flags = (0x08 if base else 0) | (0x10 if extension else 0)
        long_entries = b""
    else:
        stem = "".join(c for c in base.upper() if c.isalnum())[:6]
        short = f"{stem}~{serial}"[:8].ljust(8).encode() + extension.upper()[:3].ljust(3).encode()
        units = [name.encode("utf-16le")[i:i + 2] for i in range(0, len(name) * 2, 2)]
        if len(units) % 13:
            units.append(b"\0\0")
        while len(units) % 13:
            units.append(b"\xff\xff")
        chunks = [b"".join(units[i:i + 13]) for i in range(0, len(units), 13)]
        parts = []
        for order, chunk in enumerate(chunks, 1):
            entry = bytearray(32)
            entry[0] = order | (0x40 if order == len(chunks) else 0)
            entry[1:11], entry[11], entry[13] = chunk[:10], 0x0F, fat_short_checksum(short)
            entry[14:26], entry[28:32] = chunk[10:22], chunk[22:26]
            parts.append(bytes(entry))
        long_entries = b"".join(reversed(parts))
    entry = bytearray(32)
    entry[:11], entry[11], entry[12] = short, attributes, flags
    struct.pack_into("<HI", entry, 26, cluster, size)
    return long_entries + bytes(entry)


def fat16_volume(files, sectors=EFI_LENGTH, label=b"VTOYEFI    "):
    """Build a 512-byte-cluster FAT16 volume with long names, like mkfs.fat and mtools."""
    reserved, fats, root_entries = 1, 2, 512
    root_sectors = root_entries * 32 // SECTOR
    fat_sectors = -(-((sectors - reserved - root_sectors + 2) * 2) // SECTOR)
    data_start = reserved + fats * fat_sectors + root_sectors
    image = bytearray(sectors * SECTOR)
    image[:11] = b"\xeb\x3c\x90mkfs.fat"
    struct.pack_into("<HBHBHHBHHHII", image, 11, SECTOR, 1, reserved, fats, root_entries,
                     sectors if sectors < 65536 else 0, 0xF8, fat_sectors, 63, 255, 0,
                     sectors if sectors >= 65536 else 0)
    image[36:39] = b"\x80\x00\x29"
    image[39:43], image[43:54], image[54:62] = b"\x41\x87\x43\x1b", label, b"FAT16   "
    image[510:512] = b"\x55\xaa"
    fat = bytearray(fat_sectors * SECTOR)
    struct.pack_into("<HH", fat, 0, 0xFFF8, 0xFFFF)
    next_cluster = [2]

    def allocate(data):
        if not data:
            return 0
        first, count = next_cluster[0], -(-len(data) // SECTOR)
        for index in range(count):
            struct.pack_into("<H", fat, (first + index) * 2, 0xFFFF if index == count - 1 else first + index + 1)
        next_cluster[0] += count
        offset = (data_start + first - 2) * SECTOR
        image[offset:offset + len(data)] = data
        return first

    tree = {}
    for path, data in files.items():
        node = tree
        *directories, name = path.strip("/").split("/")
        for directory in directories:
            node = node.setdefault(directory, {})
        node[name] = data

    def directory_size(node):
        return 64 + sum(len(fat_name_entries(name, 0, 0, 0, serial)) for serial, name in enumerate(sorted(node), 1))

    def entries(node, own, parent):
        raw = bytearray()
        if own:
            dot = bytearray(32)
            dot[:11], dot[11] = b".          ", 0x10
            struct.pack_into("<H", dot, 26, own)
            dotdot = bytearray(32)
            dotdot[:11], dotdot[11] = b"..         ", 0x10
            struct.pack_into("<H", dotdot, 26, parent)
            raw += dot + dotdot
        else:
            volume = bytearray(32)
            volume[:11], volume[11] = label, 0x08
            raw += volume
        for serial, name in enumerate(sorted(node), 1):
            value = node[name]
            if isinstance(value, dict):
                cluster = allocate(bytes(directory_size(value)))
                entries(value, cluster, own)
                raw += fat_name_entries(name, 0x10, cluster, 0, serial)
            else:
                raw += fat_name_entries(name, 0x20, allocate(value), len(value), serial)
        if own:
            offset = (data_start + own - 2) * SECTOR
            image[offset:offset + len(raw)] = raw
        return bytes(raw)

    root = entries(tree, 0, 0)
    root_offset = (reserved + fats * fat_sectors) * SECTOR
    assert len(root) <= root_entries * 32
    image[root_offset:root_offset + len(root)] = root
    for copy in range(fats):
        offset = (reserved + copy * fat_sectors) * SECTOR
        image[offset:offset + len(fat)] = fat
    return image, {"data_start": data_start, "fat_offset": reserved * SECTOR, "fat_sectors": fat_sectors}


def write_vtoyefi(path, files):
    volume, layout = fat16_volume(files)
    put(path, EFI_START * SECTOR, volume)
    return layout


class VtoyefiSecureBootTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / "disk.img"

    def make(self, files, style="mbr"):
        make_image(self.image, style)
        return write_vtoyefi(self.image, files)

    def state(self, files, style="mbr"):
        self.make(files, style)
        return dv.inspect_vtoyefi_secure_boot(self.image)

    def test_official_secure_boot_layout_is_enabled_for_both_styles(self):
        for style in ("mbr", "gpt"):
            with self.subTest(style=style):
                self.make(ventoy_efi_files(), style)
                result = dv.inspect_image(self.image, style, expected_secure_boot=True)
                secure = result["secure_boot"]
                self.assertEqual(json.loads(json.dumps(result)), result)
                self.assertEqual(("enabled", True, [], "VTOYEFI"),
                                 (secure["state"], secure["enabled"], secure["problems"], secure["volume_label"]))
                self.assertTrue(secure["bootx64_is_shim"] and secure["bootia32_is_shim"])
                self.assertEqual(secure["files"][dv._BOOTX64],
                                 {"size": len(SHIM_X64), "sha256": hashlib.sha256(SHIM_X64).hexdigest()})
                self.assertEqual(secure["files"][dv.MOK_CERTIFICATE_PATH]["size"], len(MOK_CERT))
                # 1.1.18 ships neither legacy name; their absence is still reported.
                self.assertIsNone(secure["files"]["/EFI/BOOT/grubx64.efi"])
                self.assertIsNone(secure["files"]["/EFI/BOOT/MokManager.efi"])
                self.assertEqual(secure, dv.inspect_vtoyefi_secure_boot(self.image, expected=True))
                with self.assertRaisesRegex(ValueError, "Secure Boot is enabled, expected disabled"):
                    dv.inspect_image(self.image, style, expected_secure_boot=False)

    def test_existing_snapshots_do_not_read_vtoyefi(self):
        make_image(self.image)
        snapshot = dv.inspect_image(self.image, "gpt")
        self.assertNotIn("secure_boot", snapshot)
        self.assertEqual(snapshot, dv.image_snapshot(self.image, "gpt"))
        # The blank fixture VTOYEFI only fails when Secure Boot is requested.
        with self.assertRaisesRegex(ValueError, "VTOYEFI boot sector"):
            dv.inspect_image(self.image, "gpt", expected_secure_boot=True)
        with self.assertRaisesRegex(ValueError, "expected_secure_boot"):
            dv.inspect_image(self.image, "gpt", expected_secure_boot="yes")

    def test_partresize_disabled_layout_is_disabled(self):
        for ia32 in (True, False):
            with self.subTest(ia32=ia32):
                secure = self.state(ventoy_efi_files(secure=False, ia32=ia32))
                self.assertEqual(("disabled", False, []), (secure["state"], secure["enabled"], secure["problems"]))
                self.assertFalse(secure["bootx64_is_shim"])
                self.assertEqual(secure["files"][dv._BOOTX64]["sha256"], hashlib.sha256(GRUB_X64).hexdigest())
                for path in (dv._GRUBX64_REAL, "/EFI/BOOT/mmx64.efi", dv.MOK_CERTIFICATE_PATH,
                             "/EFI/BOOT/grubia32.efi", dv._GRUBIA32_REAL, "/EFI/BOOT/mmia32.efi"):
                    self.assertIsNone(secure["files"][path])
                # partresize -s keeps fbx64.efi.
                self.assertIsNotNone(secure["files"]["/EFI/BOOT/fbx64.efi"])
                self.assertEqual(dv.inspect_image(self.image, "mbr", expected_secure_boot=False)["secure_boot"], secure)
                with self.assertRaisesRegex(ValueError, "Secure Boot is disabled, expected enabled"):
                    dv.inspect_vtoyefi_secure_boot(self.image, expected=True)

    def test_older_payload_names_are_accepted_when_enabled(self):
        files = ventoy_efi_files()
        files.update({"/EFI/BOOT/grubx64.efi": b"MZ older loader", "/EFI/BOOT/MokManager.efi": b"MZ older mm"})
        self.assertEqual("enabled", self.state(files)["state"])

    def test_partial_or_mixed_states_are_inconsistent(self):
        enabled, disabled = ventoy_efi_files(), ventoy_efi_files(secure=False)
        cases = {
            "BOOTX64.EFI is missing": {k: v for k, v in disabled.items() if k != dv._BOOTX64},
            "without /EFI/BOOT/grubx64_real.efi": {k: v for k, v in enabled.items() if k != dv._GRUBX64_REAL},
            "without /EFI/BOOT/fbx64.efi": {k: v for k, v in enabled.items() if k != "/EFI/BOOT/fbx64.efi"},
            "without /ENROLL_THIS_KEY": {k: v for k, v in enabled.items() if k != dv.MOK_CERTIFICATE_PATH},
            "not Ventoy's GRUB": {**enabled, dv._GRUBX64_REAL: SHIM_X64},
            "remain beside a non-shim BOOTX64.EFI: /EFI/BOOT/mmx64.efi": {**disabled, "/EFI/BOOT/mmx64.efi": b"mm"},
            "non-shim BOOTX64.EFI: /ENROLL_THIS_KEY": {**disabled, dv.MOK_CERTIFICATE_PATH: MOK_CERT},
            "non-shim BOOTX64.EFI: /EFI/BOOT/MokManager.efi": {**disabled, "/EFI/BOOT/MokManager.efi": b"mm"},
            "non-shim BOOTX64.EFI: /EFI/BOOT/grubia32.efi": {**disabled, "/EFI/BOOT/grubia32.efi": b"ia32"},
            "BOOTIA32.EFI is still a shim": {**disabled, dv._BOOTIA32: SHIM_IA32},
            "IA32 Secure Boot files missing: /EFI/BOOT/mmia32.efi":
                {k: v for k, v in enabled.items() if k != "/EFI/BOOT/mmia32.efi"},
            "BOOTIA32.EFI is not a shim": {**enabled, dv._BOOTIA32: GRUB_IA32},
        }
        for problem, files in cases.items():
            with self.subTest(problem=problem):
                secure = self.state(files)
                self.assertEqual(("inconsistent", None), (secure["state"], secure["enabled"]))
                self.assertIn(problem, "; ".join(secure["problems"]))
                for expected in (True, False):
                    with self.assertRaisesRegex(ValueError, "Secure Boot is inconsistent"):
                        dv.inspect_vtoyefi_secure_boot(self.image, expected=expected)

    def test_names_match_case_insensitively_through_long_and_short_entries(self):
        # Only the long names keep lower case; mtools stores mmx64.efi as a short name with case flags.
        files = {(path if "real" in path else path.upper()): data for path, data in ventoy_efi_files().items()}
        self.assertEqual("enabled", self.state(files)["state"])

    def test_corrupt_fat_metadata_is_rejected(self):
        layout = self.make(ventoy_efi_files())
        fat = EFI_START * SECTOR + layout["fat_offset"]
        original = take(self.image, fat, 8 * SECTOR)
        # The first allocated cluster points back to itself.
        put(self.image, fat + 2 * 2, struct.pack("<H", 2))
        with self.assertRaisesRegex(ValueError, "cyclic FAT chain"):
            dv.inspect_vtoyefi_secure_boot(self.image)
        put(self.image, fat, original)
        self.assertEqual("enabled", dv.inspect_vtoyefi_secure_boot(self.image)["state"])
        # A truncated chain disagrees with the recorded file size.
        with self.image.open("rb") as disk:
            volume = dv._fat16_volume(disk, {"start_lba": EFI_START, "sector_count": EFI_LENGTH})
            grub = dv._fat_lookup(volume, dv._GRUBX64_REAL)
        self.assertGreater(grub["size"], SECTOR)
        put(self.image, fat + grub["cluster"] * 2, struct.pack("<H", 0xFFFF))
        with self.assertRaisesRegex(ValueError, "size disagrees"):
            dv.inspect_vtoyefi_secure_boot(self.image)
        put(self.image, fat, original)
        put(self.image, EFI_START * SECTOR + 22, struct.pack("<H", 1))
        with self.assertRaisesRegex(ValueError, "FAT"):
            dv.inspect_vtoyefi_secure_boot(self.image)

    def test_fat12_and_unformatted_vtoyefi_are_rejected(self):
        make_image(self.image)
        volume, _ = fat16_volume(ventoy_efi_files(), sectors=4000)
        put(self.image, EFI_START * SECTOR, volume)
        with self.assertRaisesRegex(ValueError, "not a FAT16 volume"):
            dv.inspect_vtoyefi_secure_boot(self.image)

    def test_extracts_the_mok_certificate_exactly_once(self):
        self.make(ventoy_efi_files(), "gpt")
        output = self.root / "ventoy.cer"
        result = dv.extract_vtoyefi_mok_certificate(self.image, output)
        self.assertEqual(output.read_bytes(), MOK_CERT)
        self.assertEqual(result, {"path": str(output), "size": len(MOK_CERT),
                                  "sha256": hashlib.sha256(MOK_CERT).hexdigest()})
        with self.assertRaises(FileExistsError):
            dv.extract_vtoyefi_mok_certificate(self.image, output)
        self.assertEqual(output.read_bytes(), MOK_CERT)

    def test_missing_or_malformed_certificate_is_not_extracted(self):
        output = self.root / "ventoy.cer"
        self.make(ventoy_efi_files(secure=False))
        with self.assertRaisesRegex(ValueError, "no Ventoy MOK certificate"):
            dv.extract_vtoyefi_mok_certificate(self.image, output)
        for data in (b"-----BEGIN CERTIFICATE-----\n", MOK_CERT + b"\0", MOK_CERT[:-1],
                     b"\x30\x03\x02\x01\x01"):
            with self.subTest(data=data[:8]):
                self.make({**ventoy_efi_files(), dv.MOK_CERTIFICATE_PATH: data})
                with self.assertRaisesRegex(ValueError, "MOK certificate"):
                    dv.extract_vtoyefi_mok_certificate(self.image, output)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
