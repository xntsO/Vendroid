package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.MemoryBufferBlockDeviceDriver
import io.github.xntso.vendroid.massstorage.CacheSynchronizingBlockDevice
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.NoMediaInsertedException
import io.github.xntso.vendroid.utils.exception.UsbCommunicationException
import io.github.xntso.vendroid.utils.exception.VentoyVerificationFailedException
import io.github.xntso.vendroid.utils.exception.WriteProtectedException
import me.jahnen.libaums.core.driver.BlockDeviceDriver
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertSame
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.assertTimeoutPreemptively
import org.junit.jupiter.api.io.TempDir
import org.tukaani.xz.LZMA2Options
import org.tukaani.xz.XZOutputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer
import java.security.SecureRandom
import java.time.Duration
import java.util.concurrent.CancellationException
import java.util.zip.CRC32

class VentoyLayoutTest {
    @Test
    fun `builds MBR layout with aligned end partition`() {
        val plan = VentoyDiskLayout.plan(8L * 1024 * 1024 * 1024, 512, "1.1.16")

        assertEquals(2048, plan.partition1StartSector)
        assertEquals(65536, plan.partition2SectorCount)
        assertEquals(0, plan.partition2StartSector % 8)
        assertEquals(plan.partition2StartSector - 1, plan.partition1EndSector)
        assertTrue(plan.partition2EndSector < plan.diskSizeBytes / 512)
    }

    @Test
    fun `rejects unsupported disk sizes and blocks`() {
        assertThrows<IllegalArgumentException> {
            VentoyDiskLayout.plan(40L * 1024 * 1024, 4096, "1.1.16")
        }
        assertThrows<IllegalArgumentException> {
            VentoyDiskLayout.plan(VentoyDiskLayout.MAX_MBR_DISK_BYTES + 512, 512, "1.1.16")
        }
        assertThrows<IllegalArgumentException> {
            VentoyDiskLayout.plan(16L * 1024 * 1024, 512, "1.1.16")
        }
    }

    @Test
    fun `builds GPT layout with space for backup table`() {
        val diskSize = 8L * 1024 * 1024 * 1024
        val plan = VentoyDiskLayout.plan(
            diskSizeBytes = diskSize,
            blockSize = 512,
            payloadVersion = "1.1.16",
            partitionStyle = VentoyPartitionStyle.Gpt,
        )

        assertEquals(VentoyPartitionStyle.Gpt, plan.partitionStyle)
        assertEquals(0, plan.partition2StartSector % 8)
        assertTrue(
            plan.partition2EndSector <=
                diskSize / 512 - VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT - 1,
        )
    }

    @Test
    fun `allows GPT disks larger than MBR limit`() {
        val plan = VentoyDiskLayout.plan(
            diskSizeBytes = VentoyDiskLayout.MAX_MBR_DISK_BYTES + 512,
            blockSize = 512,
            payloadVersion = "1.1.16",
            partitionStyle = VentoyPartitionStyle.Gpt,
        )

        assertEquals(VentoyPartitionStyle.Gpt, plan.partitionStyle)
    }

    @Test
    fun `reserves aligned space at the end of the disk`() {
        val diskSize = 8L * 1024 * 1024 * 1024
        val requested = 2L * 1024 * 1024 * 1024
        val plan = VentoyDiskLayout.plan(
            diskSizeBytes = diskSize,
            blockSize = 512,
            payloadVersion = "1.1.16",
            reservedSpaceBytes = requested,
        )

        val actualReserved = diskSize - (plan.partition2EndSector + 1) * 512
        assertTrue(actualReserved >= requested)
        assertTrue(actualReserved < requested + 4096)
        assertEquals(0, plan.partition2StartSector % 8)
    }

    @Test
    fun `rejects reserved space that leaves no data partition`() {
        assertThrows<IllegalArgumentException> {
            VentoyDiskLayout.plan(
                diskSizeBytes = 64L * 1024 * 1024,
                blockSize = 512,
                payloadVersion = "1.1.16",
                reservedSpaceBytes = 40L * 1024 * 1024,
            )
        }
    }
}

class VentoyMbrTest {
    @Test
    fun `writes boot signature partition entries uuid and disk signature`() {
        val bootImage = ByteArray(512) { 0x5A }
        val plan = VentoyDiskLayout.plan(64L * 1024 * 1024, 512, "1.1.16")
        val uuid = ByteArray(16) { it.toByte() }
        val diskSignature = byteArrayOf(1, 2, 3, 4)

        val mbr = VentoyMbr.build(
            bootImage = bootImage,
            plan = plan,
            random = SecureRandom(),
            preservedVentoyUuid = uuid,
            preservedDiskSignature = diskSignature,
        )
        val entries = VentoyMbr.parse(mbr)

        assertTrue(VentoyMbr.hasBootSignature(mbr))
        assertArrayEquals(uuid, mbr.copyOfRange(384, 400))
        assertArrayEquals(diskSignature, mbr.copyOfRange(440, 444))
        assertEquals(0x80, entries[0].active)
        assertEquals(0x07, entries[0].type)
        assertEquals(plan.partition1StartSector, entries[0].startSector)
        assertEquals(plan.partition1SectorCount, entries[0].sectorCount)
        assertEquals(0x00, entries[1].active)
        assertEquals(0xEF, entries[1].type)
        assertEquals(plan.partition2StartSector, entries[1].startSector)
        assertEquals(plan.partition2SectorCount, entries[1].sectorCount)
    }

    @Test
    fun `writes GPT protective partition entry`() {
        val mbr = VentoyMbr.buildProtective(
            bootImage = ByteArray(512) { 0x5A },
            diskSizeBytes = 64L * 1024 * 1024,
            random = SecureRandom(),
        )
        val entries = VentoyMbr.parse(mbr)

        assertEquals(0x22, mbr[92].toInt() and 0xff)
        assertEquals(0xEE, entries[0].type)
        assertEquals(1, entries[0].startSector)
        assertEquals(64L * 1024 * 1024 / 512 - 1, entries[0].sectorCount)
        assertTrue(entries.drop(1).all { it.type == 0 && it.sectorCount == 0L })
    }
}

class VentoyDiskScannerTest {
    @Test
    fun `recovers from primary header read failure with healthy or damaged protective MBR`() {
        for (damagedMbr in listOf(false, true)) {
            val device = installedGptDevice()
            if (damagedMbr) device.write(510, byteArrayOf(0, 0))
            for (failure in listOf(IOException("primary unreadable"), UsbCommunicationException())) {
                val unreadable = ReadFailureDevice(device, 512L until 1024L, failure)

                val info = VentoyDiskScanner().scan(unreadable)

                assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
                assertTrue(info?.needsRepair == true)
                assertTrue(VentoyDiskScanner().hasAnyPartition(unreadable))
                assertFalse(VentoyGpt.readRecoverable(unreadable).redundancyHealthy)
                assertThrows<IllegalArgumentException> { VentoyGpt.read(unreadable) }
            }
        }
    }

    @Test
    fun `unreadable primary without a backup signature is not reported as an empty drive`() {
        val device = ReadFailureDevice(
            memoryDevice(40L * 1024 * 1024),
            512L until 1024L,
            IOException("primary unreadable"),
        )

        assertThrows<IOException> { VentoyDiskScanner().scan(device) }
        assertThrows<IOException> { VentoyDiskScanner().hasAnyPartition(device) }
    }

    @Test
    fun `backup signature alone cannot recover an unreadable primary with invalid backup CRC`() {
        val device = installedGptDevice()
        device.write(device.sizeBytes - 512 + 16, ByteArray(4))
        val unreadable = ReadFailureDevice(device, 512L until 1024L, IOException("primary"))

        assertNull(VentoyDiskScanner().scan(unreadable))
        assertThrows<IllegalArgumentException> { VentoyGpt.readRecoverable(unreadable) }
    }

    @Test
    fun `editable GPT names do not replace geometry and type validation`() {
        val device = installedGptDevice()
        rewriteGptTables(device, ::renameGptPartitions)
        assertNotNull(VentoyDiskScanner().scan(device))
        assertEquals("بيانات", VentoyGpt.read(device).partition1.name)
        assertEquals("", VentoyGpt.read(device).partition2.name)

        rewriteGptTables(device) { table -> table.writeUInt64Le(32, 2049) }
        assertNull(VentoyDiskScanner().scan(device))
        rewriteGptTables(device) { table ->
            table.writeUInt64Le(32, 2048)
            table[128] = (table[128].toInt() xor 1).toByte()
        }
        assertNull(VentoyDiskScanner().scan(device))
        rewriteGptTables(device) { table ->
            table[128] = (table[128].toInt() xor 1).toByte()
            table.writeUInt64Le(48, 1)
        }
        assertNull(VentoyDiskScanner().scan(device))
    }

    @Test
    fun `rejects GPT copies with conflicting editable names and valid checksums`() {
        val device = installedGptDevice()
        var copyIndex = 0
        rewriteGptTables(device) { table ->
            if (copyIndex++ == 0) renameGptPartitions(table)
        }

        assertNull(VentoyDiskScanner().scan(device))
        assertThrows<IllegalArgumentException> { VentoyGpt.repair(device) }
    }

    @Test
    fun `recognizes standard Ventoy layout after partition type bytes change`() {
        val device = memoryDevice(40L * 1024 * 1024)
        VentoyInstaller(syntheticPayload()).install(
            device,
            VentoyInstallOptions(forceInstall = true),
        )
        device.write(
            (VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 4).toLong(),
            byteArrayOf(0x0C),
        )
        device.write(
            (VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 16 + 4).toLong(),
            byteArrayOf(0x06),
        )

        assertNotNull(VentoyDiskScanner().scan(device))
    }

    @Test
    fun `recognizes GPT Ventoy layout`() {
        val device = memoryDevice(40L * 1024 * 1024)
        VentoyInstaller(syntheticPayload()).install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )

        val info = VentoyDiskScanner().scan(device)

        assertNotNull(info)
        assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
        assertFalse(info?.needsRepair ?: true)
    }

    @Test
    fun `recognizes GPT from backup when primary header CRC is damaged`() {
        val device = installedGptDevice()
        device.write(512 + 24, byteArrayOf(0x7F))

        val info = VentoyDiskScanner().scan(device)

        assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
        assertTrue(info?.needsRepair == true)
        assertThrows<IllegalArgumentException> { VentoyGpt.read(device) }
    }

    @Test
    fun `recognizes backup GPT when protective MBR and primary signature are damaged`() {
        val device = installedGptDevice()
        device.write(510, byteArrayOf(0, 0))
        device.write(512, ByteArray(8))

        val info = VentoyDiskScanner().scan(device)

        assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
        assertTrue(info?.needsRepair == true)
        assertTrue(VentoyDiskScanner().hasAnyPartition(device))
    }

    @Test
    fun `marks an incomplete protective MBR span for repair`() {
        val device = installedGptDevice()
        val mbr = device.readBytes(0, 512)
        mbr.writeUInt32Le(VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 12, 1)
        device.write(0, mbr)

        val info = VentoyDiskScanner().scan(device)

        assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
        assertTrue(info?.needsRepair == true)
    }

    @Test
    fun `failed primary repair leaves the valid backup GPT untouched`() {
        val device = installedGptDevice()
        device.write(512 + 24, byteArrayOf(0x7F))
        val backupOffset = device.sizeBytes -
            VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE
        val backup = device.readBytes(
            backupOffset,
            (VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT * 512).toInt(),
        )
        val failingDevice = FailingWriteRawBlockDevice(
            delegate = device,
            failingOffset = VentoyDiskLayout.GPT_PRIMARY_TABLE_START_SECTOR * 512,
        )

        assertThrows<IOException> { VentoyGpt.repair(failingDevice) }

        assertArrayEquals(backup, device.readBytes(backupOffset, backup.size))
        assertTrue(VentoyDiskScanner().scan(device)?.needsRepair == true)
    }

    @Test
    fun `recognizes GPT from primary when backup table CRC is damaged`() {
        val device = installedGptDevice()
        val backupTableOffset = device.sizeBytes -
            VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE
        device.write(backupTableOffset, byteArrayOf(0x7F))

        val info = VentoyDiskScanner().scan(device)

        assertEquals(VentoyPartitionStyle.Gpt, info?.partitionStyle)
        assertTrue(info?.needsRepair == true)
        assertTrue(VentoyGpt.repair(device).redundancyHealthy)
    }

    @Test
    fun `repairs a damaged backup GPT header CRC from the primary copy`() {
        val device = installedGptDevice()
        val backupHeaderOffset = device.sizeBytes - VentoyDiskLayout.SECTOR_SIZE
        device.write(backupHeaderOffset + 16, byteArrayOf(0, 0, 0, 0))

        assertTrue(VentoyDiskScanner().scan(device)?.needsRepair == true)

        val repaired = VentoyGpt.repair(device)

        assertTrue(repaired.redundancyHealthy)
        assertFalse(VentoyDiskScanner().scan(device)?.needsRepair ?: true)
    }

    @Test
    fun `rejects GPT when both partition table CRCs are damaged`() {
        val device = installedGptDevice()
        val backupTableOffset = device.sizeBytes -
            VentoyDiskLayout.GPT_BACKUP_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE
        device.write(2L * 512, byteArrayOf(0x7F))
        device.write(backupTableOffset, byteArrayOf(0x7F))

        assertNull(VentoyDiskScanner().scan(device))
    }

    @Test
    fun `rejects a valid foreign GPT with Ventoy-like geometry`() {
        val device = installedGptDevice()
        rewriteGptPartitionType(device, tableStartSector = 2, headerSector = 1)
        rewriteGptPartitionType(
            device,
            tableStartSector = device.sizeBytes / 512 - 33,
            headerSector = device.sizeBytes / 512 - 1,
        )

        assertNull(VentoyDiskScanner().scan(device))
    }
}

class VentoyMediaErrorTest {
    @Test
    fun `a fatal error while staging cannot fall back to streaming and start an install`(@TempDir scratch: File) {
        val payload = syntheticPayload()
        val failure = MediaChangedException()
        var opens = 0
        val interrupted = VentoyPayload(payload.manifest) { path ->
            // The first open validates the archive. Only the staging read reports a change.
            if (path == "ventoy/ventoy.disk.img.xz") {
                opens++
                if (opens == 2) throw failure
            }
            payload.open(path)
        }
        val device = WriteTrackingDevice(memoryDevice(40L * 1024 * 1024))

        val thrown = assertThrows<MediaChangedException> {
            VentoyInstaller(interrupted, scratchDir = scratch).install(device)
        }
        assertSame(failure, thrown)
        assertTrue(device.writes.isEmpty())
        assertTrue(scratch.listFiles().orEmpty().isEmpty())
    }

    @Test
    fun `a valid backup GPT signature cannot hide a card change during install checks`() {
        val device = installedGptDevice()
        device.write(510, byteArrayOf(0, 0)) // Force the scanner to probe the GPT signatures.
        val scanner = VentoyDiskScanner()
        val installer = VentoyInstaller(syntheticPayload())

        assertAbortsBeforeWriting(device, 512L, MediaChangedException()) { scanner.scan(it) }
        assertAbortsBeforeWriting(device, 512L, MediaChangedException()) { installer.install(it) }
    }

    @Test
    fun `clear and repair stop on fatal reads of either GPT copy even after a successful scan`() {
        val device = installedGptDevice()
        val installer = VentoyInstaller(syntheticPayload())
        for (header in listOf(512L, device.sizeBytes - 512)) {
            assertAbortsBeforeWriting(device, header, NoMediaInsertedException()) {
                VentoyCleaner().clear(it)
            }
            // Clear rechecks extra partitions and Repair rechecks redundancy before writing.
            assertAbortsBeforeWriting(device, header, MediaChangedException(), onRead = 2) {
                VentoyCleaner().clear(it)
            }
            assertAbortsBeforeWriting(device, header, WriteProtectedException(), onRead = 2) {
                installer.upgrade(it)
            }
        }
    }

    @Test
    fun `neither clear mode can erase a card that changed while opening VTOYEFI`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val installer = VentoyInstaller(syntheticPayload())
        for (style in VentoyPartitionStyle.entries) {
            val plan = installer.install(
                device, VentoyInstallOptions(forceInstall = true, partitionStyle = style),
            )
            val bootOffset = plan.partition2StartSector * 512
            for (mode in VentoyClearMode.entries) {
                assertAbortsBeforeWriting(device, bootOffset, MediaChangedException()) {
                    VentoyCleaner().clear(it, VentoyClearOptions(mode))
                }
            }
            assertAbortsBeforeWriting(device, bootOffset, NoMediaInsertedException()) {
                VentoySecureBoot.isEnabled(it, plan.partition2StartSector)
            }
        }
    }

    @Test
    fun `cancelling a metadata scan stops clear before the first write`() {
        val device = installedGptDevice()
        val info = VentoyDiskScanner().scan(device)!!
        val offset = info.partition2StartSector * VentoyDiskLayout.SECTOR_SIZE
        assertAbortsBeforeWriting(device, offset, CancellationException()) { VentoyCleaner().clear(it) }
    }

    @Test
    fun `a card change during version or Secure Boot detection blocks both update and metadata repair`() {
        val device = installedGptDevice()
        val info = VentoyDiskScanner().scan(device)!!
        val fat = Fat16Reader(device, info.partition2StartSector)
        val root = fat.partitionOffsetBytes + fat.firstRootDirSector.toLong() * fat.bytesPerSector
        // An unknown version normally allows metadata-only repair of this damaged GPT.
        device.write(512 + 24, byteArrayOf(0x7F))
        val installer = VentoyInstaller(syntheticPayload("1.1.18"))

        // The fixture looks up /grub/grub.cfg, then /ventoy/version, then the EFI directory.
        for (lookup in 1..3) {
            assertAbortsBeforeWriting(device, root, MediaChangedException(), onRead = lookup) {
                installer.upgrade(it)
            }
        }
    }

    private fun assertAbortsBeforeWriting(
        device: RawBlockDevice,
        targetOffset: Long,
        failure: Exception,
        onRead: Int = 1,
        operation: (RawBlockDevice) -> Unit,
    ) {
        // A reader may report Unit Attention just once. Subsequent reads would succeed.
        val changingDevice = object : RawBlockDevice by device {
            var matchingReads = 0

            override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
                if (targetOffset in offset until offset + length) {
                    matchingReads++
                    if (matchingReads == onRead) throw failure
                }
                device.read(offset, destination, destinationOffset, length)
            }
        }
        val tracked = WriteTrackingDevice(changingDevice)
        val thrown = org.junit.jupiter.api.Assertions.assertThrows(failure.javaClass) { operation(tracked) }
        assertSame(failure, thrown)
        assertTrue(tracked.writes.isEmpty(), "Unexpected writes after an interrupted read at $targetOffset")
    }
}

class VentoyPayloadTest {
    @Test
    fun `rejects missing manifest asset`() {
        val validHash = "0".repeat(64)
        assertThrows<IllegalArgumentException> {
            VentoyPayloadManifest.parse(
                """
                version=1.1.16
                file=boot/boot.img|1|$validHash
                """.trimIndent(),
            )
        }
    }

    @Test
    fun `rejects wrong payload hash`() {
        val files = syntheticPayloadFiles()
        val manifest = VentoyPayloadManifest(
            version = "1.1.16",
            files = files.mapValues { (path, bytes) ->
                VentoyPayloadFile(path, bytes.size.toLong(), "0".repeat(64))
            },
        )
        val payload = VentoyPayload(manifest) { path -> ByteArrayInputStream(files.getValue(path)) }

        assertThrows<IllegalArgumentException> {
            payload.validate()
        }
    }

    @Test
    fun `rejects wrong version file`() {
        val files = syntheticPayloadFiles(version = "1.1.16")
        val manifest = VentoyPayloadManifest(
            version = "1.1.15",
            files = files.mapValues { (path, bytes) ->
                VentoyPayloadFile(path, bytes.size.toLong(), bytes.sha256Hex())
            },
        ).also { it.requireComplete() }
        val payload = VentoyPayload(manifest) { path -> ByteArrayInputStream(files.getValue(path)) }

        assertThrows<IllegalArgumentException> {
            payload.validate()
        }
    }
}

class ExFatFormatterTest {
    @Test
    fun `writes boot checksum volume label and metadata placement`() {
        val device = memoryDevice(64L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(device.sizeBytes, device.blockSize, "1.1.16")

        val info = ExFatFormatter().format(
            device = device,
            partitionStartSector = plan.partition1StartSector,
            partitionSectorCount = plan.partition1SectorCount,
            label = "Ventoy",
        )

        val bootRegion = device.readBytes(plan.partition1StartSector * 512, 12 * 512)
        val checksum = bootRegion.readUInt32Le(11 * 512)
        assertEquals(info.bootChecksum.toLong() and 0xFFFF_FFFFL, checksum)

        val rootOffset = plan.partition1StartSector * 512 +
            info.clusterHeapOffsetSector * 512 +
            (info.rootDirectoryFirstCluster - 2) * info.clusterSizeBytes
        val root = device.readBytes(rootOffset, info.clusterSizeBytes)
        assertEquals(0x83, root[0].toInt() and 0xff)
        assertEquals(6, root[1].toInt())
        assertEquals('V'.code, root.readUInt16Le(2))
        assertEquals(0x81, root[32].toInt() and 0xff)
        assertEquals(0x82, root[64].toInt() and 0xff)
    }

    @Test
    fun `uses an explicitly selected cluster size`() {
        val device = memoryDevice(64L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(device.sizeBytes, device.blockSize, "1.1.16")

        val info = ExFatFormatter().format(
            device = device,
            partitionStartSector = plan.partition1StartSector,
            partitionSectorCount = plan.partition1SectorCount,
            clusterSize = VentoyClusterSize.KiB64,
        )

        val bootSector = device.readBytes(plan.partition1StartSector * 512, 512)
        assertEquals(64 * 1024, info.clusterSizeBytes)
        assertEquals(7, bootSector[109].toInt())
    }

    @Test
    fun `one random volume serial reaches both boot regions and their checksum`() {
        val device = memoryDevice(64L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(device.sizeBytes, device.blockSize, "1.1.16")
        val random = object : SecureRandom() {
            override fun nextInt() = -2
        }

        val info = ExFatFormatter(random).format(
            device = device,
            partitionStartSector = plan.partition1StartSector,
            partitionSectorCount = plan.partition1SectorCount,
        )

        val offset = plan.partition1StartSector * 512
        val main = device.readBytes(offset, 12 * 512)
        val backup = device.readBytes(offset + 12 * 512, 12 * 512)
        assertEquals(0xFFFF_FFFEL, info.volumeSerial)
        assertEquals(info.volumeSerial, main.readUInt32Le(100))
        assertArrayEquals(main, backup)
        assertEquals(
            ExFatFormatter.bootChecksum(main).toLong() and 0xFFFF_FFFFL,
            main.readUInt32Le(11 * 512),
        )
    }

    @Test
    fun `sizes where FAT growth oscillates the cluster count finish with a valid layout`() {
        for (sample in OSCILLATING_LAYOUTS) {
            val info = assertTimeoutPreemptively(Duration.ofSeconds(30)) {
                ExFatFormatter().calculateLayout(2048, sample.sectors, sample.clusterBytes)
            }

            assertEquals(sample.clusters, info.clusterCount)
            assertEquals(sample.fatSectors, info.fatLengthSectors)
            assertEquals(sample.heapSector, info.clusterHeapOffsetSector)
            assertValidExFatGeometry(info, sample.sectors)
        }
    }

    @Test
    fun `sizes around each oscillation keep a valid layout`() {
        for (sample in OSCILLATING_LAYOUTS) {
            val sectorsPerCluster = sample.clusterBytes / 512L
            for (step in -2L..2L) {
                val sectors = sample.sectors + step * sectorsPerCluster
                val info = assertTimeoutPreemptively(Duration.ofSeconds(30)) {
                    ExFatFormatter().calculateLayout(2048, sectors, sample.clusterBytes)
                }
                assertValidExFatGeometry(info, sectors)
            }
        }
    }

    @Test
    fun `formatting reports each mebibyte of the FAT and allocation bitmap`() {
        val sectors = 2L * 1024 * 1024 * 1024 * 1024 / 512 - 2048
        val device = DiscardingRawBlockDevice((2048 + sectors) * 512)
        val updates = mutableListOf<Pair<Long, Long>>()

        val info = ExFatFormatter().format(
            device = device,
            partitionStartSector = 2048,
            partitionSectorCount = sectors,
            clusterSize = VentoyClusterSize.KiB32,
        ) { processed, total -> updates += processed to total }

        val fatBytes = info.fatLengthSectors * 512
        val bitmapClusters = info.upcaseTableFirstCluster - info.allocationBitmapFirstCluster
        val totalBytes = fatBytes + bitmapClusters * info.clusterSizeBytes
        assertTrue(fatBytes > 255L * 1024 * 1024)
        assertEquals(totalBytes, updates.last().first)
        assertTrue(updates.all { (_, total) -> total == totalBytes })
        val steps = updates.map { it.first }.zipWithNext { before, after -> after - before }
        assertTrue(steps.all { it in 1..1024L * 1024 })
    }

    @Test
    fun `writes the recommended compressed upcase table`() {
        val table = ExFatFormatter.buildUpcaseTable()
        assertEquals(5836, table.size)
        assertEquals(0xE619_D30DL, ExFatFormatter.upcaseChecksum(table).toLong())

        val device = memoryDevice(64L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(device.sizeBytes, device.blockSize, "1.1.16")
        val info = ExFatFormatter().format(
            device = device,
            partitionStartSector = plan.partition1StartSector,
            partitionSectorCount = plan.partition1SectorCount,
        )

        val heap = plan.partition1StartSector * 512 + info.clusterHeapOffsetSector * 512
        fun clusterOffset(cluster: Long) = heap + (cluster - 2) * info.clusterSizeBytes
        val root = device.readBytes(clusterOffset(info.rootDirectoryFirstCluster), 96)
        assertEquals(0x82, root[64].toInt() and 0xff)
        assertEquals(0xE619_D30DL, root.readUInt32Le(68))
        assertEquals(info.upcaseTableFirstCluster, root.readUInt32Le(84))
        assertEquals(5836L, root.readUInt64Le(88))
        assertArrayEquals(
            table,
            device.readBytes(clusterOffset(info.upcaseTableFirstCluster), table.size),
        )
    }

    @Test
    fun `metadata clusters are chained in the FAT and marked in the bitmap`() {
        val device = memoryDevice(64L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(device.sizeBytes, device.blockSize, "1.1.16")

        val info = ExFatFormatter().format(
            device = device,
            partitionStartSector = plan.partition1StartSector,
            partitionSectorCount = plan.partition1SectorCount,
        )

        val start = plan.partition1StartSector * 512
        val fat = device.readBytes(start + info.fatOffsetSector * 512, info.fatLengthSectors.toInt() * 512)
        val endOfChain = 0xFFFF_FFFFL
        val expected = buildMap {
            put(0L, 0xFFFF_FFF8L)
            put(1L, endOfChain)
            for ((first, next) in listOf(
                info.allocationBitmapFirstCluster to info.upcaseTableFirstCluster,
                info.upcaseTableFirstCluster to info.rootDirectoryFirstCluster,
            )) {
                for (cluster in first until next - 1) put(cluster, cluster + 1)
                put(next - 1, endOfChain)
            }
            put(info.rootDirectoryFirstCluster, endOfChain)
            put(info.rootDirectoryFirstCluster + 1, 0L)
        }
        for ((cluster, value) in expected) {
            assertEquals(value, fat.readUInt32Le(cluster.toInt() * 4), "FAT entry $cluster")
        }

        val heap = start + info.clusterHeapOffsetSector * 512
        val bitmap = device.readBytes(heap, info.clusterSizeBytes)
        val usedClusters = (info.rootDirectoryFirstCluster - 1).toInt()
        for (index in 0..usedClusters) {
            val used = bitmap[index / 8].toInt() and (1 shl (index % 8)) != 0
            assertEquals(index < usedClusters, used, "Bitmap bit $index")
        }
    }

    @Test
    fun `sizes that already converged keep their layout`() {
        val info = ExFatFormatter().calculateLayout(2048, 31_199_232L, 32 * 1024)

        assertEquals(487_428L, info.clusterCount)
        assertEquals(3809L, info.fatLengthSectors)
        assertEquals(3840L, info.clusterHeapOffsetSector)
    }

    @Test
    fun `automatic format completes on a partition that used to hang`() {
        val sectors = 31_264_448L
        val device = DiscardingRawBlockDevice((2048 + sectors) * 512)

        val info = assertTimeoutPreemptively(Duration.ofSeconds(30)) {
            ExFatFormatter().format(device, 2048, sectors)
        }

        assertEquals(32 * 1024, info.clusterSizeBytes)
        assertEquals(488_446L, info.clusterCount)
    }

    private fun assertValidExFatGeometry(info: ExFatFormatInfo, sectors: Long) {
        val sectorsPerCluster = info.clusterSizeBytes / 512L
        assertEquals((sectors - info.clusterHeapOffsetSector) / sectorsPerCluster, info.clusterCount)
        assertEquals(0L, info.clusterHeapOffsetSector % sectorsPerCluster)
        assertTrue(info.fatLengthSectors * 512 >= (info.clusterCount + 2) * 4)
        assertTrue(info.fatOffsetSector + info.fatLengthSectors <= info.clusterHeapOffsetSector)
    }

    private data class OscillatingLayout(
        val sectors: Long,
        val clusterBytes: Int,
        val clusters: Long,
        val fatSectors: Long,
        val heapSector: Long,
    )

    private companion object {
        private val OSCILLATING_LAYOUTS = listOf(
            OscillatingLayout(31_264_448L, 32 * 1024, 488_446L, 3817L, 3904L),
            OscillatingLayout(31_788_800L, 32 * 1024, 496_638L, 3881L, 3968L),
            OscillatingLayout(62_525_056L, 64 * 1024, 488_446L, 3817L, 3968L),
            OscillatingLayout(91_490_816L, 128 * 1024, 357_374L, 2793L, 3072L),
            OscillatingLayout(1_978_168_320L, 256 * 1024, 3_863_550L, 30_185L, 30_720L),
        )
    }
}

class VentoyVersionTest {
    @Test
    fun `accepts unsigned dotted versions with existing normalization`() {
        for (version in listOf("1.1.16", "v1.1.16", "  v1.1.16\r\n", "01.01.016", "1.1.16.0")) {
            assertEquals(VentoyVersionRelation.Same, VentoyVersion.compare(version, "1.1.16"), version)
            assertTrue(VentoyVersion.isPayloadCompatible(version, "1.1.16"), version)
        }
        assertEquals(VentoyVersionRelation.Older, VentoyVersion.compare("1.1", "1.1.16"))
    }

    @Test
    fun `malformed numeric versions are unknown and incompatible on either side`() {
        for (version in listOf(
            "-1.1.17", "1.-1.17", "1.1.-17", "+1.1.17", "1.+1.17", "1.1.+17",
            "1.1.١٧", "1.1.１７", "1", "1..17", ".1.17", "1.1.", "1. 1.17",
            "1.1.17-beta", "vv1.1.17", "1.1.2147483648", "", " ",
        )) {
            assertEquals(VentoyVersionRelation.Unknown, VentoyVersion.compare(version, "1.1.16"), version)
            assertEquals(VentoyVersionRelation.Unknown, VentoyVersion.compare("1.1.16", version), version)
            assertFalse(VentoyVersion.isPayloadCompatible(version, "1.1.16"), version)
            assertFalse(VentoyVersion.isPayloadCompatible("1.1.16", version), version)
        }
    }

    @Test
    fun `reads installed version from official grub config format`() {
        val config = """
            set timeout=10
            set VENTOY_VERSION="1.1.17"
            export VENTOY_VERSION
        """.trimIndent()

        assertEquals("1.1.17", VentoyVersion.fromGrubConfig(config))
    }

    @Test
    fun `compares numeric Ventoy versions`() {
        assertEquals(VentoyVersionRelation.Older, VentoyVersion.compare("1.1.9", "1.1.16"))
        assertEquals(VentoyVersionRelation.Same, VentoyVersion.compare("v1.1.16", "1.1.16"))
        assertEquals(VentoyVersionRelation.Newer, VentoyVersion.compare("1.2.0", "1.1.16"))
        assertEquals(VentoyVersionRelation.Unknown, VentoyVersion.compare("dev", "1.1.16"))
        assertTrue(VentoyVersion.isPayloadCompatible("1.1.17", "1.1.16"))
        assertFalse(VentoyVersion.isPayloadCompatible("1.2.0", "1.1.16"))
        assertFalse(VentoyVersion.isPayloadCompatible("1.1.15", "1.1.16"))
    }
}

class VentoyInstallerTest {
    @Test
    fun `nonforce install refuses unknown and newer Ventoy while explicit force reinstalls`() {
        for (style in VentoyPartitionStyle.entries) {
            for (version in listOf(null, "1.1.17")) {
                val device = memoryDevice(40L * 1024 * 1024)
                // A blank drive still accepts an ordinary, non-force installation.
                val plan = VentoyInstaller(syntheticPayload("1.1.17")).install(
                    device, VentoyInstallOptions(partitionStyle = style),
                )
                device.write(plan.partition2StartSector * 512, syntheticDiskImage(version))
                assertEquals(version, VentoyDiskScanner().scan(device)?.installedVersion)
                assertNotNull(VentoyDiskScanner().scan(device))
                val writes = WriteTrackingDevice(device)
                val installer = VentoyInstaller(syntheticPayload("1.1.16"))

                val error = assertThrows<IllegalStateException> {
                    installer.install(writes, VentoyInstallOptions(partitionStyle = style))
                }

                assertEquals(
                    "The USB drive already has a partition table. Use force install to overwrite it.",
                    error.message,
                )
                assertTrue(writes.writes.isEmpty(), "Unexpected writes for $style version '$version'")

                installer.install(writes, VentoyInstallOptions(forceInstall = true, partitionStyle = style))

                assertTrue(writes.writes.isNotEmpty())
                val reinstalled = VentoyDiskScanner().scan(device)
                assertEquals("1.1.16", reinstalled?.installedVersion)
                assertEquals(style, reinstalled?.partitionStyle)
                assertFalse(reinstalled?.needsRepair ?: true)
            }
        }
    }

    @Test
    fun `nonforce install refuses an unrecognized partition without writes`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val mbr = ByteArray(512)
        mbr[510] = 0x55
        mbr[511] = 0xAA.toByte()
        mbr[446 + 4] = 0x83.toByte()
        mbr.writeUInt32Le(446 + 8, 2048)
        mbr.writeUInt32Le(446 + 12, 4096)
        device.write(0, mbr)
        assertNull(VentoyDiskScanner().scan(device))
        val writes = WriteTrackingDevice(device)

        assertThrows<IllegalStateException> { VentoyInstaller(syntheticPayload()).install(writes) }

        assertTrue(writes.writes.isEmpty())
    }

    @Test
    fun `unknown or newer installed version refuses payload replacement before any write`() {
        for (style in VentoyPartitionStyle.entries) {
            for (version in listOf(null, "", "dev", "1.1.17", "1.-1.17", "1.1.+16", "1.1.١٦", "1")) {
                val device = memoryDevice(40L * 1024 * 1024)
                VentoyInstaller(syntheticPayload()).install(
                    device, VentoyInstallOptions(forceInstall = true, partitionStyle = style),
                )
                val info = VentoyDiskScanner().scan(device)!!
                device.write(info.partition2StartSector * 512, syntheticDiskImage(version))
                val writes = WriteTrackingDevice(device)

                assertThrows<IllegalArgumentException> {
                    VentoyInstaller(syntheticPayload()).upgrade(writes)
                }

                assertTrue(writes.writes.isEmpty(), "Unexpected writes for $style version '$version'")
            }
        }
    }

    @Test
    fun `version read failure refuses update without writes`() {
        val device = installedGptDevice()
        val info = VentoyDiskScanner().scan(device)!!
        val unreadable = ReadFailureDevice(
            device,
            info.partition2StartSector * 512 until (info.partition2EndSector + 1) * 512,
            IOException("version unreadable"),
        )
        val writes = WriteTrackingDevice(unreadable)

        assertThrows<IllegalArgumentException> {
            VentoyInstaller(syntheticPayload()).upgrade(writes)
        }
        assertTrue(writes.writes.isEmpty())
    }

    @Test
    fun `persistent primary read failure aborts repair before boot and payload writes`() {
        val device = installedGptDevice()
        val before = device.readBytes(0, device.sizeBytes.toInt())
        val unreadable = ReadFailureDevice(device, 512L until 1024L, IOException("primary"))
        val writes = WriteTrackingDevice(unreadable)

        assertThrows<IOException> { VentoyInstaller(syntheticPayload()).upgrade(writes) }

        assertTrue(writes.writes.isNotEmpty())
        assertTrue(writes.writes.all { it.first >= 512 && it.last < 34L * 512 })
        assertArrayEquals(before, device.readBytes(0, before.size))
    }

    @Test
    fun `unknown version permits only GPT metadata repair and preserves edited names`() {
        val device = installedGptDevice()
        val info = VentoyDiskScanner().scan(device)!!
        device.write(info.partition2StartSector * 512, syntheticDiskImage("dev"))
        rewriteGptTables(device, ::renameGptPartitions)
        val before = device.readBytes(0, device.sizeBytes.toInt())
        device.write(512 + 24, byteArrayOf(0x7F))
        val writes = WriteTrackingDevice(device)

        val repaired = VentoyInstaller(syntheticPayload()).upgrade(writes)

        assertEquals("dev", repaired.installedVersion)
        assertFalse(repaired.needsRepair)
        assertArrayEquals(before, device.readBytes(0, before.size))
        assertTrue(writes.writes.all { it.last < 34L * 512 })
    }

    @Test
    fun `update accepts and preserves edited GPT names`() {
        val device = installedGptDevice()
        rewriteGptTables(device, ::renameGptPartitions)
        val primary = device.readBytes(512, 33 * 512)
        val backup = device.readBytes(device.sizeBytes - 33L * 512, 33 * 512)

        VentoyInstaller(syntheticPayload()).upgrade(device)

        assertArrayEquals(primary, device.readBytes(512, primary.size))
        assertArrayEquals(backup, device.readBytes(device.sizeBytes - backup.size, backup.size))
    }

    @Test
    fun `updates never write tail sectors even when interrupted during core write`() {
        for (style in VentoyPartitionStyle.entries) {
            for (interrupt in listOf(false, true)) {
                val device = memoryDevice(40L * 1024 * 1024)
                VentoyInstaller(syntheticPayload("1.1.15")).install(
                    device, VentoyInstallOptions(forceInstall = true, partitionStyle = style),
                )
                val tail = ByteArray(8 * 512) { (it % 197).toByte() }
                val tailOffset = 2040L * 512
                val coreStart = if (style == VentoyPartitionStyle.Mbr) 1L else 34L
                val installedTail = ByteArray(tail.size) {
                    (((2040 - coreStart) * 512 + it) % 251).toByte()
                }
                assertArrayEquals(installedTail, device.readBytes(tailOffset, tail.size))
                device.write(tailOffset, tail)
                // Sector 2039 must still be replaced, right up to the preservation boundary.
                device.write(2039L * 512, ByteArray(512))
                val writes = WriteTrackingDevice(
                    device,
                    interruptAfterWritingOffset = if (interrupt) 2039L * 512 else null,
                )
                val installer = VentoyInstaller(syntheticPayload())

                if (interrupt) {
                    assertThrows<IOException> { installer.upgrade(writes) }
                } else {
                    assertEquals("1.1.16", installer.upgrade(writes).installedVersion)
                }

                assertArrayEquals(tail, device.readBytes(tailOffset, tail.size))
                assertTrue(writes.writes.none { it.first < 2048L * 512 && it.last >= tailOffset })
                val expected = ByteArray(512) { (((2039 - coreStart) * 512 + it) % 251).toByte() }
                assertArrayEquals(expected, device.readBytes(2039L * 512, 512))
            }
        }
    }

    @Test
    fun `streams xz payload into a memory block device`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val payload = syntheticPayload()

        val plan = VentoyInstaller(payload).install(
            device = device,
            options = VentoyInstallOptions(forceInstall = true),
        )

        val mbr = device.readBytes(0, 512)
        assertTrue(VentoyMbr.hasBootSignature(mbr))
        val entries = VentoyMbr.parse(mbr)
        assertEquals(plan.partition2StartSector, entries[1].startSector)
        assertEquals(0x83, device.readBytes(plan.partition1StartSector * 512 + rootEntryOffset(device, plan), 1)[0].toInt() and 0xff)
        assertArrayEquals(byteArrayOf(0, 1, 2, 3), device.readBytes(512, 4))
    }

    @Test
    fun `installs GPT layout with primary and backup tables`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val plan = VentoyInstaller(syntheticPayload()).install(
            device = device,
            options = VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )

        val protectiveMbr = VentoyMbr.parse(device.readBytes(0, 512)).first()
        val primaryHeader = device.readBytes(512, 512)
        val primaryEntries = device.readBytes(2L * 512, 32 * 512)
        val gpt = VentoyGpt.read(device)
        assertEquals(0xEE, protectiveMbr.type)
        assertArrayEquals("EFI PART".encodeToByteArray(), primaryHeader.copyOfRange(0, 8))
        assertEquals(1, primaryHeader.readUInt64Le(24))
        assertEquals(device.sizeBytes / 512 - 1, primaryHeader.readUInt64Le(32))
        assertEquals(34, primaryHeader.readUInt64Le(40))
        assertArrayEquals(
            byteArrayOf(
                0xA2.toByte(), 0xA0.toByte(), 0xD0.toByte(), 0xEB.toByte(),
                0xE5.toByte(), 0xB9.toByte(), 0x33, 0x44,
                0x87.toByte(), 0xC0.toByte(), 0x68, 0xB6.toByte(),
                0xB7.toByte(), 0x26, 0x99.toByte(), 0xC7.toByte(),
            ),
            primaryEntries.copyOfRange(0, 16),
        )
        assertEquals(plan.partition1StartSector, gpt.partition1.startSector)
        assertEquals(plan.partition2StartSector, gpt.partition2.startSector)
        assertEquals("VTOYEFI", gpt.partition2.name)
        assertEquals(Long.MIN_VALUE, gpt.partition2.attributes)
        assertArrayEquals(
            byteArrayOf(0, 1, 2, 3),
            device.readBytes(VentoyDiskLayout.GPT_FIRST_USABLE_SECTOR * 512, 4),
        )
        assertEquals(0x23, device.readBytes(17908, 1)[0].toInt() and 0xff)
    }

    @Test
    fun `upgrade preserves partition one bytes`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val payload = syntheticPayload()
        val installer = VentoyInstaller(payload)
        val plan = installer.install(device, VentoyInstallOptions(forceInstall = true))
        val markerOffset = plan.partition1StartSector * 512 + 4L * 1024 * 1024
        val marker = "keep-me".encodeToByteArray()
        device.write(markerOffset, marker)
        val identity = device.readBytes(VentoyDiskLayout.VENTOY_UUID_OFFSET.toLong(), 60)

        val info = installer.upgrade(device)

        assertTrue(info.supportedForUpgrade)
        assertArrayEquals(marker, device.readBytes(markerOffset, marker.size))
        assertArrayEquals(
            identity.copyOfRange(0, 16),
            device.readBytes(VentoyDiskLayout.VENTOY_UUID_OFFSET.toLong(), 16),
        )
        assertArrayEquals(
            identity.copyOfRange(56, 60),
            device.readBytes(VentoyDiskLayout.DISK_SIGNATURE_OFFSET.toLong(), 4),
        )
    }

    @Test
    fun `upgrade preserves extra MBR partitions in reserved space`() {
        val device = memoryDevice(64L * 1024 * 1024)
        val installer = VentoyInstaller(syntheticPayload())
        installer.install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                reservedSpaceBytes = 8L * 1024 * 1024,
            ),
        )
        val extraEntriesOffset = VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 2 * 16
        val extraEntries = ByteArray(32) { (it + 1).toByte() }
        device.write(extraEntriesOffset.toLong(), extraEntries)

        installer.upgrade(device)

        assertArrayEquals(extraEntries, device.readBytes(extraEntriesOffset.toLong(), 32))
    }

    @Test
    fun `upgrade preserves GPT tables and partition one bytes`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val installer = VentoyInstaller(syntheticPayload())
        val plan = installer.install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )
        val markerOffset = plan.partition1StartSector * 512 + 2L * 1024 * 1024
        val marker = "keep-gpt".encodeToByteArray()
        device.write(markerOffset, marker)
        val coreTailOffset = 2040L * 512
        val coreTailMarker = "keep-core-tail".encodeToByteArray()
        device.write(coreTailOffset, coreTailMarker)
        val primaryGpt = device.readBytes(512, 33 * 512)
        val backupGpt = device.readBytes(device.sizeBytes - 33L * 512, 33 * 512)

        val info = installer.upgrade(device)

        assertEquals(VentoyPartitionStyle.Gpt, info.partitionStyle)
        assertArrayEquals(marker, device.readBytes(markerOffset, marker.size))
        assertArrayEquals(
            coreTailMarker,
            device.readBytes(coreTailOffset, coreTailMarker.size),
        )
        assertArrayEquals(primaryGpt, device.readBytes(512, primaryGpt.size))
        assertArrayEquals(
            backupGpt,
            device.readBytes(device.sizeBytes - backupGpt.size, backupGpt.size),
        )
    }

    @Test
    fun `repair rebuilds damaged primary GPT and preserves disk identity and files`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val installer = VentoyInstaller(syntheticPayload())
        val plan = installer.install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )
        val diskGuid = device.readBytes(512 + 56, 16)
        val partitionGuids = device.readBytes(2L * 512 + 16, 16 + 128)
        val markerOffset = plan.partition1StartSector * 512 + 1024L * 1024
        val marker = "repair-keeps-me".encodeToByteArray()
        device.write(markerOffset, marker)
        device.write(512 + 24, byteArrayOf(0x7F))

        val damagedInfo = VentoyDiskScanner().scan(device)
        assertTrue(damagedInfo?.needsRepair == true)

        val repairedInfo = installer.upgrade(device)

        assertFalse(repairedInfo.needsRepair)
        assertTrue(VentoyGpt.read(device).redundancyHealthy)
        assertArrayEquals(diskGuid, device.readBytes(512 + 56, 16))
        assertArrayEquals(partitionGuids, device.readBytes(2L * 512 + 16, 16 + 128))
        assertArrayEquals(marker, device.readBytes(markerOffset, marker.size))
    }

    @Test
    fun `repair restores a damaged protective MBR and preserves files`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val installer = VentoyInstaller(syntheticPayload())
        val plan = installer.install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )
        val markerOffset = plan.partition1StartSector * 512 + 1024L * 1024
        val marker = "protective-mbr-repair".encodeToByteArray()
        device.write(markerOffset, marker)
        device.write(510, byteArrayOf(0, 0))

        assertTrue(VentoyDiskScanner().scan(device)?.needsRepair == true)

        val repaired = installer.upgrade(device)

        assertFalse(repaired.needsRepair)
        assertTrue(VentoyMbr.hasBootSignature(device.readBytes(0, 512)))
        assertEquals(0xEE, VentoyMbr.parse(device.readBytes(0, 512)).first().type)
        assertArrayEquals(marker, device.readBytes(markerOffset, marker.size))
    }

    @Test
    fun `repairs newer GPT metadata without downgrading its payload`() {
        val device = memoryDevice(40L * 1024 * 1024)
        val installedPayload = syntheticPayload("1.1.17")
        val plan = VentoyInstaller(installedPayload).install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )
        assertEquals("1.1.17", VentoyDiskScanner().scan(device)?.installedVersion)
        val coreBefore = device.readBytes(34L * 512, 2014 * 512)
        val payloadBefore = device.readBytes(plan.partition2StartSector * 512, 1024 * 1024)
        device.write(512 + 24, byteArrayOf(0x7F))

        val repaired = VentoyInstaller(
            payload = syntheticPayload("1.1.16"),
        ).upgrade(device)

        assertFalse(repaired.needsRepair)
        assertEquals("1.1.17", repaired.installedVersion)
        assertTrue(VentoyGpt.read(device).redundancyHealthy)
        assertArrayEquals(coreBefore, device.readBytes(34L * 512, coreBefore.size))
        assertArrayEquals(
            payloadBefore,
            device.readBytes(plan.partition2StartSector * 512, payloadBefore.size),
        )
    }

    @Test
    fun `install refuses an unusable payload before touching the drive`() {
        for (files in unusablePayloads()) {
            val writes = WriteTrackingDevice(memoryDevice(40L * 1024 * 1024))

            assertThrows<Exception> {
                VentoyInstaller(VentoyPayload.fromBytes("1.1.16", files))
                    .install(writes, VentoyInstallOptions(forceInstall = true))
            }

            assertTrue(writes.writes.isEmpty())
        }
    }

    @Test
    fun `update refuses an unusable payload before touching the drive`() {
        for (files in unusablePayloads()) {
            val writes = WriteTrackingDevice(installedGptDevice())

            assertThrows<Exception> {
                VentoyInstaller(VentoyPayload.fromBytes("1.1.16", files)).upgrade(writes)
            }

            assertTrue(writes.writes.isEmpty())
        }
    }

    private fun unusablePayloads(): List<Map<String, ByteArray>> {
        val files = syntheticPayloadFiles()
        val core = "boot/core.img.xz"
        val disk = "ventoy/ventoy.disk.img.xz"
        return listOf(
            files + (core to xz(ByteArray(512))),
            files + (disk to xz(ByteArray(31 * 1024 * 1024))),
            files + (disk to xz(ByteArray(33 * 1024 * 1024))),
            files + (disk to files.getValue(disk).copyOf(1024)),
            files + ("boot/boot.img" to ByteArray(511)),
        )
    }

    @Test
    fun `install forwards formatting progress`() {
        val stages = mutableListOf<VentoyInstallProgress>()

        VentoyInstaller(syntheticPayload()).install(
            memoryDevice(40L * 1024 * 1024),
            VentoyInstallOptions(forceInstall = true),
        ) { stages += it }

        val formatting = stages.filter { it.stage == VentoyInstallStage.FormattingExFat }
        assertTrue(formatting.last().totalBytes > 0)
        assertEquals(formatting.last().totalBytes, formatting.last().processedBytes)
    }

    @Test
    fun `install syncs the drive after its last write and before verifying`() {
        for (style in VentoyPartitionStyle.entries) {
            assertSyncedBeforeVerifying(memoryDevice(40L * 1024 * 1024)) { device, onProgress ->
                VentoyInstaller(syntheticPayload()).install(
                    device,
                    VentoyInstallOptions(forceInstall = true, partitionStyle = style),
                    onProgress,
                )
            }
        }
    }

    @Test
    fun `update syncs the drive after its last write and before verifying`() {
        assertSyncedBeforeVerifying(installedGptDevice()) { device, onProgress ->
            VentoyInstaller(syntheticPayload()).upgrade(device, onProgress)
        }
    }

    @Test
    fun `metadata repair syncs the drive after its last write and before verifying`() {
        val device = memoryDevice(40L * 1024 * 1024)
        VentoyInstaller(syntheticPayload("1.1.17")).install(
            device,
            VentoyInstallOptions(forceInstall = true, partitionStyle = VentoyPartitionStyle.Gpt),
        )
        device.write(512 + 24, byteArrayOf(0x7F))

        assertSyncedBeforeVerifying(device) { ordered, onProgress ->
            VentoyInstaller(syntheticPayload("1.1.16")).upgrade(ordered, onProgress)
        }
    }

    @Test
    fun `a failed sync never reports a completed operation`() {
        val device = OperationOrderDevice(
            memoryDevice(40L * 1024 * 1024),
            flushFailure = IOException("Disconnected during sync"),
        )
        val stages = mutableListOf<VentoyInstallStage>()

        assertThrows<IOException> {
            VentoyInstaller(syntheticPayload()).install(
                device,
                VentoyInstallOptions(forceInstall = true),
            ) { stages += it.stage }
        }

        assertFalse(VentoyInstallStage.Verifying in stages)
        assertFalse(VentoyInstallStage.Complete in stages)
    }

    private fun assertSyncedBeforeVerifying(
        device: RawBlockDevice,
        operation: (RawBlockDevice, (VentoyInstallProgress) -> Unit) -> Unit,
    ) {
        val ordered = OperationOrderDevice(device)

        operation(ordered) { progress ->
            if (progress.stage == VentoyInstallStage.Verifying) ordered.operations += "verify"
        }

        val lastWrite = ordered.operations.lastIndexOf("write")
        val firstVerify = ordered.operations.indexOf("verify")
        assertTrue(lastWrite in 0 until firstVerify)
        assertTrue("flush" in ordered.operations.subList(lastWrite, firstVerify))
    }

    @Test
    fun `post-write verification rejects a corrupted VTOYEFI payload`() {
        val backing = memoryDevice(40L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(backing.sizeBytes, backing.blockSize, "1.1.16")
        val targetOffset = plan.partition2StartSector * 512 + 4096 + 77
        val device = CorruptingRawBlockDevice(delegate = backing, targetOffset = targetOffset)

        val exception = assertThrows<VentoyVerificationFailedException> {
            VentoyInstaller(syntheticPayload()).install(
                device,
                VentoyInstallOptions(forceInstall = true),
            )
        }
        assertEquals(targetOffset, exception.deviceOffset)
    }

    @Test
    fun `post-write verification reports the first changed byte of the MBR boot core`() {
        // Regression: a drive that altered the core image was reported as an unknown error
        // at the start of the 1 MiB verification chunk (offset 512) instead of the bad byte.
        val targetOffset = 512L + 300
        val device = ReadCorruptingRawBlockDevice(
            delegate = memoryDevice(40L * 1024 * 1024),
            targetOffset = targetOffset,
        )

        val exception = assertThrows<VentoyVerificationFailedException> {
            VentoyInstaller(syntheticPayload()).install(
                device,
                VentoyInstallOptions(forceInstall = true),
            )
        }
        assertEquals(targetOffset, exception.deviceOffset)
    }
}

class BlockDeviceRawBlockDeviceTest {
    @Test
    fun `batches aligned transfers into one driver command`() {
        val driver = CountingBlockDeviceDriver(blocks = 16, blockSize = 512)
        val device = BlockDeviceRawBlockDevice(driver)
        val bytes = ByteArray(4 * 512) { (it % 251).toByte() }

        device.write(2L * 512, bytes)
        val readBack = device.readBytes(2L * 512, bytes.size)

        assertArrayEquals(bytes, readBack)
        assertEquals(1, driver.writeCalls)
        assertEquals(1, driver.readCalls)
    }

    @Test
    fun `smaller USB transfers split aligned transfers into Linux sized commands`() {
        val driver = CountingBlockDeviceDriver(blocks = 1024, blockSize = 512)
        val device = BlockDeviceRawBlockDevice(driver, SMALL_USB_TRANSFER_BYTES)
        val bytes = ByteArray(1000 * 512) { (it % 251).toByte() }

        device.write(3L * 512, bytes)
        val readBack = device.readBytes(3L * 512, bytes.size)

        assertArrayEquals(bytes, readBack)
        assertEquals(5, driver.writeCalls)
        assertEquals(5, driver.readCalls)
        assertEquals(SMALL_USB_TRANSFER_BYTES, driver.transferSizes.max())
        assertEquals(1000 * 512, driver.transferSizes.take(5).sum())
    }

    @Test
    fun `transfer limits round down to whole blocks and never below one block`() {
        val largeBlocks = CountingBlockDeviceDriver(blocks = 64, blockSize = 4096)
        BlockDeviceRawBlockDevice(largeBlocks, 10_000).write(0, ByteArray(8 * 4096))
        assertEquals(listOf(8192, 8192, 8192, 8192), largeBlocks.transferSizes)

        val tinyLimit = CountingBlockDeviceDriver(blocks = 16, blockSize = 512)
        val bytes = ByteArray(3 * 512 + 100) { (it % 7).toByte() }
        val device = BlockDeviceRawBlockDevice(tinyLimit, 100)
        device.write(200, bytes)
        assertArrayEquals(bytes, device.readBytes(200, bytes.size))
        assertTrue(tinyLimit.transferSizes.all { it == 512 })
    }

    @Test
    fun `install completes and verifies through smaller USB transfers`() {
        val driver = CountingBlockDeviceDriver(blocks = 40L * 1024 * 2, blockSize = 512)
        val device = BlockDeviceRawBlockDevice(driver, SMALL_USB_TRANSFER_BYTES)

        VentoyInstaller(syntheticPayload()).install(device, VentoyInstallOptions(forceInstall = true))

        assertTrue(driver.transferSizes.isNotEmpty())
        assertTrue(driver.transferSizes.all { it <= SMALL_USB_TRANSFER_BYTES })
    }

    @Test
    fun `flush waits for a caching driver and classifies its failures`() {
        val driver = SynchronizingBlockDeviceDriver()
        val device = BlockDeviceRawBlockDevice(driver)

        device.flush()
        assertEquals(1, driver.synchronizeCalls)

        val failure = IOException("Disconnected during sync")
        driver.failure = failure
        val exception = assertThrows<UsbCommunicationException> { device.flush() }
        assertEquals(failure, exception.cause)

        val changed = MediaChangedException()
        driver.failure = changed
        assertSame(changed, assertThrows<MediaChangedException> { device.flush() })
    }

    @Test
    fun `flush is a no-op for a driver without a cache to synchronize`() {
        val driver = CountingBlockDeviceDriver(blocks = 16, blockSize = 512)

        BlockDeviceRawBlockDevice(driver).flush()

        assertEquals(0, driver.readCalls)
        assertEquals(0, driver.writeCalls)
    }

    @Test
    fun `classifies driver read failures as recoverable USB errors`() {
        val exception = assertThrows<UsbCommunicationException> {
            BlockDeviceRawBlockDevice(failingDriver()).read(0, ByteArray(512))
        }

        assertTrue(exception.cause is IOException)
        assertTrue(exception.cause?.message?.contains("MAX_RECOVERY_ATTEMPTS") == true)
    }

    @Test
    fun `classifies driver write failures as recoverable USB errors`() {
        val exception = assertThrows<UsbCommunicationException> {
            BlockDeviceRawBlockDevice(failingDriver()).write(0, ByteArray(512))
        }

        assertTrue(exception.cause is IOException)
        assertTrue(exception.cause?.message?.contains("MAX_RECOVERY_ATTEMPTS") == true)
    }

    private fun failingDriver() = object : BlockDeviceDriver {
        override val blockSize = 512
        override val blocks = 1024L

        override fun init() = Unit

        override fun read(deviceOffset: Long, buffer: ByteBuffer) {
            throw transferFailure()
        }

        override fun write(deviceOffset: Long, buffer: ByteBuffer) {
            throw transferFailure()
        }
    }

    private fun transferFailure() = IOException(
        "MAX_RECOVERY_ATTEMPTS Exceeded while trying to transfer command to device"
    )
}

private class SynchronizingBlockDeviceDriver : BlockDeviceDriver, CacheSynchronizingBlockDevice {
    override val blockSize = 512
    override val blocks = 16L
    var failure: IOException? = null
    var synchronizeCalls = 0

    override fun init() = Unit
    override fun read(deviceOffset: Long, buffer: ByteBuffer) = Unit
    override fun write(deviceOffset: Long, buffer: ByteBuffer) = Unit

    override fun synchronizeCache() {
        failure?.let { throw it }
        synchronizeCalls++
    }
}

private class CountingBlockDeviceDriver(
    override val blocks: Long,
    override val blockSize: Int,
) : BlockDeviceDriver {
    private val bytes = ByteArray((blocks * blockSize).toInt())
    var readCalls = 0
    var writeCalls = 0
    /** Bytes per driver call, writes and reads in call order. */
    val transferSizes = mutableListOf<Int>()

    override fun init() = Unit

    override fun read(deviceOffset: Long, buffer: ByteBuffer) {
        readCalls++
        transferSizes += buffer.remaining()
        val offset = (deviceOffset * blockSize).toInt()
        buffer.put(bytes, offset, buffer.remaining())
    }

    override fun write(deviceOffset: Long, buffer: ByteBuffer) {
        writeCalls++
        transferSizes += buffer.remaining()
        val offset = (deviceOffset * blockSize).toInt()
        buffer.get(bytes, offset, buffer.remaining())
    }
}

private fun syntheticPayload(version: String = "1.1.16"): VentoyPayload =
    VentoyPayload.fromBytes(version, syntheticPayloadFiles(version))

private fun syntheticPayloadFiles(version: String = "1.1.16"): Map<String, ByteArray> {
    val core = ByteArray(1024 * 1024 - 512) { (it % 251).toByte() }
    val disk = syntheticDiskImage(version)
    return mapOf(
        "boot/boot.img" to ByteArray(512) { 0x42 },
        "boot/core.img.xz" to xz(core),
        "ventoy/ventoy.disk.img.xz" to xz(disk),
        "ventoy/version" to version.encodeToByteArray(),
    )
}

private fun xz(bytes: ByteArray): ByteArray {
    val output = ByteArrayOutputStream()
    XZOutputStream(output, LZMA2Options(1)).use { it.write(bytes) }
    return output.toByteArray()
}

private fun memoryDevice(size: Long): RawBlockDevice =
    BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(size, 512))

private fun installedGptDevice(): RawBlockDevice =
    memoryDevice(40L * 1024 * 1024).also { device ->
        VentoyInstaller(syntheticPayload()).install(
            device,
            VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
            ),
        )
    }

private fun rewriteGptPartitionType(
    device: RawBlockDevice,
    tableStartSector: Long,
    headerSector: Long,
) {
    val tableLength = VentoyDiskLayout.GPT_PARTITION_ENTRY_COUNT *
        VentoyDiskLayout.GPT_PARTITION_ENTRY_SIZE
    val table = device.readBytes(tableStartSector * 512, tableLength)
    table[0] = (table[0].toInt() xor 0x01).toByte()
    device.write(tableStartSector * 512, table)

    val tableCrc = CRC32().run {
        update(table)
        value
    }
    val header = device.readBytes(headerSector * 512, 512)
    header.writeUInt32Le(88, tableCrc)
    header.writeUInt32Le(16, 0)
    val headerSize = header.readUInt32Le(12).toInt()
    val headerCrc = CRC32().run {
        update(header, 0, headerSize)
        value
    }
    header.writeUInt32Le(16, headerCrc)
    device.write(headerSector * 512, header)
}

/** Accepts a full-size format without allocating the drive it describes. */
private class DiscardingRawBlockDevice(
    override val sizeBytes: Long,
) : RawBlockDevice {
    override val blockSize: Int = 512

    override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) =
        destination.fill(0, destinationOffset, destinationOffset + length)

    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) = Unit
}

/** Stores writes faithfully but returns one changed byte, like a failing drive. */
private class ReadCorruptingRawBlockDevice(
    private val delegate: RawBlockDevice,
    private val targetOffset: Long,
) : RawBlockDevice by delegate {
    override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
        delegate.read(offset, destination, destinationOffset, length)
        if (targetOffset in offset until offset + length) {
            val index = destinationOffset + (targetOffset - offset).toInt()
            destination[index] = (destination[index].toInt() xor 0x01).toByte()
        }
    }
}

private class CorruptingRawBlockDevice(
    private val delegate: RawBlockDevice,
    private val targetOffset: Long,
) : RawBlockDevice by delegate {
    private var corrupted = false

    override fun write(
        offset: Long,
        source: ByteArray,
        sourceOffset: Int,
        length: Int,
    ) {
        delegate.write(offset, source, sourceOffset, length)
        if (!corrupted && targetOffset in offset until offset + length) {
            val byte = delegate.readBytes(targetOffset, 1)
            byte[0] = (byte[0].toInt() xor 0x01).toByte()
            delegate.write(targetOffset, byte)
            corrupted = true
        }
    }
}

// A FAT16 filesystem with /ventoy/version, so updates exercise real version detection.
private fun syntheticDiskImage(version: String?): ByteArray {
    val disk = ByteArray(32 * 1024 * 1024)
    disk[0] = 0xEB.toByte()
    disk.writeUInt16Le(11, 512)
    disk[13] = 4
    disk.writeUInt16Le(14, 1)
    disk[16] = 2
    disk.writeUInt16Le(17, 512)
    disk[21] = 0xF8.toByte()
    disk.writeUInt16Le(22, 128)
    disk.writeUInt32Le(32, 65536)
    disk[510] = 0x55
    disk[511] = 0xAA.toByte()
    for (fatSector in listOf(1, 129)) {
        disk.writeUInt16Le(fatSector * 512, 0xFFF8)
        for (cluster in 1..3) disk.writeUInt16Le(fatSector * 512 + cluster * 2, 0xFFFF)
    }
    val root = 257 * 512
    "VENTOY     ".encodeToByteArray().copyInto(disk, root)
    disk[root + 11] = 0x10
    disk.writeUInt16Le(root + 26, 2)
    if (version == null) return disk
    val directory = 289 * 512
    "VERSION    ".encodeToByteArray().copyInto(disk, directory)
    disk[directory + 11] = 0x20
    disk.writeUInt16Le(directory + 26, 3)
    val versionBytes = version.encodeToByteArray()
    disk.writeUInt32Le(directory + 28, versionBytes.size.toLong())
    versionBytes.copyInto(disk, 293 * 512)
    return disk
}

private fun renameGptPartitions(table: ByteArray) {
    table.fill(0, 56, 128)
    "بيانات".toByteArray(Charsets.UTF_16LE).copyInto(table, 56)
    table.fill(0, 128 + 56, 256)
}

private fun rewriteGptTables(device: RawBlockDevice, edit: (ByteArray) -> Unit) {
    for (headerSector in listOf(1L, device.sizeBytes / 512 - 1)) {
        val header = device.readBytes(headerSector * 512, 512)
        val tableOffset = header.readUInt64Le(72) * 512
        val table = device.readBytes(tableOffset, 32 * 512)
        edit(table)
        device.write(tableOffset, table)
        val tableCrc = CRC32().run {
            update(table)
            value
        }
        header.writeUInt32Le(88, tableCrc)
        header.writeUInt32Le(16, 0)
        val headerCrc = CRC32().run {
            update(header, 0, header.readUInt32Le(12).toInt())
            value
        }
        header.writeUInt32Le(16, headerCrc)
        device.write(headerSector * 512, header)
    }
}

private class ReadFailureDevice(
    private val delegate: RawBlockDevice,
    private val unreadable: LongRange,
    private val failure: Exception,
) : RawBlockDevice by delegate {
    override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
        if (offset <= unreadable.last && offset + length > unreadable.first) throw failure
        delegate.read(offset, destination, destinationOffset, length)
    }
}

private class OperationOrderDevice(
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

private class WriteTrackingDevice(
    private val delegate: RawBlockDevice,
    private val interruptAfterWritingOffset: Long? = null,
) : RawBlockDevice by delegate {
    val writes = mutableListOf<LongRange>()

    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        val range = offset until offset + length
        writes += range
        delegate.write(offset, source, sourceOffset, length)
        if (interruptAfterWritingOffset != null && interruptAfterWritingOffset in range) {
            throw IOException("Disconnected after core write")
        }
    }
}

private class FailingWriteRawBlockDevice(
    private val delegate: RawBlockDevice,
    private val failingOffset: Long,
) : RawBlockDevice by delegate {
    override fun write(
        offset: Long,
        source: ByteArray,
        sourceOffset: Int,
        length: Int,
    ) {
        if (failingOffset in offset until offset + length) {
            throw IOException("Injected GPT repair failure")
        }
        delegate.write(offset, source, sourceOffset, length)
    }
}

private fun rootEntryOffset(device: RawBlockDevice, plan: VentoyInstallPlan): Long {
    val bootSector = device.readBytes(plan.partition1StartSector * 512, 512)
    val clusterHeapOffset = bootSector.readUInt32Le(88)
    val rootCluster = bootSector.readUInt32Le(96)
    val clusterSize = 1 shl ((bootSector[108].toInt() and 0xff) + (bootSector[109].toInt() and 0xff))
    return clusterHeapOffset * 512 + (rootCluster - 2) * clusterSize
}
