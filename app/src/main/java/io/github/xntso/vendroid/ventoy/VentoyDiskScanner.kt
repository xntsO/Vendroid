package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.utils.exception.base.FatalException
import java.io.IOException
import java.util.concurrent.CancellationException

/**
 * A damaged metadata field or GPT copy can be missing. A fatal media error invalidates the
 * entire scan, even if the reader reports the change only once and later reads succeed.
 */
internal inline fun <T> readDiskMetadataOrNull(read: () -> T): T? = try {
    read()
} catch (fatal: FatalException) {
    throw fatal
} catch (cancelled: CancellationException) {
    throw cancelled
} catch (_: Exception) {
    null
}

class VentoyDiskScanner {
    fun scan(device: RawBlockDevice): VentoyDiskInfo? {
        if (device.blockSize != VentoyDiskLayout.SECTOR_SIZE) return null
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        val entries = VentoyMbr.parse(mbr)
        val protectiveMbrHealthy = VentoyMbr.isProtective(mbr, device.sizeBytes)
        return when {
            protectiveMbrHealthy || hasGptHeaderSignature(device) ->
                scanGpt(device, protectiveMbrHealthy)
            VentoyMbr.hasBootSignature(mbr) -> scanMbr(device, entries)
            else -> null
        }
    }

    private fun scanMbr(
        device: RawBlockDevice,
        entries: List<MbrPartitionEntry>,
    ): VentoyDiskInfo? {
        val part1 = entries[0]
        val part2 = entries[1]

        if (part1.startSector != VentoyDiskLayout.PARTITION1_START_SECTOR) return null
        // Do not use the MBR type bytes as Ventoy identity. Partitioning tools and operating
        // systems can rewrite them without changing the standard Ventoy layout; Ventoy's own
        // detector intentionally ignores these bytes for the same reason.
        if (part2.sectorCount != VentoyDiskLayout.PARTITION2_SECTOR_COUNT) return null
        if (part2.startSector != part1.startSector + part1.sectorCount) return null
        if (part2.startSector % 8L != 0L) return null
        if (part2.startSector + part2.sectorCount > device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE) {
            return null
        }

        val metadata = readVtoyEfiMetadata(device, part2.startSector)
        return VentoyDiskInfo(
            diskSizeBytes = device.sizeBytes,
            partition1StartSector = part1.startSector,
            partition1EndSector = part1.startSector + part1.sectorCount - 1,
            partition2StartSector = part2.startSector,
            partition2EndSector = part2.startSector + part2.sectorCount - 1,
            installedVersion = metadata.installedVersion,
            supportedForUpgrade = true,
            reservedSpaceBytes = device.sizeBytes -
                (part2.startSector + part2.sectorCount) * VentoyDiskLayout.SECTOR_SIZE,
            partitionStyle = VentoyPartitionStyle.Mbr,
            secureBootEnabled = metadata.secureBootEnabled,
        )
    }

    private fun scanGpt(
        device: RawBlockDevice,
        protectiveMbrHealthy: Boolean,
    ): VentoyDiskInfo? {
        val gpt = readDiskMetadataOrNull { VentoyGpt.readRecoverable(device) } ?: return null
        val part1 = gpt.partition1
        val part2 = gpt.partition2
        val totalSectors = device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE

        if (part1.startSector != VentoyDiskLayout.PARTITION1_START_SECTOR) return null
        if (part2.sectorCount != VentoyDiskLayout.PARTITION2_SECTOR_COUNT) return null
        if (part2.startSector != part1.endSector + 1) return null
        if (part2.startSector % 8L != 0L) return null
        if (part2.endSector > totalSectors - VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT - 1) {
            return null
        }

        val metadata = readVtoyEfiMetadata(device, part2.startSector)
        return VentoyDiskInfo(
            diskSizeBytes = device.sizeBytes,
            partition1StartSector = part1.startSector,
            partition1EndSector = part1.endSector,
            partition2StartSector = part2.startSector,
            partition2EndSector = part2.endSector,
            installedVersion = metadata.installedVersion,
            supportedForUpgrade = true,
            reservedSpaceBytes = device.sizeBytes -
                (part2.endSector + 1 + VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT) *
                VentoyDiskLayout.SECTOR_SIZE,
            partitionStyle = VentoyPartitionStyle.Gpt,
            needsRepair = !protectiveMbrHealthy || !gpt.redundancyHealthy,
            secureBootEnabled = metadata.secureBootEnabled,
        )
    }

    private fun readVtoyEfiMetadata(
        device: RawBlockDevice,
        partitionStartSector: Long,
    ): VtoyEfiMetadata {
        val fat = readDiskMetadataOrNull { Fat16Reader(device, partitionStartSector) }
            ?: return VtoyEfiMetadata(installedVersion = null, secureBootEnabled = null)
        val version = readDiskMetadataOrNull {
            fat.readText("/grub/grub.cfg")?.let(VentoyVersion::fromGrubConfig)
        } ?: readDiskMetadataOrNull {
            fat.readText("/ventoy/version")?.trim()
        }
        val secureBootEnabled = readDiskMetadataOrNull { VentoySecureBoot.detect(fat) }
        return VtoyEfiMetadata(
            installedVersion = version,
            secureBootEnabled = secureBootEnabled,
        )
    }

    private data class VtoyEfiMetadata(
        val installedVersion: String?,
        val secureBootEnabled: Boolean?,
    )

    fun hasAnyPartition(device: RawBlockDevice): Boolean {
        if (device.blockSize != VentoyDiskLayout.SECTOR_SIZE) return false
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        if (VentoyMbr.hasBootSignature(mbr) &&
            VentoyMbr.parse(mbr).any {
                it.type != 0 || it.startSector != 0L || it.sectorCount != 0L
            }
        ) {
            return true
        }
        return hasGptHeaderSignature(device)
    }

    private fun hasGptHeaderSignature(device: RawBlockDevice): Boolean {
        val totalSectors = device.sizeBytes / VentoyDiskLayout.SECTOR_SIZE
        if (totalSectors < 2) return false
        var readFailure: IOException? = null
        for (sector in listOf(1L, totalSectors - 1)) {
            try {
                if (device.readBytes(sector * VentoyDiskLayout.SECTOR_SIZE, 8)
                        .contentEquals("EFI PART".encodeToByteArray())
                ) {
                    return true
                }
            } catch (fatal: FatalException) {
                throw fatal
            } catch (exception: IOException) {
                readFailure = readFailure ?: exception
            }
        }
        // Try both copies, but do not classify an unreadable disk as empty.
        readFailure?.let { throw it }
        return false
    }
}
