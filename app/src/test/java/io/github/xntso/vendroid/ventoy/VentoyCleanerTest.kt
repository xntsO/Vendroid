package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.MemoryBufferBlockDeviceDriver
import io.github.xntso.vendroid.utils.exception.VentoyClearVerificationFailedException
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.tukaani.xz.LZMA2Options
import org.tukaani.xz.XZOutputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.util.zip.CRC32

private const val MIB = 1024L * 1024
private const val DISK_BYTES = 40 * MIB
private const val LARGE_DISK_BYTES = 3L * 1024 * 1024 * 1024 * 1024

class VentoyCleanerTest {
    @Test
    fun `clears MBR Ventoy to one full-drive exFAT partition`() {
        val device = installedVentoy(VentoyPartitionStyle.Mbr)
        val ventoy = VentoyDiskScanner().scan(device)!!

        val result = VentoyCleaner().clear(device, VentoyClearOptions(label = "CLEARED"))

        assertFullDriveExFatMbr(device, result, "CLEARED")
        assertZero(device, ventoy.partition2StartSector * 512, VentoyCleaner.VTOYEFI_WIPE_BYTES)
        assertZero(device, (ventoy.partition2EndSector + 1) * 512 - VentoyCleaner.VTOYEFI_WIPE_BYTES,
            VentoyCleaner.VTOYEFI_WIPE_BYTES)
    }

    @Test
    fun `clears GPT Ventoy to a full-drive exFAT partition without a stale backup GPT`() {
        val device = installedVentoy(VentoyPartitionStyle.Gpt)
        assertTrue(signatureAt(device, DISK_BYTES - 512) == "EFI PART")

        val result = VentoyCleaner().clear(device)

        assertFullDriveExFatMbr(device, result, "Ventoy")
        assertFalse(VentoyMbr.isProtective(device.readBytes(0, 512), DISK_BYTES))
        assertTrue(signatureAt(device, 512) != "EFI PART")
    }

    @Test
    fun `clears MBR and GPT Ventoy to an unallocated drive`() {
        for (style in VentoyPartitionStyle.entries) {
            val device = installedVentoy(style)
            val ventoy = VentoyDiskScanner().scan(device)!!
            val stages = mutableListOf<VentoyInstallStage>()

            val result = VentoyCleaner().clear(
                device, VentoyClearOptions(mode = VentoyClearMode.Unallocated),
            ) { stages += it.stage }

            assertNull(result.partitionStyle, "$style")
            assertNull(result.exFat, "$style")
            assertZero(device, 0, VentoyCleaner.EDGE_WIPE_BYTES)
            assertZero(device, DISK_BYTES - VentoyCleaner.EDGE_WIPE_BYTES, VentoyCleaner.EDGE_WIPE_BYTES)
            assertZero(device, ventoy.partition2StartSector * 512, VentoyCleaner.VTOYEFI_WIPE_BYTES)
            assertNull(VentoyDiskScanner().scan(device), "$style")
            assertFalse(VentoyDiskScanner().hasAnyPartition(device), "$style")
            assertFalse(stages.contains(VentoyInstallStage.FormattingExFat), "$style")
            assertEquals(VentoyInstallStage.Complete, stages.last())
        }
    }

    @Test
    fun `clears a sparse 3 TiB GPT Ventoy drive to full-drive GPT exFAT and to unallocated`() {
        val device = SparseClearDevice(LARGE_DISK_BYTES)
        installVentoy(device, VentoyPartitionStyle.Gpt)
        assertNotNull(VentoyDiskScanner().scan(device))

        val result = VentoyCleaner().clear(device)

        val totalSectors = LARGE_DISK_BYTES / 512
        val lastUsable = totalSectors - VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT - 1
        assertEquals(VentoyPartitionStyle.Gpt, result.partitionStyle)
        assertEquals(2048L, result.partitionStartSector)
        assertEquals(lastUsable - 2048 + 1, result.partitionSectorCount)
        assertTrue(VentoyMbr.isProtective(device.readBytes(0, 512), LARGE_DISK_BYTES))
        val partition = VentoyGpt.readSingleBasicData(device)
        assertEquals(2048L, partition.startSector)
        assertEquals(lastUsable, partition.endSector)
        assertEquals(0L, partition.attributes)
        assertExFatSpans(device, result)
        assertNull(VentoyDiskScanner().scan(device))
        assertTrue(VentoyDiskScanner().hasAnyPartition(device))

        installVentoy(device, VentoyPartitionStyle.Gpt)
        VentoyCleaner().clear(device, VentoyClearOptions(mode = VentoyClearMode.Unallocated))

        assertZero(device, 0, VentoyCleaner.EDGE_WIPE_BYTES)
        assertZero(device, LARGE_DISK_BYTES - VentoyCleaner.EDGE_WIPE_BYTES, VentoyCleaner.EDGE_WIPE_BYTES)
        assertNull(VentoyDiskScanner().scan(device))
        assertFalse(VentoyDiskScanner().hasAnyPartition(device))
    }

    @Test
    fun `drives exactly at the MBR limit keep an MBR table`() {
        val device = SparseClearDevice(VentoyDiskLayout.MAX_MBR_DISK_BYTES)
        installVentoy(device, VentoyPartitionStyle.Gpt)

        val result = VentoyCleaner().clear(device)

        assertEquals(VentoyPartitionStyle.Mbr, result.partitionStyle)
        val entry = VentoyMbr.parse(device.readBytes(0, 512)).first()
        assertEquals(0x07, entry.type)
        assertEquals(VentoyDiskLayout.MAX_MBR_DISK_BYTES / 512 - 2048, entry.sectorCount)
        assertTrue(signatureAt(device, VentoyDiskLayout.MAX_MBR_DISK_BYTES - 512) != "EFI PART")
        assertNull(VentoyDiskScanner().scan(device))
    }

    @Test
    fun `the stable capacity gate refuses large drives before any write`() {
        val sparse = SparseClearDevice(LARGE_DISK_BYTES)
        installVentoy(sparse, VentoyPartitionStyle.Gpt)
        val device = ClearWriteRecorder(sparse)

        for (mode in VentoyClearMode.entries) {
            val error = assertThrows<IllegalStateException> {
                VentoyCleaner().clear(device, VentoyClearOptions(mode = mode, allowLargeDrives = false))
            }
            assertEquals("Clearing drives larger than 2 TiB requires the Vendroid beta.", error.message)
        }

        assertTrue(device.writes.isEmpty())
        assertEquals(0, device.flushes)
        assertNotNull(VentoyDiskScanner().scan(sparse))
    }

    @Test
    fun `refuses drives that are not Ventoy without writing`() {
        val layouts = mapOf(
            "unpartitioned" to memoryDisk(),
            "ordinary FAT32" to fat32Disk(),
            "ordinary exFAT" to exFatDisk(),
            "wrong MBR VTOYEFI size" to installedVentoy(VentoyPartitionStyle.Mbr).also(::shrinkMbrVtoyEfi),
            "wrong GPT VTOYEFI size" to installedVentoy(VentoyPartitionStyle.Gpt).also { device ->
                rewriteClearGptTables(device) { table -> table.writeUInt64Le(128 + 40, table.readUInt64Le(128 + 40) - 8) }
            },
        )
        for ((name, disk) in layouts) {
            assertNull(VentoyDiskScanner().scan(disk), name)
            for (mode in VentoyClearMode.entries) {
                val device = ClearWriteRecorder(disk)

                val error = assertThrows<IllegalStateException>("$name $mode") {
                    VentoyCleaner().clear(device, VentoyClearOptions(mode = mode))
                }

                assertEquals(VentoyCleaner.NOT_VENTOY_MESSAGE, error.message, "$name $mode")
                assertTrue(device.writes.isEmpty(), "Unexpected writes for $name $mode")
                assertEquals(0, device.flushes, "$name $mode")
            }
        }
    }

    @Test
    fun `refuses Ventoy drives with extra partitions without writing`() {
        val layouts = mapOf(
            "3-partition MBR" to installedVentoy(VentoyPartitionStyle.Mbr, reservedSpaceBytes = 4 * MIB)
                .also(::addThirdMbrPartition),
            "3-partition GPT" to installedVentoy(VentoyPartitionStyle.Gpt, reservedSpaceBytes = 4 * MIB)
                .also(::addThirdGptPartition),
            "hybrid-MBR GPT" to installedVentoy(VentoyPartitionStyle.Gpt, reservedSpaceBytes = 4 * MIB)
                .also(::addHybridMbrPartition),
        )
        for ((name, disk) in layouts) {
            // The scanner recognizes these, so only the cleaner protects the extra partition.
            assertNotNull(VentoyDiskScanner().scan(disk), name)
            val before = disk.readBytes(0, 2 * MIB.toInt())
            for (mode in VentoyClearMode.entries) {
                val device = ClearWriteRecorder(disk)

                val error = assertThrows<IllegalStateException>("$name $mode") {
                    VentoyCleaner().clear(device, VentoyClearOptions(mode = mode))
                }

                assertEquals("This drive has partitions besides Ventoy's two. Vendroid will not erase them.",
                    error.message)
                assertTrue(device.writes.isEmpty(), "Unexpected writes for $name $mode")
            }
            assertTrue(before.contentEquals(disk.readBytes(0, 2 * MIB.toInt())), name)
        }
    }

    @Test
    fun `clears a degraded GPT Ventoy drive whose protective MBR was wiped`() {
        val device = installedVentoy(VentoyPartitionStyle.Gpt)
        device.writeZeros(0, 512)
        val scanned = VentoyDiskScanner().scan(device)!!
        assertTrue(scanned.needsRepair)

        val result = VentoyCleaner().clear(device)

        assertFullDriveExFatMbr(device, result, "Ventoy")
    }

    @Test
    fun `refuses unsupported block sizes and labels without writing`() {
        val largeBlocks = ClearWriteRecorder(
            BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 4096)),
        )
        assertThrows<IllegalStateException> { VentoyCleaner().clear(largeBlocks) }
        assertTrue(largeBlocks.writes.isEmpty())

        val ventoy = ClearWriteRecorder(installedVentoy(VentoyPartitionStyle.Mbr))
        for (label in listOf("", "TWELVE-CHARS")) {
            assertThrows<IllegalArgumentException> {
                VentoyCleaner().clear(ventoy, VentoyClearOptions(label = label))
            }
        }
        assertTrue(ventoy.writes.isEmpty())
        assertNotNull(VentoyDiskScanner().scan(ventoy))
    }

    @Test
    fun `a cleared drive is no longer clearable`() {
        for (mode in VentoyClearMode.entries) {
            val device = installedVentoy(VentoyPartitionStyle.Gpt)
            VentoyCleaner().clear(device, VentoyClearOptions(mode = mode))
            val recorder = ClearWriteRecorder(device)

            assertThrows<IllegalStateException> { VentoyCleaner().clear(recorder) }

            assertTrue(recorder.writes.isEmpty(), "$mode")
        }
    }

    @Test
    fun `clearing syncs the drive after its last write and before verifying`() {
        for (style in VentoyPartitionStyle.entries) {
            for (mode in VentoyClearMode.entries) {
                val device = ClearOperationLog(installedVentoy(style))

                VentoyCleaner().clear(device, VentoyClearOptions(mode = mode)) { progress ->
                    if (progress.stage == VentoyInstallStage.Verifying) device.operations += "verify"
                }

                val lastWrite = device.operations.lastIndexOf("write")
                val firstVerify = device.operations.indexOf("verify")
                assertTrue(lastWrite in 0 until firstVerify, "$style $mode")
                assertTrue("flush" in device.operations.subList(lastWrite, firstVerify), "$style $mode")
            }
        }
    }

    @Test
    fun `a failed sync never reports a cleared drive`() {
        val device = ClearOperationLog(
            installedVentoy(VentoyPartitionStyle.Mbr),
            flushFailure = IOException("Disconnected during sync"),
        )
        val stages = mutableListOf<VentoyInstallStage>()

        assertThrows<IOException> { VentoyCleaner().clear(device) { stages += it.stage } }

        assertFalse(VentoyInstallStage.Verifying in stages)
        assertFalse(VentoyInstallStage.Complete in stages)
    }

    @Test
    fun `verification rejects a drive that does not keep the wipe`() {
        for (mode in VentoyClearMode.entries) {
            // The backup GPT at the end of the drive survives when its writes are lost.
            val device = TailDroppingDevice(installedVentoy(VentoyPartitionStyle.Gpt), DISK_BYTES - MIB)
            val stages = mutableListOf<VentoyInstallStage>()

            assertThrows<VentoyClearVerificationFailedException>("$mode") {
                VentoyCleaner().clear(device, VentoyClearOptions(mode = mode)) { stages += it.stage }
            }

            assertFalse(VentoyInstallStage.Complete in stages, "$mode")
        }
    }

    @Test
    fun `progress follows the install stages so the worker throttle and stall detection apply`() {
        val progress = mutableListOf<VentoyInstallProgress>()

        VentoyCleaner().clear(installedVentoy(VentoyPartitionStyle.Mbr)) { progress += it }

        assertEquals(VentoyInstallStage.ValidatingPayload, progress.first().stage)
        assertEquals(
            listOf(
                VentoyInstallStage.ValidatingPayload,
                VentoyInstallStage.Partitioning,
                VentoyInstallStage.WritingBootloader,
                VentoyInstallStage.FormattingExFat,
                VentoyInstallStage.Verifying,
                VentoyInstallStage.Complete,
            ),
            progress.map { it.stage }.distinct(),
        )
        val wiping = progress.filter { it.stage == VentoyInstallStage.Partitioning }
        assertTrue(wiping.last().totalBytes > 0)
        assertEquals(wiping.last().totalBytes, wiping.last().processedBytes)
        val formatting = progress.filter { it.stage == VentoyInstallStage.FormattingExFat }
        assertEquals(formatting.last().totalBytes, formatting.last().processedBytes)
    }

    @Test
    fun `the wipe touches only the drive edges and VTOYEFI metadata before repartitioning`() {
        val disk = installedVentoy(VentoyPartitionStyle.Mbr)
        val ventoy = VentoyDiskScanner().scan(disk)!!
        val device = ClearWriteRecorder(disk)

        VentoyCleaner().clear(device, VentoyClearOptions(mode = VentoyClearMode.Unallocated))

        val efiStart = ventoy.partition2StartSector * 512
        val efiEnd = (ventoy.partition2EndSector + 1) * 512
        val allowed = listOf(
            0 until VentoyCleaner.EDGE_WIPE_BYTES,
            efiStart until efiStart + VentoyCleaner.VTOYEFI_WIPE_BYTES,
            efiEnd - VentoyCleaner.VTOYEFI_WIPE_BYTES until efiEnd,
            DISK_BYTES - VentoyCleaner.EDGE_WIPE_BYTES until DISK_BYTES,
        )
        for (write in device.writes) {
            assertTrue(allowed.any { write.first in it && write.last in it }, "Write outside wipe areas: $write")
        }
        // Ordinary data between the wipe areas stays as it was; clearing is not a secure erase.
        assertTrue(device.writes.none { 4 * MIB in it })
    }

    private fun assertFullDriveExFatMbr(device: RawBlockDevice, result: VentoyClearResult, label: String) {
        val totalSectors = DISK_BYTES / 512
        val mbr = device.readBytes(0, 512)
        val entries = VentoyMbr.parse(mbr)
        assertEquals(VentoyPartitionStyle.Mbr, result.partitionStyle)
        assertTrue(VentoyMbr.hasBootSignature(mbr))
        assertEquals(0x00, entries[0].active)
        assertEquals(0x07, entries[0].type)
        assertEquals(2048L, entries[0].startSector)
        assertEquals(totalSectors - 2048, entries[0].sectorCount)
        assertTrue(entries.drop(1).all { it.type == 0 && it.startSector == 0L && it.sectorCount == 0L })
        assertTrue(mbr.copyOfRange(0, 440).all { it.toInt() == 0 }, "Boot code or Ventoy UUID remains")
        assertExFatSpans(device, result)
        assertEquals(label, exFatLabel(device, result))
        // No backup GPT header or partition table survives at the end of the drive.
        assertZero(device, DISK_BYTES - 33 * 512, 33 * 512)
        assertZero(device, DISK_BYTES - VentoyCleaner.EDGE_WIPE_BYTES, VentoyCleaner.EDGE_WIPE_BYTES)
        assertNull(VentoyDiskScanner().scan(device))
        assertTrue(VentoyDiskScanner().hasAnyPartition(device))
    }

    private fun assertExFatSpans(device: RawBlockDevice, result: VentoyClearResult) {
        val boot = device.readBytes(result.partitionStartSector * 512, 12 * 512)
        assertEquals("EXFAT   ", boot.copyOfRange(3, 11).decodeToString())
        assertTrue(VentoyMbr.hasBootSignature(boot))
        assertEquals(result.partitionStartSector, boot.readUInt64Le(64))
        assertEquals(result.partitionSectorCount, boot.readUInt64Le(72))
        assertEquals(0L, result.partitionStartSector % 2048, "Partition is not 1 MiB-aligned")
        val checksum = ExFatFormatter.bootChecksum(boot).toLong()
        assertEquals(checksum, boot.readUInt32Le(11 * 512))
        val backup = device.readBytes((result.partitionStartSector + 12) * 512, 12 * 512)
        assertTrue(boot.contentEquals(backup))
    }

    private fun exFatLabel(device: RawBlockDevice, result: VentoyClearResult): String {
        val boot = device.readBytes(result.partitionStartSector * 512, 512)
        val heap = boot.readUInt32Le(88)
        val root = boot.readUInt32Le(96)
        val clusterBytes = 1 shl ((boot[108].toInt() and 0xff) + (boot[109].toInt() and 0xff))
        val rootOffset = (result.partitionStartSector + heap) * 512 + (root - 2) * clusterBytes
        val entries = device.readBytes(rootOffset, 32 * 8)
        for (index in 0 until 8) {
            val entry = entries.copyOfRange(index * 32, index * 32 + 32)
            if ((entry[0].toInt() and 0xff) == 0x83) {
                return entry.copyOfRange(2, 2 + entry[1] * 2).toString(Charsets.UTF_16LE)
            }
        }
        error("No exFAT volume label")
    }
}

private val clearTestPayload: VentoyPayload by lazy {
    val core = ByteArray(1024 * 1024 - 512) { (it % 251).toByte() }
    val disk = ByteArray(32 * 1024 * 1024).also { image ->
        // A FAT boot sector at the start of VTOYEFI and data at its end, both of which must go.
        image[0] = 0xEB.toByte()
        image[510] = 0x55
        image[511] = 0xAA.toByte()
        image.fill(0x5A, image.size - 512, image.size)
    }
    VentoyPayload.fromBytes(
        "1.1.16",
        mapOf(
            "boot/boot.img" to ByteArray(512) { 0x42 },
            "boot/core.img.xz" to clearTestXz(core),
            "ventoy/ventoy.disk.img.xz" to clearTestXz(disk),
            "ventoy/version" to "1.1.16".encodeToByteArray(),
        ),
    )
}

private fun clearTestXz(bytes: ByteArray): ByteArray {
    val output = ByteArrayOutputStream()
    XZOutputStream(output, LZMA2Options(1)).use { it.write(bytes) }
    return output.toByteArray()
}

private fun memoryDisk(size: Long = DISK_BYTES): RawBlockDevice =
    BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(size, 512))

private fun installVentoy(
    device: RawBlockDevice,
    style: VentoyPartitionStyle,
    reservedSpaceBytes: Long = 0,
) {
    VentoyInstaller(clearTestPayload).install(
        device,
        VentoyInstallOptions(
            forceInstall = true,
            partitionStyle = style,
            reservedSpaceBytes = reservedSpaceBytes,
        ),
    )
}

private fun installedVentoy(style: VentoyPartitionStyle, reservedSpaceBytes: Long = 0): RawBlockDevice =
    memoryDisk().also { installVentoy(it, style, reservedSpaceBytes) }

private fun signatureAt(device: RawBlockDevice, offset: Long): String =
    device.readBytes(offset, 8).decodeToString()

private fun assertZero(device: RawBlockDevice, offset: Long, length: Long) {
    var position = offset
    while (position < offset + length) {
        val chunk = minOf(MIB, offset + length - position).toInt()
        val bytes = device.readBytes(position, chunk)
        val nonZero = bytes.indexOfFirst { it.toInt() != 0 }
        assertTrue(nonZero < 0, "Byte ${position + nonZero} is not zero")
        position += chunk
    }
}

private fun fat32Disk(): RawBlockDevice = memoryDisk().also { device ->
    val sectors = DISK_BYTES / 512
    val mbr = ByteArray(512)
    mbr[446 + 4] = 0x0C
    mbr.writeUInt32Le(446 + 8, 2048)
    mbr.writeUInt32Le(446 + 12, sectors - 2048)
    mbr[510] = 0x55
    mbr[511] = 0xAA.toByte()
    device.write(0, mbr)
    val boot = ByteArray(512)
    boot[0] = 0xEB.toByte()
    "FAT32   ".encodeToByteArray().copyInto(boot, 82)
    boot[510] = 0x55
    boot[511] = 0xAA.toByte()
    device.write(2048L * 512, boot)
}

private fun exFatDisk(): RawBlockDevice = memoryDisk().also { device ->
    val sectors = DISK_BYTES / 512
    device.write(0, VentoyMbr.buildSinglePartition(0x07, 2048, sectors - 2048, byteArrayOf(1, 2, 3, 4)))
    ExFatFormatter().format(device, 2048, sectors - 2048, label = "DATA")
}

private fun shrinkMbrVtoyEfi(device: RawBlockDevice) {
    val mbr = device.readBytes(0, 512)
    mbr.writeUInt32Le(446 + 16 + 12, VentoyDiskLayout.PARTITION2_SECTOR_COUNT - 8)
    device.write(0, mbr)
}

private fun addThirdMbrPartition(device: RawBlockDevice) {
    val ventoy = VentoyDiskScanner().scan(device)!!
    val mbr = device.readBytes(0, 512)
    val entry = 446 + 2 * 16
    mbr[entry + 4] = 0x83.toByte()
    mbr.writeUInt32Le(entry + 8, ventoy.partition2EndSector + 1)
    mbr.writeUInt32Le(entry + 12, 4096)
    device.write(0, mbr)
}

private fun addHybridMbrPartition(device: RawBlockDevice) {
    val ventoy = VentoyDiskScanner().scan(device)!!
    val mbr = device.readBytes(0, 512)
    val entry = 446 + 16
    mbr[entry + 4] = 0x83.toByte()
    mbr.writeUInt32Le(entry + 8, ventoy.partition2EndSector + 1)
    mbr.writeUInt32Le(entry + 12, 4096)
    device.write(0, mbr)
}

private fun addThirdGptPartition(device: RawBlockDevice) {
    val ventoy = VentoyDiskScanner().scan(device)!!
    val uniqueGuid = ByteArray(16) { (it + 1).toByte() }
    rewriteClearGptTables(device) { table ->
        val entry = 2 * 128
        table.copyInto(table, entry, 0, 16)
        uniqueGuid.copyInto(table, entry + 16)
        table.writeUInt64Le(entry + 32, ventoy.partition2EndSector + 1)
        table.writeUInt64Le(entry + 40, ventoy.partition2EndSector + 4096)
    }
}

private fun rewriteClearGptTables(device: RawBlockDevice, edit: (ByteArray) -> Unit) {
    for (headerSector in listOf(1L, device.sizeBytes / 512 - 1)) {
        val header = device.readBytes(headerSector * 512, 512)
        val tableOffset = header.readUInt64Le(72) * 512
        val table = device.readBytes(tableOffset, 32 * 512)
        edit(table)
        device.write(tableOffset, table)
        header.writeUInt32Le(88, CRC32().run { update(table); value })
        header.writeUInt32Le(16, 0)
        header.writeUInt32Le(16, CRC32().run { update(header, 0, header.readUInt32Le(12).toInt()); value })
        device.write(headerSector * 512, header)
    }
}

/** Stores only nonzero sectors, so a multi-terabyte drive fits in memory. */
private class SparseClearDevice(override val sizeBytes: Long) : RawBlockDevice {
    override val blockSize = 512
    private val sectors = HashMap<Long, ByteArray>()

    override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
        checkRange(offset, length)
        var done = 0
        while (done < length) {
            val position = offset + done
            val sector = position / 512
            val within = (position % 512).toInt()
            val count = minOf(512 - within, length - done)
            val stored = sectors[sector]
            if (stored == null) {
                destination.fill(0, destinationOffset + done, destinationOffset + done + count)
            } else {
                stored.copyInto(destination, destinationOffset + done, within, within + count)
            }
            done += count
        }
    }

    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        checkRange(offset, length)
        var done = 0
        while (done < length) {
            val position = offset + done
            val sector = position / 512
            val within = (position % 512).toInt()
            val count = minOf(512 - within, length - done)
            val block = sectors[sector]?.copyOf() ?: ByteArray(512)
            source.copyInto(block, within, sourceOffset + done, sourceOffset + done + count)
            if (block.all { it.toInt() == 0 }) sectors.remove(sector) else sectors[sector] = block
            done += count
        }
    }

    private fun checkRange(offset: Long, length: Int) {
        if (offset < 0 || length < 0 || offset + length > sizeBytes) {
            throw IOException("I/O range $offset..${offset + length} exceeds device size $sizeBytes")
        }
    }
}

private class ClearWriteRecorder(private val delegate: RawBlockDevice) : RawBlockDevice by delegate {
    val writes = mutableListOf<LongRange>()
    var flushes = 0

    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        writes += offset until offset + length
        delegate.write(offset, source, sourceOffset, length)
    }

    override fun flush() {
        flushes++
        delegate.flush()
    }
}

private class ClearOperationLog(
    private val delegate: RawBlockDevice,
    private val flushFailure: IOException? = null,
) : RawBlockDevice by delegate {
    val operations = mutableListOf<String>()

    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        operations += "write"
        delegate.write(offset, source, sourceOffset, length)
    }

    override fun flush() {
        operations += "flush"
        flushFailure?.let { throw it }
        delegate.flush()
    }
}

/** Acknowledges writes at or beyond [droppedFrom] without storing them, like a failing drive. */
private class TailDroppingDevice(
    private val delegate: RawBlockDevice,
    private val droppedFrom: Long,
) : RawBlockDevice by delegate {
    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        val kept = (droppedFrom - offset).coerceIn(0, length.toLong()).toInt()
        if (kept > 0) delegate.write(offset, source, sourceOffset, kept)
    }
}
