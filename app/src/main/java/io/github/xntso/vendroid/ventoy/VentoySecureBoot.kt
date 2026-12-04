package io.github.xntso.vendroid.ventoy

/**
 * Inspects and toggles Ventoy's Secure Boot EFI layout inside the VTOYEFI FAT16 partition.
 *
 * Matches upstream Ventoy 1.1.18 (`vtoycli/vtoyfat.c` and `vtoycli/partresize.c`):
 * - Secure Boot is enabled when `/EFI/BOOT/grubx64_real.efi` is present.
 * - Disabling Secure Boot removes the shim/MOK files (`BOOTX64.EFI`, `grubx64.efi`,
 *   `MokManager.efi`, `mmx64.efi`, `/ENROLL_THIS_KEY_IN_MOKMANAGER.cer`) and promotes
 *   `grubx64_real.efi` directly to `BOOTX64.EFI` (and similarly for IA32 when present).
 */
internal object VentoySecureBoot {
    const val EFI_BOOT_DIR = "/EFI/BOOT"
    const val BOOT_X64_PATH = "/EFI/BOOT/BOOTX64.EFI"
    const val GRUB_X64_REAL_PATH = "/EFI/BOOT/grubx64_real.efi"
    const val GRUB_X64_PATH = "/EFI/BOOT/grubx64.efi"
    const val MOK_MANAGER_PATH = "/EFI/BOOT/MokManager.efi"
    const val MM_X64_PATH = "/EFI/BOOT/mmx64.efi"
    const val MOK_CERT_PATH = "/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"

    const val BOOT_IA32_PATH = "/EFI/BOOT/BOOTIA32.EFI"
    const val GRUB_IA32_REAL_PATH = "/EFI/BOOT/grubia32_real.efi"
    const val GRUB_IA32_PATH = "/EFI/BOOT/grubia32.efi"
    const val MM_IA32_PATH = "/EFI/BOOT/mmia32.efi"

    private val BOOT_X64_SHORT_NAME = "BOOTX64 EFI".encodeToByteArray()
    private val BOOT_IA32_SHORT_NAME = "BOOTIA32EFI".encodeToByteArray()

    fun isEnabled(device: RawBlockDevice, partitionStartSector: Long): Boolean? =
        runCatching { detect(Fat16Reader(device, partitionStartSector)) }.getOrNull()

    fun detect(fat: Fat16Reader): Boolean? = when {
        fat.fileExists(GRUB_X64_REAL_PATH) -> true
        fat.fileExists(BOOT_X64_PATH) -> false
        else -> null
    }

    fun disable(device: RawBlockDevice, partitionStartSector: Long) {
        val fat = Fat16Reader(device, partitionStartSector)
        val efiBootDir = fat.loadDirectory(EFI_BOOT_DIR)
            ?: throw IllegalStateException("VTOYEFI is missing $EFI_BOOT_DIR.")
        val rootDir = fat.loadDirectory("/")
            ?: throw IllegalStateException("VTOYEFI root directory could not be read.")

        val grubX64Real = efiBootDir.entries.firstOrNull { !it.isDirectory && it.matches("grubx64_real.efi") }
        val grubIa32Real = efiBootDir.entries.firstOrNull { !it.isDirectory && it.matches("grubia32_real.efi") }

        if (grubX64Real == null && grubIa32Real == null) {
            val existingBootX64 = efiBootDir.entries.firstOrNull { !it.isDirectory && it.matches("BOOTX64.EFI") }
                ?: throw IllegalStateException("VTOYEFI is missing $BOOT_X64_PATH.")
            check(existingBootX64.size > 0) { "VTOYEFI $BOOT_X64_PATH is empty." }
            return
        }

        val clustersToFree = mutableListOf<Int>()
        var efiBootModified = false
        var rootModified = false

        if (grubX64Real != null) {
            for (name in listOf("BOOTX64.EFI", "grubx64.efi", "MokManager.efi", "mmx64.efi")) {
                val target = efiBootDir.entries.firstOrNull { !it.isDirectory && it.matches(name) }
                if (target != null) {
                    markDeleted(efiBootDir.rawBytes, target)
                    if (target.firstCluster >= 2) clustersToFree += target.firstCluster
                }
            }
            renameInPlace(efiBootDir.rawBytes, grubX64Real, BOOT_X64_SHORT_NAME)
            efiBootModified = true

            val mokCert = rootDir.entries.firstOrNull {
                !it.isDirectory && it.matches("ENROLL_THIS_KEY_IN_MOKMANAGER.cer")
            }
            if (mokCert != null) {
                markDeleted(rootDir.rawBytes, mokCert)
                if (mokCert.firstCluster >= 2) clustersToFree += mokCert.firstCluster
                rootModified = true
            }
        }

        if (grubIa32Real != null) {
            for (name in listOf("BOOTIA32.EFI", "grubia32.efi", "mmia32.efi")) {
                val target = efiBootDir.entries.firstOrNull { !it.isDirectory && it.matches(name) }
                if (target != null) {
                    markDeleted(efiBootDir.rawBytes, target)
                    if (target.firstCluster >= 2) clustersToFree += target.firstCluster
                }
            }
            renameInPlace(efiBootDir.rawBytes, grubIa32Real, BOOT_IA32_SHORT_NAME)
            efiBootModified = true
        }

        if (efiBootModified) {
            fat.writeDirectory(efiBootDir)
        }
        if (rootModified) {
            fat.writeDirectory(rootDir)
        }
        if (clustersToFree.isNotEmpty()) {
            val fatTable = fat.readFatTable()
            for (firstCluster in clustersToFree) {
                fat.freeClusterChain(fatTable, firstCluster)
            }
            fat.writeFatTables(fatTable)
        }

        val verified = Fat16Reader(device, partitionStartSector)
        check(detect(verified) == false) {
            "VTOYEFI still reports Secure Boot enabled after disabling."
        }
        val expectedX64Size = grubX64Real?.size
        if (expectedX64Size != null) {
            val newBootX64 = verified.findEntry(BOOT_X64_PATH)
            check(newBootX64 != null && !newBootX64.isDirectory && newBootX64.size == expectedX64Size) {
                "Updated $BOOT_X64_PATH did not verify after disabling Secure Boot."
            }
        }
    }

    private fun markDeleted(directoryBytes: ByteArray, entry: Fat16Reader.FatDirectoryEntry) {
        for (lfnOffset in entry.lfnOffsets) {
            directoryBytes[lfnOffset] = Fat16Reader.DELETED_ENTRY_MARKER
        }
        directoryBytes[entry.entryOffset] = Fat16Reader.DELETED_ENTRY_MARKER
    }

    private fun renameInPlace(
        directoryBytes: ByteArray,
        entry: Fat16Reader.FatDirectoryEntry,
        newShortName: ByteArray,
    ) {
        require(newShortName.size == 11) { "FAT 8.3 short name must be 11 bytes" }
        for (lfnOffset in entry.lfnOffsets) {
            directoryBytes[lfnOffset] = Fat16Reader.DELETED_ENTRY_MARKER
        }
        newShortName.copyInto(directoryBytes, entry.entryOffset)
        // Clear NT case flags so the pure uppercase 8.3 name renders uniformly everywhere.
        directoryBytes[entry.entryOffset + 12] = 0
    }
}
