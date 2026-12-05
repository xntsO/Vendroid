"""Independent checks for detached Ventoy CI images, using only the stdlib.

All LBAs use 512-byte sectors and partition ends are inclusive. Inspection is
strict: a damaged GPT copy raises ValueError even when the other copy is valid.
Snapshots contain layout and identities, not file timestamps or mutable exFAT
usage fields. Reads cover metadata only; the disk is never hashed in full.

The caller must detach QEMU's block backend before inspecting, mounting, or
modifying its image. These helpers cannot establish QEMU ownership themselves.
"""

from contextlib import ExitStack, contextmanager
import hashlib
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import zlib


SECTOR_SIZE = 512
_BASIC_DATA_GUID = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
_ROOT_SCAN_LIMIT = 64 * 1024 * 1024


def _require(condition, message):
    if not condition:
        raise ValueError(message)


@contextmanager
def _open_image(path, writable=False):
    path = Path(path).absolute()
    _require(stat.S_ISREG(path.lstat().st_mode), "Image must be a regular file, not a symlink or device")
    flags = os.O_RDWR if writable else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode), "Image must be a regular file")
        _require(info.st_size >= 3 * SECTOR_SIZE and info.st_size % SECTOR_SIZE == 0,
                 "Image size must have valid 512-byte aligned geometry")
        with os.fdopen(fd, "r+b" if writable else "rb", closefd=False) as disk:
            yield disk, info.st_size
    finally:
        os.close(fd)


def _read(disk, offset, length):
    disk.seek(offset)
    data = disk.read(length)
    _require(len(data) == length, f"Truncated image metadata at byte {offset}")
    return data


def _mbr_entries(mbr):
    entries = []
    for index in range(4):
        entry = mbr[446 + 16 * index:462 + 16 * index]
        start, count = struct.unpack_from("<II", entry, 8)
        if not any(entry):
            continue
        _require(entry[0] in (0, 0x80) and entry[4] != 0 and start > 0 and count > 0,
                 f"Invalid MBR partition {index + 1}")
        entries.append({"index": index + 1, "type": entry[4], "active": entry[0],
                        "start_lba": start, "end_lba": start + count - 1,
                        "sector_count": count, "entry_hex": entry.hex()})
    return entries


def _gpt_copy(disk, sectors, which):
    lba = 1 if which == "primary" else sectors - 1
    other = sectors - 1 if which == "primary" else 1
    table_lba = 2 if which == "primary" else sectors - 33
    header = _read(disk, lba * SECTOR_SIZE, SECTOR_SIZE)
    _require(header[:8] == b"EFI PART", f"{which} GPT signature missing")
    revision, header_size, header_crc, reserved = struct.unpack_from("<IIII", header, 8)
    _require(revision == 0x10000 and 92 <= header_size <= SECTOR_SIZE and reserved == 0,
             f"{which} GPT header format invalid")
    checked = bytearray(header[:header_size])
    checked[16:20] = b"\0" * 4
    computed_header_crc = zlib.crc32(checked)
    _require(header_crc == computed_header_crc, f"{which} GPT header CRC mismatch")
    current, backup, first, last = struct.unpack_from("<QQQQ", header, 24)
    entries_lba, count, entry_size, table_crc = struct.unpack_from("<QIII", header, 72)
    _require((current, backup, first, last, entries_lba, count, entry_size) ==
             (lba, other, 34, sectors - 34, table_lba, 128, 128),
             f"{which} GPT geometry invalid for a Ventoy image")
    _require(first <= last, f"{which} GPT usable range is empty")
    disk_guid = str(uuid.UUID(bytes_le=header[56:72]))
    _require(any(header[56:72]), f"{which} GPT disk GUID is zero")
    table = _read(disk, table_lba * SECTOR_SIZE, count * entry_size)
    computed_table_crc = zlib.crc32(table)
    _require(table_crc == computed_table_crc, f"{which} GPT table CRC mismatch")
    return ({"header_lba": current, "backup_lba": backup,
             "first_usable_lba": first, "last_usable_lba": last,
             "disk_guid": disk_guid, "header_size": header_size,
             "table_lba": entries_lba, "entry_count": count, "entry_size": entry_size,
             "header_crc32": header_crc, "computed_header_crc32": computed_header_crc,
             "table_crc32": table_crc, "computed_table_crc32": computed_table_crc,
             "header_crc_valid": True, "table_crc_valid": True}, table)


def _gpt_partitions(table):
    partitions = []
    guids = set()
    for index in range(128):
        entry = table[index * 128:(index + 1) * 128]
        if not any(entry[:16]):
            _require(not any(entry), f"Unused GPT entry {index + 1} contains metadata")
            continue
        identity = str(uuid.UUID(bytes_le=entry[16:32]))
        _require(any(entry[16:32]) and identity not in guids, "Missing or duplicate GPT partition GUID")
        guids.add(identity)
        start, end, attributes = struct.unpack_from("<QQQ", entry, 32)
        partitions.append({"index": index + 1,
                           "type_guid": str(uuid.UUID(bytes_le=entry[:16])),
                           "unique_guid": identity, "start_lba": start, "end_lba": end,
                           "sector_count": end - start + 1, "attributes": attributes,
                           "name": entry[56:128].decode("utf-16le").rstrip("\0")})
    return partitions


def _boot_checksum(region):
    checksum = 0
    for index, value in enumerate(region[:11 * SECTOR_SIZE]):
        if index not in (106, 107, 112):
            checksum = (((checksum >> 1) | ((checksum & 1) << 31)) + value) & 0xFFFFFFFF
    return checksum


def _exfat(disk, partition):
    base = partition["start_lba"] * SECTOR_SIZE
    _require(partition["sector_count"] >= 24, "exFAT partition is too small")
    main = _read(disk, base, 12 * SECTOR_SIZE)
    backup = _read(disk, base + 12 * SECTOR_SIZE, 12 * SECTOR_SIZE)
    for name, region in (("main", main), ("backup", backup)):
        _require(region[3:11] == b"EXFAT   " and region[510:512] == b"\x55\xaa",
                 f"{name} exFAT boot signature invalid")
        checksum = _boot_checksum(region)
        _require(region[11 * SECTOR_SIZE:] == struct.pack("<I", checksum) * 128,
                 f"{name} exFAT boot checksum mismatch")
    # VolumeFlags and PercentInUse may differ after a normal writable mount.
    normalized = []
    for region in (main, backup):
        clean = bytearray(region[:11 * SECTOR_SIZE])
        for index in (106, 107, 112):
            clean[index] = 0
        normalized.append(clean)
    _require(normalized[0] == normalized[1], "exFAT boot copies disagree")
    offset, length = struct.unpack_from("<QQ", main, 64)
    fat_offset, fat_length, heap, count, root, serial = struct.unpack_from("<IIIIII", main, 80)
    revision, flags = struct.unpack_from("<HH", main, 104)
    sector_shift, cluster_shift, fats = main[108:111]
    _require(sector_shift == 9 and cluster_shift <= 16 and fats == 1 and revision == 0x100,
             "Unsupported exFAT sector/cluster/FAT geometry")
    _require(flags & 1 == 0, "exFAT active FAT is invalid for one FAT")
    sectors_per_cluster = 1 << cluster_shift
    cluster_bytes = sectors_per_cluster * SECTOR_SIZE
    _require(offset == partition["start_lba"] and length == partition["sector_count"],
             "exFAT volume geometry differs from its partition")
    _require(0 < count <= 0xFFFFFFF5 and 2 <= root <= count + 1,
             "exFAT cluster count or root cluster invalid")
    _require(fat_offset >= 24 and fat_length * SECTOR_SIZE >= (count + 2) * 4
             and fat_offset + fat_length <= heap
             and heap + count * sectors_per_cluster <= length,
             "exFAT FAT/cluster heap lies outside its volume or overlaps")
    label = None
    visited = set()
    cluster = root
    done = False
    while not done:
        _require(2 <= cluster <= count + 1 and cluster not in visited,
                 "exFAT root directory has an invalid or cyclic FAT chain")
        visited.add(cluster)
        _require(len(visited) * cluster_bytes <= _ROOT_SCAN_LIMIT,
                 "exFAT root directory exceeds the bounded metadata scan")
        # Scan in sectors so even a 32 MiB cluster never becomes a large read.
        cluster_offset = base + heap * SECTOR_SIZE + (cluster - 2) * cluster_bytes
        for sector in range(sectors_per_cluster):
            data = _read(disk, cluster_offset + sector * SECTOR_SIZE, SECTOR_SIZE)
            for index in range(0, SECTOR_SIZE, 32):
                entry = data[index:index + 32]
                if entry[0] == 0:
                    done = True
                    break
                if entry[0] == 0x83:
                    _require(label is None and entry[1] <= 11, "Invalid or duplicate exFAT label entry")
                    label = entry[2:2 + entry[1] * 2].decode("utf-16le")
            if done:
                break
        next_cluster, = struct.unpack("<I", _read(disk, base + fat_offset * SECTOR_SIZE + cluster * 4, 4))
        _require(next_cluster >= 0xFFFFFFF8 or 2 <= next_cluster <= count + 1,
                 "exFAT root directory references a free, bad, or invalid cluster")
        if done or next_cluster >= 0xFFFFFFF8:
            break
        cluster = next_cluster
    return {"label": label if label is not None else "", "volume_serial": serial,
            "partition_offset_lba": offset, "volume_length_sectors": length,
            "sector_size": SECTOR_SIZE, "cluster_size": cluster_bytes,
            "fat_offset_sectors": fat_offset, "fat_length_sectors": fat_length,
            "cluster_heap_offset_sectors": heap, "cluster_count": count,
            "root_directory_cluster": root, "boot_checksum": _boot_checksum(main),
            "main_boot_checksum_valid": True, "backup_boot_checksum_valid": True}


def _inspect(disk, size, expected_style):
    _require(expected_style in ("mbr", "gpt"), "expected_style must be 'mbr' or 'gpt'")
    sectors = size // SECTOR_SIZE
    mbr = _read(disk, 0, SECTOR_SIZE)
    _require(mbr[510:512] == b"\x55\xaa", "MBR boot signature missing")
    entries = _mbr_entries(mbr)
    protective = bool(entries and entries[0]["type"] == 0xEE)
    _require(protective == (expected_style == "gpt"), "Partition style differs from expected_style")
    gpt = None
    if expected_style == "gpt":
        _require(len(entries) == 1 and entries[0]["index"] == 1 and entries[0]["active"] == 0
                 and entries[0]["start_lba"] == 1
                 and entries[0]["sector_count"] == min(sectors - 1, 0xFFFFFFFF),
                 "Invalid protective MBR")
        primary, primary_table = _gpt_copy(disk, sectors, "primary")
        backup, backup_table = _gpt_copy(disk, sectors, "backup")
        _require(primary["disk_guid"] == backup["disk_guid"], "GPT disk GUIDs disagree")
        _require(primary_table == backup_table, "GPT tables disagree")
        partitions = _gpt_partitions(primary_table)
        gpt = {"primary": primary, "backup": backup}
        first_usable, last_usable = 34, sectors - 34
    else:
        _require(all(p["type"] not in (0x05, 0x0F, 0x85, 0xEE) for p in entries),
                 "Extended or protective partitions are unsupported in a Ventoy MBR")
        partitions = entries
        first_usable, last_usable = 1, sectors - 1
    _require(len(partitions) >= 2 and [p["index"] for p in partitions[:2]] == [1, 2],
             "Missing Ventoy data or VTOYEFI partition")
    for partition in partitions:
        _require(first_usable <= partition["start_lba"] <= partition["end_lba"] <= last_usable,
                 f"Partition {partition['index']} lies outside the usable disk")
    ordered = sorted(partitions, key=lambda p: p["start_lba"])
    _require(all(a["end_lba"] < b["start_lba"] for a, b in zip(ordered, ordered[1:])),
             "Partitions overlap")
    data, efi = partitions[:2]
    _require(data["start_lba"] == 2048 and efi["start_lba"] == data["end_lba"] + 1
             and efi["sector_count"] == 65536, "Invalid Ventoy partition layout")
    if gpt:
        _require(data["type_guid"] == efi["type_guid"] == _BASIC_DATA_GUID
                 and efi["name"] == "VTOYEFI" and efi["attributes"] == 1 << 63,
                 "Invalid Ventoy GPT partition metadata")
    else:
        _require(data["type"] == 0x07 and data["active"] == 0x80
                 and efi["type"] == 0xEF and efi["active"] == 0,
                 "Invalid Ventoy MBR partition metadata")
    return {"style": expected_style, "size_bytes": size, "sector_size": SECTOR_SIZE,
            "total_sectors": sectors, "partitions": partitions,
            "reserved_bytes": (last_usable - efi["end_lba"]) * SECTOR_SIZE,
            "identity": {"ventoy_uuid": mbr[384:400].hex(),
                         "mbr_disk_signature": mbr[440:444].hex(),
                         "gpt_disk_guid": gpt["primary"]["disk_guid"] if gpt else None},
            "mbr": {"boot_signature_valid": True, "protective": protective, "entries": entries},
            "gpt": gpt, "exfat": _exfat(disk, data)}


def inspect_image(path, expected_style: str, expected_secure_boot: bool | None = None) -> dict:
    """Validate a detached regular-file Ventoy image; return JSON-safe metadata.

    Supports the Ventoy 512-byte sector layout, single-FAT exFAT, and 128x128
    GPT tables. Raises ValueError for corrupt or unsupported image structures.
    The VTOYEFI filesystem is inspected only when expected_secure_boot is a
    bool: the result then has a "secure_boot" entry (see
    inspect_vtoyefi_secure_boot) whose state must match. The default keeps
    the snapshot independent of VTOYEFI contents for existing callers.
    """
    _require(expected_secure_boot is None or isinstance(expected_secure_boot, bool),
             "expected_secure_boot must be True, False, or None")
    with _open_image(path) as (disk, size):
        snapshot = _inspect(disk, size, expected_style)
        if expected_secure_boot is not None:
            snapshot["secure_boot"] = _vtoyefi_secure_boot(disk, snapshot["partitions"][1])
            _require_secure_boot(snapshot["secure_boot"], expected_secure_boot)
        return snapshot


def image_snapshot(path, expected_style: str, expected_secure_boot: bool | None = None) -> dict:
    """Alias for strict inspection, suitable for equality before/after repair."""
    return inspect_image(path, expected_style, expected_secure_boot)


# VTOYEFI Secure Boot files, from the official 1.1.18 ventoy.disk.img and the
# `vtoycli partresize -s` step that Ventoy2Disk.sh -S runs (vtoycli/partresize.c,
# secureboot_proc). Enabled x64 chain: shim BOOTX64.EFI -> Ventoy-signed
# fbx64.efi -> grubx64_real.efi, trusted through the enrolled MOK certificate.
# Disabling copies grubx64_real.efi over BOOTX64.EFI and deletes the shim files;
# the same happens for IA32 when grubia32_real.efi exists. fbx64.efi is kept.
_BOOTX64 = "/EFI/BOOT/BOOTX64.EFI"
_FBX64 = "/EFI/BOOT/fbx64.efi"
_GRUBX64_REAL = "/EFI/BOOT/grubx64_real.efi"
_BOOTIA32 = "/EFI/BOOT/BOOTIA32.EFI"
_GRUBIA32_REAL = "/EFI/BOOT/grubia32_real.efi"
MOK_CERTIFICATE_PATH = "/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"
_SECURE_BOOT_X64 = (_GRUBX64_REAL, "/EFI/BOOT/mmx64.efi", MOK_CERTIFICATE_PATH)
_SECURE_BOOT_IA32 = ("/EFI/BOOT/grubia32.efi", _GRUBIA32_REAL, "/EFI/BOOT/mmia32.efi")
# Names from older payloads. 1.1.18 does not ship them, but partresize -s removes them.
_SECURE_BOOT_LEGACY = ("/EFI/BOOT/grubx64.efi", "/EFI/BOOT/MokManager.efi")
SECURE_BOOT_FILES = (_BOOTX64, *_SECURE_BOOT_X64, *_SECURE_BOOT_LEGACY, _BOOTIA32, *_SECURE_BOOT_IA32)
_SECURE_BOOT_REPORTED_FILES = (*SECURE_BOOT_FILES, _FBX64)
# Every shim since 15.3 carries this SBAT entry; GRUB's own images do not.
_SHIM_SBAT = re.compile(rb"shim,[0-9]+,UEFI shim")
_FAT_FILE_LIMIT = 16 * 1024 * 1024
_FAT_DIRECTORY_LIMIT = 1024 * 1024


def _fat16_volume(disk, partition):
    """Validate the VTOYEFI FAT16 boot sector and load its first FAT."""
    base = partition["start_lba"] * SECTOR_SIZE
    boot = _read(disk, base, SECTOR_SIZE)
    _require(boot[510:512] == b"\x55\xaa", "VTOYEFI boot sector signature missing")
    (bytes_per_sector, sectors_per_cluster, reserved, fats, root_entries,
     total16, _media, fat_sectors) = struct.unpack_from("<HBHBHHBH", boot, 11)
    total = total16 or struct.unpack_from("<I", boot, 32)[0]
    _require(bytes_per_sector == SECTOR_SIZE and sectors_per_cluster in (1, 2, 4, 8, 16, 32, 64, 128)
             and reserved >= 1 and fats in (1, 2) and root_entries > 0
             and root_entries * 32 % SECTOR_SIZE == 0 and fat_sectors > 0
             and 0 < total <= partition["sector_count"],
             "Unsupported VTOYEFI FAT geometry")
    root_start = reserved + fats * fat_sectors
    data_start = root_start + root_entries * 32 // SECTOR_SIZE
    _require(data_start < total, "VTOYEFI FAT metadata exceeds its volume")
    clusters = (total - data_start) // sectors_per_cluster
    _require(4085 <= clusters < 65525, "VTOYEFI is not a FAT16 volume")
    _require(fat_sectors * SECTOR_SIZE >= (clusters + 2) * 2, "VTOYEFI FAT is too small for its clusters")
    return {"disk": disk, "clusters": clusters, "cluster_bytes": sectors_per_cluster * SECTOR_SIZE,
            "fat": _read(disk, base + reserved * SECTOR_SIZE, fat_sectors * SECTOR_SIZE),
            "root_offset": base + root_start * SECTOR_SIZE, "root_bytes": root_entries * 32,
            "data_offset": base + data_start * SECTOR_SIZE,
            "label": boot[43:54].decode("ascii", "replace").rstrip() if boot[38] == 0x29 else ""}


def _fat_chain(volume, first, limit):
    chain = []
    seen = set()
    cluster = first
    while True:
        _require(2 <= cluster <= volume["clusters"] + 1 and cluster not in seen,
                 "VTOYEFI has an invalid, free, or cyclic FAT chain")
        seen.add(cluster)
        chain.append(cluster)
        _require(len(chain) * volume["cluster_bytes"] <= limit, "VTOYEFI chain exceeds the bounded read")
        cluster, = struct.unpack_from("<H", volume["fat"], cluster * 2)
        if cluster >= 0xFFF8:
            return chain


def _fat_read_chain(volume, chain):
    """Read clusters, merging contiguous runs into single reads."""
    data = bytearray()
    index = 0
    while index < len(chain):
        run = 1
        while index + run < len(chain) and chain[index + run] == chain[index] + run:
            run += 1
        offset = volume["data_offset"] + (chain[index] - 2) * volume["cluster_bytes"]
        data += _read(volume["disk"], offset, run * volume["cluster_bytes"])
        index += run
    return bytes(data)


def _fat_short_checksum(short):
    checksum = 0
    for value in short:
        checksum = (((checksum & 1) << 7) + (checksum >> 1) + value) & 0xFF
    return checksum


def _fat_entries(raw):
    """Directory entries with long names; deleted entries and volume labels are skipped."""
    entries = []
    parts, count, checksum = {}, 0, None
    for offset in range(0, len(raw) - 31, 32):
        entry = raw[offset:offset + 32]
        if entry[0] == 0:
            break
        if entry[0] == 0xE5:
            parts, count, checksum = {}, 0, None
            continue
        attributes = entry[11]
        if (attributes & 0x3F) == 0x0F:
            order = entry[0] & 0x1F
            if entry[0] & 0x40:
                parts, count, checksum = {}, order, entry[13]
            if 1 <= order <= count and entry[13] == checksum:
                parts[order] = entry[1:11] + entry[14:26] + entry[28:32]
            continue
        if attributes & 0x08:
            parts, count, checksum = {}, 0, None
            continue
        short = entry[:11]
        base, extension = short[:8].rstrip(b" "), short[8:].rstrip(b" ")
        if base[:1] == b"\x05":
            base = b"\xe5" + base[1:]
        if entry[12] & 0x08:
            base = base.lower()
        if entry[12] & 0x10:
            extension = extension.lower()
        name = base.decode("cp437") + ("." + extension.decode("cp437") if extension else "")
        if count and checksum == _fat_short_checksum(short) and set(parts) == set(range(1, count + 1)):
            name = b"".join(parts[index] for index in range(1, count + 1)).decode("utf-16le", "replace")
            name = name.split("\0", 1)[0]
        parts, count, checksum = {}, 0, None
        if name in (".", ".."):
            continue
        cluster, size = struct.unpack_from("<HI", entry, 26)
        entries.append({"name": name, "directory": bool(attributes & 0x10), "cluster": cluster, "size": size})
    return entries


def _fat_lookup(volume, path):
    """Return the file entry for an absolute path, case-insensitively, or None."""
    raw = _read(volume["disk"], volume["root_offset"], volume["root_bytes"])
    parts = PurePosixPath(path).parts[1:]
    for index, part in enumerate(parts):
        matches = [entry for entry in _fat_entries(raw) if entry["name"].casefold() == part.casefold()]
        _require(len(matches) <= 1, f"VTOYEFI has duplicate entries for {path}")
        if not matches:
            return None
        entry = matches[0]
        if index == len(parts) - 1:
            _require(not entry["directory"], f"VTOYEFI {path} is a directory, not a file")
            return entry
        if not entry["directory"]:
            return None
        raw = _fat_read_chain(volume, _fat_chain(volume, entry["cluster"], _FAT_DIRECTORY_LIMIT))
    return None


def _fat_read_file(volume, entry):
    if entry["size"] == 0:
        _require(entry["cluster"] == 0, f"Empty VTOYEFI file {entry['name']} owns clusters")
        return b""
    _require(entry["size"] <= _FAT_FILE_LIMIT, f"VTOYEFI file {entry['name']} exceeds the bounded read")
    chain = _fat_chain(volume, entry["cluster"], _FAT_FILE_LIMIT + volume["cluster_bytes"])
    _require(len(chain) == -(-entry["size"] // volume["cluster_bytes"]),
             f"VTOYEFI file {entry['name']} size disagrees with its FAT chain")
    return _fat_read_chain(volume, chain)[:entry["size"]]


def _classify_secure_boot(contents):
    present = set(contents)
    problems = []
    boot = contents.get(_BOOTX64)
    shim = boot is not None and _SHIM_SBAT.search(boot) is not None
    ia32_shim = _BOOTIA32 in contents and _SHIM_SBAT.search(contents[_BOOTIA32]) is not None
    x64 = [path for path in _SECURE_BOOT_X64 if path in present]
    legacy = [path for path in _SECURE_BOOT_LEGACY if path in present]
    ia32 = [path for path in _SECURE_BOOT_IA32 if path in present]
    if boot is None:
        problems.append("BOOTX64.EFI is missing")
    if shim:
        state = "enabled"
        missing = [path for path in _SECURE_BOOT_X64 if path not in present]
        if missing:
            problems.append("Shim BOOTX64.EFI without " + ", ".join(missing))
        elif contents[_GRUBX64_REAL] == boot or _SHIM_SBAT.search(contents[_GRUBX64_REAL]):
            problems.append("grubx64_real.efi is not Ventoy's GRUB behind the shim")
        if _FBX64 not in present and "/EFI/BOOT/grubx64.efi" not in present:
            problems.append(f"Shim BOOTX64.EFI without {_FBX64} or /EFI/BOOT/grubx64.efi")
        if ia32 or _BOOTIA32 in present:
            missing = [path for path in (_BOOTIA32, *_SECURE_BOOT_IA32) if path not in present]
            if missing:
                problems.append("IA32 Secure Boot files missing: " + ", ".join(missing))
            elif not ia32_shim or contents[_BOOTIA32] == contents[_GRUBIA32_REAL]:
                problems.append("BOOTIA32.EFI is not a shim in front of grubia32_real.efi")
    else:
        state = "disabled"
        leftovers = x64 + legacy + ia32
        if leftovers:
            problems.append("Secure Boot files remain beside a non-shim BOOTX64.EFI: " + ", ".join(leftovers))
        if ia32_shim:
            problems.append("BOOTIA32.EFI is still a shim")
    return ("inconsistent" if problems else state), problems, shim, ia32_shim


def _vtoyefi_secure_boot(disk, partition):
    volume = _fat16_volume(disk, partition)
    contents = {}
    for path in _SECURE_BOOT_REPORTED_FILES:
        entry = _fat_lookup(volume, path)
        if entry is not None:
            contents[path] = _fat_read_file(volume, entry)
    state, problems, shim, ia32_shim = _classify_secure_boot(contents)
    files = {path: ({"size": len(contents[path]), "sha256": hashlib.sha256(contents[path]).hexdigest()}
                    if path in contents else None) for path in _SECURE_BOOT_REPORTED_FILES}
    return {"state": state, "enabled": {"enabled": True, "disabled": False}.get(state),
            "volume_label": volume["label"], "bootx64_is_shim": shim, "bootia32_is_shim": ia32_shim,
            "problems": problems, "files": files}


def _require_secure_boot(secure_boot, expected):
    _require(secure_boot["enabled"] is expected,
             f"VTOYEFI Secure Boot is {secure_boot['state']}, expected "
             f"{'enabled' if expected else 'disabled'}: {'; '.join(secure_boot['problems']) or 'no problems'}")


def _ventoy_partitions(disk, size):
    mbr = _read(disk, 0, SECTOR_SIZE)
    return _inspect(disk, size, "gpt" if mbr[450] == 0xEE else "mbr")["partitions"]


def inspect_vtoyefi_secure_boot(image_path, expected: bool | None = None) -> dict:
    """Classify Secure Boot support in a detached Ventoy image's VTOYEFI FAT16.

    Detects MBR or GPT, validates the whole Ventoy layout, and reads only
    VTOYEFI metadata and its bootloader files. state is "enabled" (shim
    BOOTX64.EFI with grubx64_real.efi, mmx64.efi and the MOK certificate, plus a
    complete IA32 set when present), "disabled" (Ventoy's GRUB as BOOTX64.EFI and
    no shim files), or "inconsistent" with the reasons in problems. Sizes and
    SHA-256s of the relevant files are included. When expected is a bool, a
    different state raises ValueError.
    """
    with _open_image(image_path) as (disk, size):
        result = _vtoyefi_secure_boot(disk, _ventoy_partitions(disk, size)[1])
    if expected is not None:
        _require_secure_boot(result, expected)
    return result


def _der_certificate(data):
    """Require exactly one DER SEQUENCE whose body starts with tbsCertificate."""
    _require(len(data) >= 4 and data[0] == 0x30, "MOK certificate is not DER")
    if data[1] < 0x80:
        length, header = data[1], 2
    else:
        count = data[1] & 0x7F
        _require(1 <= count <= 4 and len(data) > 2 + count, "MOK certificate has an invalid DER length")
        length, header = int.from_bytes(data[2:2 + count], "big"), 2 + count
    _require(header + length == len(data) and length > 0 and data[header] == 0x30,
             "MOK certificate is not a single DER X.509 certificate")


def extract_vtoyefi_mok_certificate(image_path, output_path) -> dict:
    """Copy VTOYEFI's /ENROLL_THIS_KEY_IN_MOKMANAGER.cer to a new file.

    The certificate must be one DER X.509 structure. output_path must not exist.
    Returns {path, size, sha256}. Raises ValueError when VTOYEFI has no certificate,
    as after Secure Boot support was disabled.
    """
    with _open_image(image_path) as (disk, size):
        volume = _fat16_volume(disk, _ventoy_partitions(disk, size)[1])
        entry = _fat_lookup(volume, MOK_CERTIFICATE_PATH)
        _require(entry is not None, "VTOYEFI has no Ventoy MOK certificate; Secure Boot support is disabled")
        data = _fat_read_file(volume, entry)
    _der_certificate(data)
    output = Path(output_path)
    with output.open("xb") as certificate:
        certificate.write(data)
        certificate.flush()
        os.fsync(certificate.fileno())
    return {"path": str(output), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _check_exfat(loop):
    """Check the volume with exfatprogs, independent of Vendroid and the FUSE mount."""
    result = subprocess.run(["sudo", "-n", "fsck.exfat", "-n", loop],
                            capture_output=True, text=True)
    _require(result.returncode == 0,
             f"fsck.exfat rejected the data partition:\n{result.stdout}{result.stderr}")


def _wait_for_detach(loop, sys_block=Path("/sys/block"), timeout=15.0):
    """Wait for the kernel to release a loop device.

    losetup --detach only marks a busy device, and exfat-fuse can hold it for a moment
    after umount returns. Boot validation rejects any image still backing a loop device.
    """
    backing = sys_block / Path(loop).name / "loop" / "backing_file"
    deadline = time.monotonic() + timeout
    while backing.exists():
        _require(time.monotonic() < deadline, f"{loop} stayed attached after detach")
        time.sleep(0.05)


@contextmanager
def mounted_data_partition(path, writable=False):
    """Yield a Path for partition 1, only after the caller detached QEMU.

    Linux requires sudo -n access to losetup, fsck.exfat, mount.exfat-fuse and
    umount. The volume must pass fsck.exfat before it is mounted.
    The loop device is read-only unless writable=True. Cleanup always
    attempts unmount and detach, including when the context body raises.
    """
    def ventoy_data_partition(disk, size):
        mbr = _read(disk, 0, SECTOR_SIZE)
        style = "gpt" if mbr[450] == 0xEE else "mbr"
        return _inspect(disk, size, style)["partitions"][0]

    with _mounted_partition(path, ventoy_data_partition, writable) as root:
        yield root


@contextmanager
def _mounted_partition(path, select_partition, writable):
    """Check and mount the exFAT partition that select_partition(disk, size) validates."""
    _require(sys.platform.startswith("linux"), "Image mounting requires Linux")
    with _open_image(path, writable) as (disk, size):
        data = select_partition(disk, size)
        with ExitStack() as cleanup:
            root = Path(tempfile.mkdtemp(prefix="vendroid-data-"))
            # Never recursively delete a directory that may still be mounted.
            cleanup.callback(os.rmdir, root)
            command = ["sudo", "-n", "losetup", "--find", "--show",
                       "--offset", str(data["start_lba"] * SECTOR_SIZE),
                       "--sizelimit", str(data["sector_count"] * SECTOR_SIZE)]
            if not writable:
                command.append("--read-only")
            # Hold this exact regular file open throughout the mount lifetime.
            command += ["--", f"/proc/{os.getpid()}/fd/{disk.fileno()}"]
            loop = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
            _require(re.fullmatch(r"/dev/loop[0-9]+", loop) is not None, "Unexpected losetup device output")
            cleanup.callback(_wait_for_detach, loop)
            cleanup.callback(subprocess.run, ["sudo", "-n", "losetup", "--detach", loop], check=True)
            _check_exfat(loop)
            options = "rw" if writable else "ro"
            options += f",uid={os.getuid()},gid={os.getgid()},umask=077,allow_other,default_permissions"
            subprocess.run(["sudo", "-n", "mount.exfat-fuse", "-o", options,
                            loop, str(root)], check=True)
            cleanup.callback(subprocess.run, ["sudo", "-n", "umount", str(root)], check=True)
            yield root


_CLEARED_DATA_START = 2048
_EDGE_WIPE_BYTES = 2 * 1024 * 1024


def _require_zero(disk, offset, length, message):
    """Check a byte range in bounded reads so a large span never becomes one read."""
    position = offset
    while position < offset + length:
        chunk = min(1024 * 1024, offset + length - position)
        _require(not any(_read(disk, position, chunk)), message)
        position += chunk


def _cleared_exfat_layout(disk, size):
    """Validate the single exFAT partition that Clear Ventoy leaves behind."""
    sectors = size // SECTOR_SIZE
    _require(sectors > _CLEARED_DATA_START + 34, "Image is too small for a cleared drive")
    mbr = _read(disk, 0, SECTOR_SIZE)
    _require(mbr[510:512] == b"\x55\xaa", "MBR boot signature missing")
    # Ventoy's boot.img and core.img must be gone, not only unreferenced.
    _require(not any(mbr[:440]), "MBR boot code remains after clearing")
    entries = _mbr_entries(mbr)
    _require(len(entries) == 1 and entries[0]["index"] == 1,
             "A cleared drive must have exactly one partition entry")
    gpt = None
    if entries[0]["type"] == 0xEE:
        _require(entries[0]["active"] == 0 and entries[0]["start_lba"] == 1
                 and entries[0]["sector_count"] == min(sectors - 1, 0xFFFFFFFF),
                 "Invalid protective MBR")
        primary, primary_table = _gpt_copy(disk, sectors, "primary")
        backup, backup_table = _gpt_copy(disk, sectors, "backup")
        _require(primary["disk_guid"] == backup["disk_guid"], "GPT disk GUIDs disagree")
        _require(primary_table == backup_table, "GPT tables disagree")
        partitions = _gpt_partitions(primary_table)
        _require(len(partitions) == 1 and partitions[0]["index"] == 1,
                 "A cleared GPT drive must have exactly one partition")
        partition = partitions[0]
        _require(partition["type_guid"] == _BASIC_DATA_GUID and partition["name"] != "VTOYEFI"
                 and partition["attributes"] == 0,
                 "Cleared GPT partition must be an ordinary basic data partition")
        _require(partition["start_lba"] == _CLEARED_DATA_START
                 and partition["end_lba"] == sectors - 34,
                 "Cleared GPT partition must span the usable disk from 1 MiB")
        gpt = {"primary": primary, "backup": backup}
        style, gap_start = "gpt", 34
    else:
        partition = entries[0]
        _require(partition["type"] == 0x07 and partition["active"] == 0,
                 "Cleared MBR partition must be an inactive exFAT (0x07) partition")
        _require(partition["start_lba"] == _CLEARED_DATA_START
                 and partition["sector_count"] == sectors - _CLEARED_DATA_START,
                 "Cleared MBR partition must span the disk from 1 MiB")
        # A stale backup GPT would let tools rediscover the old Ventoy layout.
        _require_zero(disk, (sectors - 33) * SECTOR_SIZE, 33 * SECTOR_SIZE,
                      "Stale GPT data remains in the last 33 sectors")
        style, gap_start = "mbr", 1
    _require_zero(disk, gap_start * SECTOR_SIZE, (_CLEARED_DATA_START - gap_start) * SECTOR_SIZE,
                  "Ventoy boot data remains before the data partition")
    return {"style": style, "size_bytes": size, "sector_size": SECTOR_SIZE,
            "total_sectors": sectors, "partition": partition,
            "mbr_disk_signature": mbr[440:444].hex(), "gpt": gpt,
            "exfat": _exfat(disk, partition)}


def inspect_cleared_exfat(image_path) -> dict:
    """Validate a detached image left by Clear Ventoy's exFAT mode, without mounting it.

    Accepts MBR with one inactive 0x07 partition from LBA 2048 to the end, or a
    protective MBR plus a GPT with one basic data partition from LBA 2048 to the
    last usable LBA. Raises ValueError for any Ventoy remnant or other layout.
    """
    with _open_image(image_path) as (disk, size):
        return _cleared_exfat_layout(disk, size)


def verify_cleared_exfat(image_path, expected_label=None) -> dict:
    """Prove that a detached cleared image holds one usable exFAT volume.

    Checks the layout, runs fsck.exfat -n, writes files through a writable mount,
    and then reads them back through a fresh read-only mount, which checks the
    volume again. Uses the same sudo -n tools as mounted_data_partition.
    """
    snapshot = inspect_cleared_exfat(image_path)
    if expected_label is not None:
        _require(snapshot["exfat"]["label"] == expected_label,
                 f"Cleared exFAT label {snapshot['exfat']['label']!r} != {expected_label!r}")

    def cleared_partition(disk, size):
        return _cleared_exfat_layout(disk, size)["partition"]

    with _mounted_partition(image_path, cleared_partition, writable=True) as root:
        hashes = create_preservation_files(root)
    with _mounted_partition(image_path, cleared_partition, writable=False) as root:
        verify_preservation_files(root, hashes)
    snapshot["round_trip_files"] = sorted(hashes)
    return snapshot


def _probe_tool(command):
    return subprocess.run(command, capture_output=True, text=True,
                          env={**os.environ, "LC_ALL": "C"})


def verify_cleared_unallocated(image_path, previous_snapshot=None) -> dict:
    """Prove that a detached image left by Clear Ventoy's unallocated mode is blank.

    The first and last 2 MiB must be zero, so no MBR signature and no GPT header
    remains at LBA 1 or the last LBA. When previous_snapshot (an inspect_image
    result taken before clearing) is given, the first and last MiB of the old
    VTOYEFI partition must be zero too. sfdisk and blkid must then find no
    partition table or filesystem. Requires Linux; no sudo is needed.
    """
    _require(sys.platform.startswith("linux"), "Partition probing requires Linux")
    with _open_image(image_path) as (disk, size):
        sectors = size // SECTOR_SIZE
        mbr = _read(disk, 0, SECTOR_SIZE)
        _require(mbr[510:512] != b"\x55\xaa", "MBR boot signature remains after clearing")
        _require(_read(disk, SECTOR_SIZE, 8) != b"EFI PART", "Primary GPT header remains after clearing")
        _require(_read(disk, (sectors - 1) * SECTOR_SIZE, 8) != b"EFI PART",
                 "Backup GPT header remains after clearing")
        edge = min(_EDGE_WIPE_BYTES, size)
        _require_zero(disk, 0, edge, "The first 2 MiB are not blank")
        _require_zero(disk, size - edge, edge, "The last 2 MiB are not blank")
        if previous_snapshot is not None:
            efi = previous_snapshot["partitions"][1]
            _require(previous_snapshot["size_bytes"] == size, "previous_snapshot is for a different image size")
            start = efi["start_lba"] * SECTOR_SIZE
            length = efi["sector_count"] * SECTOR_SIZE
            wipe = min(1024 * 1024, length)
            _require_zero(disk, start, wipe, "The start of the old VTOYEFI partition is not blank")
            _require_zero(disk, start + length - wipe, wipe, "The end of the old VTOYEFI partition is not blank")
        # Probe this exact open file, independently of Vendroid's own scanner.
        device = f"/proc/{os.getpid()}/fd/{disk.fileno()}"
        sfdisk = _probe_tool(["sfdisk", "--dump", device])
        _require(sfdisk.returncode != 0 and "does not contain a recognized partition table" in sfdisk.stderr,
                 f"sfdisk found a partition table:\n{sfdisk.stdout}{sfdisk.stderr}")
        # blkid exits 2 when low-level probing finds nothing.
        blkid = _probe_tool(["blkid", "--probe", "--output", "export", device])
        _require(blkid.returncode == 2 and not blkid.stdout.strip(),
                 f"blkid found a signature (exit {blkid.returncode}):\n{blkid.stdout}{blkid.stderr}")
    return {"size_bytes": size, "sector_size": SECTOR_SIZE, "total_sectors": sectors,
            "blank_edge_bytes": edge, "checked_old_vtoyefi": previous_snapshot is not None,
            "sfdisk": "no partition table", "blkid": "no signature"}


def _preservation_path(root, relative):
    relative_path = PurePosixPath(relative)
    _require(bool(relative) and not relative_path.is_absolute()
             and ".." not in relative_path.parts and "\\" not in relative and ":" not in relative,
             "Preservation paths must be relative and remain inside mount_root")
    candidate = root.joinpath(*relative_path.parts)
    _require(candidate.resolve().is_relative_to(root) and candidate != root,
             "Preservation path escapes mount_root")
    current = root
    for part in relative_path.parts:
        current = current / part
        _require(not current.is_symlink(), "Preservation paths cannot contain symlinks")
    return candidate


def _file_sha256(path):
    _require(stat.S_ISREG(path.lstat().st_mode), f"Preservation file is not regular: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def create_preservation_files(mount_root) -> dict:
    """Create deterministic test files without overwriting; return relative SHA256s."""
    root = Path(mount_root).resolve(strict=True)
    _require(root.is_dir(), "mount_root must be a directory")
    payloads = {
        "vendroid-preservation/readme.txt": b"Vendroid preservation fixture\nKeep this across repair and update.\n",
        "vendroid-preservation/pattern.bin": bytes(range(256)) * 4097,
        "vendroid-preservation/nested/deeper/empty.dat": b"",
        "vendroid-preservation/nested/Unicode-\u00e9-\u4e2d\u6587/\u0645\u0644\u0641.txt": "Ventoy \u2014 \u4fdd\u7559 \u0627\u0644\u0628\u064a\u0627\u0646\u0627\u062a\n".encode("utf-8"),
    }
    paths = {name: _preservation_path(root, name) for name in payloads}
    _require(all(not path.exists() for path in paths.values()), "Preservation fixture already exists")
    for name, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(payloads[name])
            output.flush()
            os.fsync(output.fileno())
    return {name: _file_sha256(path) for name, path in paths.items()}


def verify_preservation_files(mount_root, expected_hashes) -> None:
    """Raise on missing files, unsafe paths or SHA256 mismatches."""
    root = Path(mount_root).resolve(strict=True)
    _require(root.is_dir() and bool(expected_hashes), "A directory and nonempty manifest are required")
    for relative, expected in expected_hashes.items():
        path = _preservation_path(root, relative)
        actual = _file_sha256(path)
        _require(actual == expected, f"Preservation SHA256 mismatch: {relative}")


def damage_gpt_header(path, which) -> dict:
    """Flip one bit in the selected header's CRC field, fsync, return baseline.

    which is 'primary' or 'backup'. A fully valid baseline is mandatory; this
    intentionally prevents damaging the remaining copy of an unhealthy image.
    """
    _require(which in ("primary", "backup"), "which must be 'primary' or 'backup'")
    with _open_image(path, writable=True) as (disk, size):
        baseline = _inspect(disk, size, "gpt")
        offset = baseline["gpt"][which]["header_lba"] * SECTOR_SIZE + 16
        original = _read(disk, offset, 1)
        disk.seek(offset)
        disk.write(bytes([original[0] ^ 1]))
        disk.flush()
        os.fsync(disk.fileno())
        return baseline


def _stage_payload(bundle, member, target, expected_size):
    """Decode before touching the disk; reject short and oversized payloads."""
    with bundle.extractfile(member) as compressed:
        with lzma.LZMAFile(compressed) as source:
            copied = 0
            while True:
                block = source.read(min(1024 * 1024, expected_size + 1 - copied))
                if not block:
                    break
                copied += len(block)
                _require(copied <= expected_size, f"Oversized payload: {member.name}")
                target.write(block)
    _require(copied == expected_size, f"Truncated payload: {member.name}")
    target.seek(0)


def _hash_span(source, offset, length):
    digest = hashlib.sha256()
    source.seek(offset)
    while length:
        block = source.read(min(length, 1024 * 1024))
        _require(bool(block), "Truncated payload during readback")
        digest.update(block)
        length -= len(block)
    return digest.hexdigest()


def _copy_span(source, disk, offset, length):
    source.seek(0)
    disk.seek(offset)
    remaining = length
    while remaining:
        block = source.read(min(remaining, 1024 * 1024))
        _require(bool(block), "Truncated staged payload")
        disk.write(block)
        remaining -= len(block)


def seed_payload(path, archive, expected_style: str) -> dict:
    """Seed a detached installed image from a caller-verified official archive.

    The caller pins and SHA256-verifies the Linux tar.gz; this helper performs
    no network access. All three members must share one ventoy-VERSION root.
    Decode and size-check both XZ payloads before writing. Replace boot code,
    core and VTOYEFI, preserving identities, partition tables, the GPT core tail
    at sectors 2040..2047, and all data-partition bytes. Apply the installer's
    GPT patches at MBR byte 92 and disk byte 17908.

    Return {version, snapshot, payload_sha256}. Payload SHA256s are verified by
    reading back only the written regions. snapshot must equal the baseline.
    A write failure can leave a partial payload; use disposable CI images.
    """
    with _open_image(path, writable=True) as (disk, size), ExitStack() as cleanup:
        before = _inspect(disk, size, expected_style)
        _require(Path(archive).is_file(), "Payload archive must be a regular file")
        bundle = cleanup.enter_context(tarfile.open(archive, "r:gz"))
        required = ("boot/boot.img", "boot/core.img.xz", "ventoy/ventoy.disk.img.xz")
        found = {}
        roots = set()
        for member in bundle:
            # Official Linux archives prefix their members with "./".
            member_name = member.name.removeprefix("./")
            for suffix in required:
                if member_name.endswith("/" + suffix):
                    root = member_name[:-(len(suffix) + 1)]
                    _require(re.fullmatch(r"ventoy-[0-9]+\.[0-9]+\.[0-9]+", root) is not None,
                             "Unexpected Ventoy archive root")
                    _require(member.isfile() and suffix not in found,
                             f"Duplicate or non-regular payload: {suffix}")
                    _require(0 < member.size <= 64 * 1024 * 1024, "Invalid archived payload size")
                    roots.add(root)
                    found[suffix] = member
        _require(set(found) == set(required) and len(roots) == 1, "Missing or mixed Ventoy payload members")
        _require(found["boot/boot.img"].size == SECTOR_SIZE, "boot.img must be exactly 512 bytes")
        with bundle.extractfile(found["boot/boot.img"]) as source:
            boot = bytearray(source.read(SECTOR_SIZE))
        _require(len(boot) == SECTOR_SIZE and boot[510:512] == b"\x55\xaa", "Invalid boot.img signature")
        core = cleanup.enter_context(tempfile.TemporaryFile())
        efi = cleanup.enter_context(tempfile.TemporaryFile())
        _stage_payload(bundle, found["boot/core.img.xz"], core, 2047 * SECTOR_SIZE)
        efi_length = before["partitions"][1]["sector_count"] * SECTOR_SIZE
        _stage_payload(bundle, found["ventoy/ventoy.disk.img.xz"], efi, efi_length)
        mbr = _read(disk, 0, SECTOR_SIZE)
        boot[384:400] = mbr[384:400]
        boot[440:512] = mbr[440:512]
        if expected_style == "gpt":
            core_lba, core_sectors = 34, 2014
            boot[92] = 0x22
            core.seek(17908 - core_lba * SECTOR_SIZE)
            core.write(b"\x23")
            core.seek((2040 - core_lba) * SECTOR_SIZE)
            core.write(_read(disk, 2040 * SECTOR_SIZE, 8 * SECTOR_SIZE))
        else:
            core_lba, core_sectors = 1, 2047
        core_length = core_sectors * SECTOR_SIZE
        efi_offset = before["partitions"][1]["start_lba"] * SECTOR_SIZE
        expected_hashes = {"boot": hashlib.sha256(boot).hexdigest(),
                           "core": _hash_span(core, 0, core_length),
                           "vtoyefi": _hash_span(efi, 0, efi_length)}
        disk.seek(0)
        disk.write(boot)
        _copy_span(core, disk, core_lba * SECTOR_SIZE, core_length)
        _copy_span(efi, disk, efi_offset, efi_length)
        disk.flush()
        os.fsync(disk.fileno())
        actual_hashes = {"boot": _hash_span(disk, 0, SECTOR_SIZE),
                         "core": _hash_span(disk, core_lba * SECTOR_SIZE, core_length),
                         "vtoyefi": _hash_span(disk, efi_offset, efi_length)}
        _require(actual_hashes == expected_hashes, "Seeded payload readback mismatch")
        after = _inspect(disk, size, expected_style)
        _require(after == before, "Seeding changed disk identity or filesystem/partition metadata")
        return {"version": next(iter(roots))[len("ventoy-"):], "snapshot": after,
                "payload_sha256": actual_hashes}
