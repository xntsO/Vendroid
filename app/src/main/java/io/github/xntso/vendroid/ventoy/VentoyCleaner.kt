package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.utils.exception.VentoyClearVerificationFailedException
import java.security.SecureRandom

/** What a drive looks like after Ventoy has been removed from it. */
enum class VentoyClearMode {
    /** One 1 MiB-aligned exFAT partition that spans the whole drive. */
    FullDriveExFat,

    /** No partition table, boot code, or Ventoy metadata: the drive is unallocated. */
    Unallocated,
}

data class VentoyClearOptions(
    val mode: VentoyClearMode = VentoyClearMode.FullDriveExFat,
    val label: String = "Ventoy",
    /** Drives above 2 TiB stay behind the same capacity gate as installation. */
    val allowLargeDrives: Boolean = true,
)

data class VentoyClearResult(
    val mode: VentoyClearMode,
    /** The new partition table, or null when the drive was left unallocated. */
    val partitionStyle: VentoyPartitionStyle?,
    val partitionStartSector: Long = 0,
    val partitionSectorCount: Long = 0,
    val exFat: ExFatFormatInfo? = null,
)

/**
 * Removes Ventoy from a drive that the scanner recognizes as a standard Ventoy disk.
 *
 * Every refusal happens before the first write. The wipe covers the MBR, primary GPT, GRUB core
 * gap and the data partition's exFAT boot regions (first 2 MiB), the VTOYEFI filesystem metadata,
 * and the backup GPT and any trailing metadata (last 2 MiB), so no stale Ventoy, GPT, or
 * filesystem signature survives at a location that partitioning tools probe.
 */
class VentoyCleaner(
    private val exFatFormatter: ExFatFormatter = ExFatFormatter(),
    private val scanner: VentoyDiskScanner = VentoyDiskScanner(),
    private val random: SecureRandom = SecureRandom(),
    private val onMediaMutating: () -> Unit = {},
    private val onMediaMutated: () -> Unit = {},
) {
    fun clear(
        device: RawBlockDevice,
        options: VentoyClearOptions = VentoyClearOptions(),
        onProgress: (VentoyInstallProgress) -> Unit = {},
    ): VentoyClearResult {
        // Report before the first read so the worker's heartbeat has a stage to repeat.
        onProgress(VentoyInstallProgress(VentoyInstallStage.ValidatingPayload))
        val diskInfo = checkClearable(device, options)
        val wipeRanges = wipeRanges(device.sizeBytes, diskInfo)

        val wipeBytes = wipeRanges.sumOf { it.length }
        onProgress(VentoyInstallProgress(VentoyInstallStage.Partitioning, 0, wipeBytes))
        onMediaMutating()
        var wiped = 0L
        for (range in wipeRanges) {
            val before = wiped
            device.writeZeros(range.offset, range.length) { processed ->
                onProgress(
                    VentoyInstallProgress(VentoyInstallStage.Partitioning, before + processed, wipeBytes),
                )
            }
            wiped += range.length
        }

        val result = when (options.mode) {
            VentoyClearMode.Unallocated -> VentoyClearResult(options.mode, partitionStyle = null)
            VentoyClearMode.FullDriveExFat -> writeFullDriveExFat(device, options, onProgress)
        }
        onMediaMutated()
        device.flush()

        onProgress(VentoyInstallProgress(VentoyInstallStage.Verifying))
        when (options.mode) {
            VentoyClearMode.Unallocated -> verifyUnallocated(device, wipeRanges)
            VentoyClearMode.FullDriveExFat -> verifyFullDriveExFat(device, result)
        }
        onProgress(VentoyInstallProgress(VentoyInstallStage.Complete))
        return result
    }

    private fun checkClearable(device: RawBlockDevice, options: VentoyClearOptions): VentoyDiskInfo {
        check(device.blockSize == VentoyDiskLayout.SECTOR_SIZE) {
            "Vendroid only supports 512-byte logical USB blocks in this version."
        }
        if (options.mode == VentoyClearMode.FullDriveExFat) {
            require(options.label.length in 1..11) {
                "exFAT volume label must be 1..11 UTF-16 code units"
            }
        }
        check(options.allowLargeDrives || device.sizeBytes <= VentoyDiskLayout.MAX_MBR_DISK_BYTES) {
            "Clearing drives larger than 2 TiB requires the Vendroid beta."
        }
        val diskInfo = scanner.scan(device) ?: throw IllegalStateException(NOT_VENTOY_MESSAGE)
        check(!hasExtraPartitions(device, diskInfo)) {
            "This drive has partitions besides Ventoy's two. Vendroid will not erase them."
        }
        return diskInfo
    }

    private fun hasExtraPartitions(device: RawBlockDevice, diskInfo: VentoyDiskInfo): Boolean =
        when (diskInfo.partitionStyle) {
            VentoyPartitionStyle.Mbr -> {
                val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
                val extraEntries = VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 2 * MBR_ENTRY_SIZE
                mbr.copyOfRange(extraEntries, extraEntries + 2 * MBR_ENTRY_SIZE).any { it.toInt() != 0 }
            }
            VentoyPartitionStyle.Gpt -> {
                val entries = VentoyGpt.readPartitionEntries(device)
                val hasExtraGpt = entries
                    .copyOfRange(2 * VentoyDiskLayout.GPT_PARTITION_ENTRY_SIZE, entries.size)
                    .any { it.toInt() != 0 }
                if (hasExtraGpt) {
                    true
                } else {
                    val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
                    if (!VentoyMbr.hasBootSignature(mbr)) {
                        false
                    } else {
                        val nonEmptyMbrEntries = VentoyMbr.parse(mbr).filter {
                            it.type != 0 || it.startSector != 0L || it.sectorCount != 0L
                        }
                        nonEmptyMbrEntries.size > 1 ||
                            nonEmptyMbrEntries.any { it.type != GPT_PROTECTIVE_MBR_TYPE }
                    }
                }
            }
        }

    private fun wipeRanges(sizeBytes: Long, diskInfo: VentoyDiskInfo): List<WipeRange> {
        val edge = minOf(EDGE_WIPE_BYTES, sizeBytes)
        val efiStart = diskInfo.partition2StartSector * VentoyDiskLayout.SECTOR_SIZE
        val efiEnd = (diskInfo.partition2EndSector + 1) * VentoyDiskLayout.SECTOR_SIZE
        val efiEdge = minOf(VTOYEFI_WIPE_BYTES, efiEnd - efiStart)
        return mergeRanges(
            listOf(
                WipeRange(0, edge),
                WipeRange(efiStart, efiEdge),
                WipeRange(efiEnd - efiEdge, efiEdge),
                WipeRange(sizeBytes - edge, edge),
            ),
        )
    }

    private fun writeFullDriveExFat(
        device: RawBlockDevice,
        options: VentoyClearOptions,
        onProgress: (VentoyInstallProgress) -> Unit,
    ): VentoyClearResult {
        val totalSectors = device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE
        val startSector = VentoyDiskLayout.PARTITION1_START_SECTOR
        val partitionStyle = if (device.sizeBytes <= VentoyDiskLayout.MAX_MBR_DISK_BYTES) {
            VentoyPartitionStyle.Mbr
        } else {
            VentoyPartitionStyle.Gpt
        }

        onProgress(VentoyInstallProgress(VentoyInstallStage.WritingBootloader))
        val sectorCount = when (partitionStyle) {
            VentoyPartitionStyle.Mbr -> {
                val count = totalSectors - startSector
                device.write(
                    0,
                    VentoyMbr.buildSinglePartition(
                        type = EXFAT_MBR_TYPE,
                        startSector = startSector,
                        sectorCount = count,
                        diskSignature = ByteArray(4).also(random::nextBytes),
                    ),
                )
                count
            }
            VentoyPartitionStyle.Gpt -> {
                val lastUsableSector = totalSectors - VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT - 1
                VentoyGpt.writeSingleBasicData(device, startSector, lastUsableSector, random)
                device.write(
                    0,
                    VentoyMbr.buildSinglePartition(
                        type = GPT_PROTECTIVE_MBR_TYPE,
                        startSector = 1,
                        sectorCount = minOf(totalSectors - 1, UInt.MAX_VALUE.toLong()),
                    ),
                )
                lastUsableSector - startSector + 1
            }
        }

        onProgress(VentoyInstallProgress(VentoyInstallStage.FormattingExFat))
        val exFat = exFatFormatter.format(
            device = device,
            partitionStartSector = startSector,
            partitionSectorCount = sectorCount,
            label = options.label,
            flush = false,
        ) { processedBytes, totalBytes ->
            onProgress(
                VentoyInstallProgress(VentoyInstallStage.FormattingExFat, processedBytes, totalBytes),
            )
        }
        return VentoyClearResult(
            mode = options.mode,
            partitionStyle = partitionStyle,
            partitionStartSector = startSector,
            partitionSectorCount = sectorCount,
            exFat = exFat,
        )
    }

    private fun verifyUnallocated(device: RawBlockDevice, wipeRanges: List<WipeRange>) {
        for (range in wipeRanges) {
            var offset = range.offset
            while (offset < range.end) {
                val length = minOf(VERIFY_CHUNK_BYTES.toLong(), range.end - offset).toInt()
                val bytes = device.readBytes(offset, length)
                val nonZero = bytes.indexOfFirst { it.toInt() != 0 }
                verify(nonZero < 0) { "Byte ${offset + nonZero} is not zero after the wipe." }
                offset += length
            }
        }
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        verify(!VentoyMbr.hasBootSignature(mbr)) { "An MBR boot signature remains." }
        verifyNoGptHeader(device, VentoyDiskLayout.GPT_PRIMARY_HEADER_SECTOR)
        verifyNoGptHeader(device, device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE - 1)
        verify(scanner.scan(device) == null) { "Ventoy is still detected." }
        verify(!scanner.hasAnyPartition(device)) { "A partition table remains." }
    }

    private fun verifyFullDriveExFat(device: RawBlockDevice, result: VentoyClearResult) {
        val totalSectors = device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        when (result.partitionStyle) {
            VentoyPartitionStyle.Mbr -> {
                val entries = VentoyMbr.parse(mbr)
                val partition = entries.first()
                verify(VentoyMbr.hasBootSignature(mbr) &&
                    partition.active == 0 &&
                    partition.type == EXFAT_MBR_TYPE &&
                    partition.startSector == result.partitionStartSector &&
                    partition.sectorCount == result.partitionSectorCount
                ) {
                    "The new MBR partition entry did not read back."
                }
                val unusedEntries = VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + MBR_ENTRY_SIZE
                verify(mbr.copyOfRange(unusedEntries, unusedEntries + 3 * MBR_ENTRY_SIZE).all { it.toInt() == 0 }) {
                    "The MBR has more than one partition."
                }
                verify(mbr.copyOfRange(0, VentoyDiskLayout.DISK_SIGNATURE_OFFSET).all { it.toInt() == 0 }) {
                    "Boot code or Ventoy identity remains in the MBR."
                }
                // A stale GPT header would make tools treat this MBR drive as GPT.
                verifyNoGptHeader(device, VentoyDiskLayout.GPT_PRIMARY_HEADER_SECTOR)
                verifyNoGptHeader(device, totalSectors - 1)
            }
            VentoyPartitionStyle.Gpt -> {
                verify(VentoyMbr.isProtective(mbr, device.sizeBytes)) {
                    "The protective MBR did not read back."
                }
                val partition = try {
                    VentoyGpt.readSingleBasicData(device)
                } catch (error: IllegalArgumentException) {
                    throw VentoyClearVerificationFailedException(error.message ?: "Invalid GPT.")
                }
                verify(partition.startSector == result.partitionStartSector &&
                    partition.sectorCount == result.partitionSectorCount
                ) {
                    "The GPT partition range did not read back."
                }
            }
            null -> throw VentoyClearVerificationFailedException("No partition table was written.")
        }
        verifyExFatBootRegions(device, result)
        verify(scanner.scan(device) == null) { "Ventoy is still detected." }
    }

    private fun verifyExFatBootRegions(device: RawBlockDevice, result: VentoyClearResult) {
        val regionBytes = EXFAT_BOOT_REGION_SECTORS * VentoyDiskLayout.SECTOR_SIZE
        val offset = result.partitionStartSector * VentoyDiskLayout.SECTOR_SIZE
        val main = device.readBytes(offset, regionBytes)
        val backup = device.readBytes(offset + regionBytes, regionBytes)
        verify(main.copyOfRange(3, 11).contentEquals("EXFAT   ".encodeToByteArray()) &&
            VentoyMbr.hasBootSignature(main)
        ) {
            "The exFAT boot sector did not read back."
        }
        verify(main.readUInt64Le(64) == result.partitionStartSector &&
            main.readUInt64Le(72) == result.partitionSectorCount
        ) {
            "The exFAT volume does not span the partition."
        }
        result.exFat?.let { info ->
            verify(main.readUInt32Le(100) == info.volumeSerial) { "The exFAT volume serial differs." }
        }
        val checksum = ExFatFormatter.bootChecksum(main).toLong()
        val checksumOffset = (EXFAT_BOOT_REGION_SECTORS - 1) * VentoyDiskLayout.SECTOR_SIZE
        verify((checksumOffset until regionBytes step 4).all { main.readUInt32Le(it) == checksum }) {
            "The exFAT boot checksum does not match."
        }
        verify(main.contentEquals(backup)) { "The exFAT backup boot region differs." }
    }

    private fun verifyNoGptHeader(device: RawBlockDevice, sector: Long) {
        val signature = device.readBytes(sector * VentoyDiskLayout.SECTOR_SIZE, GPT_SIGNATURE.size)
        verify(!signature.contentEquals(GPT_SIGNATURE)) { "A GPT header remains at sector $sector." }
    }

    private inline fun verify(condition: Boolean, detail: () -> String) {
        if (!condition) throw VentoyClearVerificationFailedException(detail())
    }

    private data class WipeRange(val offset: Long, val length: Long) {
        val end: Long
            get() = offset + length
    }

    private fun mergeRanges(ranges: List<WipeRange>): List<WipeRange> {
        val merged = mutableListOf<WipeRange>()
        for (range in ranges.filter { it.length > 0 }.sortedBy { it.offset }) {
            val last = merged.lastOrNull()
            if (last != null && range.offset <= last.end) {
                merged[merged.lastIndex] = WipeRange(last.offset, maxOf(last.end, range.end) - last.offset)
            } else {
                merged += range
            }
        }
        return merged
    }

    companion object {
        const val NOT_VENTOY_MESSAGE =
            "This drive is not a recognized Ventoy drive. Vendroid only clears standard Ventoy layouts."
        internal const val EDGE_WIPE_BYTES = 2L * 1024 * 1024
        internal const val VTOYEFI_WIPE_BYTES = 1L * 1024 * 1024
        private const val VERIFY_CHUNK_BYTES = 1024 * 1024
        private const val MBR_ENTRY_SIZE = 16
        private const val EXFAT_MBR_TYPE = 0x07
        private const val GPT_PROTECTIVE_MBR_TYPE = 0xEE
        private const val EXFAT_BOOT_REGION_SECTORS = 12
        private val GPT_SIGNATURE = "EFI PART".encodeToByteArray()
    }
}
