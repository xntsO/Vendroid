package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.MemoryBufferBlockDeviceDriver
import io.github.xntso.vendroid.utils.exception.VentoyVerificationFailedException
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotNull
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.io.TempDir
import org.tukaani.xz.LZMA2Options
import org.tukaani.xz.XZOutputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.security.MessageDigest

class VentoySecureBootTest {
    private val grubX64RealBytes = ByteArray(5120) { ((it * 13 + 7) and 0xff).toByte() }
    private val shimX64Bytes = ByteArray(4096) { ((it * 3 + 1) and 0xff).toByte() }
    private val grubX64Bytes = ByteArray(3072) { ((it * 5 + 2) and 0xff).toByte() }
    private val mokManagerBytes = ByteArray(2560) { ((it * 7 + 3) and 0xff).toByte() }
    private val mmX64Bytes = ByteArray(2560) { ((it * 11 + 4) and 0xff).toByte() }
    private val mokCertBytes = ByteArray(1024) { ((it * 17 + 5) and 0xff).toByte() }
    private val grubIa32RealBytes = ByteArray(4608) { ((it * 19 + 6) and 0xff).toByte() }
    private val shimIa32Bytes = ByteArray(3072) { ((it * 23 + 8) and 0xff).toByte() }
    private val grubIa32Bytes = ByteArray(2560) { ((it * 29 + 9) and 0xff).toByte() }
    private val mmIa32Bytes = ByteArray(2048) { ((it * 31 + 10) and 0xff).toByte() }

    @Test
    fun `Fat16Reader resolves VFAT long file names and skips deleted or bad-checksum entries`() {
        val image = buildSecureBootVtoyEfi(version = "1.1.18")
        val device = rawDeviceFrom(image)
        val fat = Fat16Reader(device, 0L)

        assertTrue(fat.fileExists("/EFI/BOOT/grubx64_real.efi"))
        assertTrue(fat.fileExists("/efi/boot/GRUBX64_REAL.EFI"))
        assertTrue(fat.fileExists("/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"))
        assertArrayEquals(grubX64RealBytes, fat.readFile("/EFI/BOOT/grubx64_real.efi"))
        assertArrayEquals(mokCertBytes, fat.readFile("/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"))
        assertArrayEquals(grubIa32RealBytes, fat.readFile("/EFI/BOOT/grubia32_real.efi"))
        assertEquals("1.1.18", fat.readText("/ventoy/version"))

        // Corrupt the LFN checksum on ENROLL_THIS_KEY_IN_MOKMANAGER.cer: LFN must be ignored.
        val rootDir = fat.loadDirectory("/")!!
        val certEntry = rootDir.entries.first { it.matches("ENROLL_THIS_KEY_IN_MOKMANAGER.cer") }
        for (lfnOffset in certEntry.lfnOffsets) {
            rootDir.rawBytes[lfnOffset + 13] = (rootDir.rawBytes[lfnOffset + 13].toInt() xor 0xFF).toByte()
        }
        fat.writeDirectory(rootDir)

        val reread = Fat16Reader(device, 0L)
        assertFalse(reread.fileExists("/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"))
        assertTrue(reread.fileExists("/ENROLL~1.CER"))
    }

    @Test
    fun `disable replaces BOOTX64 and BOOTIA32 with real GRUB, removes Secure Boot files, and syncs both FATs`() {
        val image = buildSecureBootVtoyEfi(version = "1.1.18")
        val device = rawDeviceFrom(image)

        assertEquals(true, VentoySecureBoot.isEnabled(device, 0L))

        VentoySecureBoot.disable(device, 0L)

        assertEquals(false, VentoySecureBoot.isEnabled(device, 0L))
        val fat = Fat16Reader(device, 0L)
        assertArrayEquals(grubX64RealBytes, fat.readFile("/EFI/BOOT/BOOTX64.EFI"))
        assertArrayEquals(grubIa32RealBytes, fat.readFile("/EFI/BOOT/BOOTIA32.EFI"))
        assertEquals("1.1.18", fat.readText("/ventoy/version"))

        for (removed in listOf(
            "/EFI/BOOT/grubx64_real.efi",
            "/EFI/BOOT/grubx64.efi",
            "/EFI/BOOT/MokManager.efi",
            "/EFI/BOOT/mmx64.efi",
            "/ENROLL_THIS_KEY_IN_MOKMANAGER.cer",
            "/EFI/BOOT/grubia32_real.efi",
            "/EFI/BOOT/grubia32.efi",
            "/EFI/BOOT/mmia32.efi",
        )) {
            assertFalse(fat.fileExists(removed), "Expected $removed to be removed")
        }

        // Verify no live LFN entries remain in /EFI/BOOT or root for deleted/renamed files.
        val efiBootDir = fat.loadDirectory("/EFI/BOOT")!!
        assertEquals(0, countLiveLfnEntries(efiBootDir.rawBytes))
        val rootDir = fat.loadDirectory("/")!!
        assertEquals(0, countLiveLfnEntries(rootDir.rawBytes))

        // Verify FAT1 and FAT2 are identical and deleted clusters were freed.
        val fatSizeBytes = fat.fatSizeSectors * fat.bytesPerSector
        val fat1 = device.readBytes(fat.firstFatSector.toLong() * 512, fatSizeBytes)
        val fat2 = device.readBytes((fat.firstFatSector + fat.fatSizeSectors).toLong() * 512, fatSizeBytes)
        assertArrayEquals(fat1, fat2)

        // Calling disable again on an already-disabled VTOYEFI is a clean no-op.
        VentoySecureBoot.disable(device, 0L)
        assertArrayEquals(grubX64RealBytes, Fat16Reader(device, 0L).readFile("/EFI/BOOT/BOOTX64.EFI"))
    }

    @Test
    fun `disable fails cleanly when VTOYEFI has no EFI boot files`() {
        val builder = Fat16TestBuilder()
        builder.addRootFile("README.TXT", "README  TXT", "hello".encodeToByteArray())
        val device = rawDeviceFrom(builder.build())

        assertNull(VentoySecureBoot.isEnabled(device, 0L))
        assertThrows<IllegalStateException> { VentoySecureBoot.disable(device, 0L) }
    }

    @Test
    fun `install supports Secure Boot off with both staged scratchDir and streaming fallback`(@TempDir tempDir: File) {
        val payload = syntheticSecureBootPayload("1.1.18")
        for (style in VentoyPartitionStyle.entries) {
            for (scratch in listOf<File?>(tempDir, null)) {
                val device = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))
                val installer = VentoyInstaller(payload, scratchDir = scratch)

                val plan = installer.install(
                    device = device,
                    options = VentoyInstallOptions(
                        forceInstall = true,
                        partitionStyle = style,
                        secureBoot = false,
                    ),
                )

                val info = VentoyDiskScanner().scan(device)
                assertNotNull(info, "style=$style scratch=${scratch != null}")
                assertEquals(false, info!!.secureBootEnabled, "style=$style scratch=${scratch != null}")
                assertEquals("1.1.18", info.installedVersion)

                val fat = Fat16Reader(device, plan.partition2StartSector)
                assertArrayEquals(grubX64RealBytes, fat.readFile("/EFI/BOOT/BOOTX64.EFI"))
                assertFalse(fat.fileExists("/EFI/BOOT/grubx64_real.efi"))
                assertFalse(fat.fileExists("/ENROLL_THIS_KEY_IN_MOKMANAGER.cer"))
            }
        }
    }

    @Test
    fun `streaming fallback still catches BOOTX64 payload corruption when Secure Boot is off`() {
        val payload = syntheticSecureBootPayload("1.1.18")
        val plan = VentoyDiskLayout.plan(
            diskSizeBytes = DISK_BYTES,
            blockSize = 512,
            payloadVersion = payload.version,
            partitionStyle = VentoyPartitionStyle.Gpt,
        )
        val backing = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))
        val corruptingDevice = object : RawBlockDevice {
            override val sizeBytes: Long get() = backing.sizeBytes
            override val blockSize: Int get() = backing.blockSize

            override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
                backing.read(offset, destination, destinationOffset, length)
            }

            override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
                backing.write(offset, source, sourceOffset, length)
            }

            override fun flush() {
                backing.flush()
                // Flip one bit inside the promoted BOOTX64.EFI payload right before verification.
                val fat = Fat16Reader(backing, plan.partition2StartSector)
                val bootX64 = fat.findEntry("/EFI/BOOT/BOOTX64.EFI")!!
                val bootX64Offset = (
                    plan.partition2StartSector +
                        fat.firstDataSector +
                        (bootX64.firstCluster - 2L) * fat.sectorsPerCluster
                    ) * fat.bytesPerSector
                val byte = backing.readBytes(bootX64Offset + 64, 1)
                byte[0] = (byte[0].toInt() xor 0x01).toByte()
                backing.write(bootX64Offset + 64, byte)
            }
        }

        val installer = VentoyInstaller(payload, scratchDir = null)
        assertThrows<VentoyVerificationFailedException> {
            installer.install(
                device = corruptingDevice,
                options = VentoyInstallOptions(
                    forceInstall = true,
                    partitionStyle = VentoyPartitionStyle.Gpt,
                    secureBoot = false,
                ),
            )
        }
    }

    @Test
    fun `upgrade preserves both disabled and enabled Secure Boot states across versions`(@TempDir tempDir: File) {
        val oldPayload = syntheticSecureBootPayload("1.1.15")
        val newPayload = syntheticSecureBootPayload("1.1.18")

        for (style in VentoyPartitionStyle.entries) {
            for (initialSecureBoot in listOf(false, true)) {
                val device = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))
                VentoyInstaller(oldPayload, scratchDir = tempDir).install(
                    device = device,
                    options = VentoyInstallOptions(
                        forceInstall = true,
                        partitionStyle = style,
                        secureBoot = initialSecureBoot,
                    ),
                )
                assertEquals(initialSecureBoot, VentoyDiskScanner().scan(device)!!.secureBootEnabled)

                val upgraded = VentoyInstaller(newPayload, scratchDir = tempDir).upgrade(device)

                assertEquals("1.1.18", upgraded.installedVersion, "$style initial=$initialSecureBoot")
                assertEquals(
                    initialSecureBoot,
                    upgraded.secureBootEnabled,
                    "$style initial=$initialSecureBoot",
                )
                val fat = Fat16Reader(device, upgraded.partition2StartSector)
                if (initialSecureBoot) {
                    assertArrayEquals(shimX64Bytes, fat.readFile("/EFI/BOOT/BOOTX64.EFI"))
                    assertTrue(fat.fileExists("/EFI/BOOT/grubx64_real.efi"))
                } else {
                    assertArrayEquals(grubX64RealBytes, fat.readFile("/EFI/BOOT/BOOTX64.EFI"))
                    assertFalse(fat.fileExists("/EFI/BOOT/grubx64_real.efi"))
                }
            }
        }
    }

    @Test
    fun `metadata-only GPT repair preserves disabled Secure Boot without touching VTOYEFI`(@TempDir tempDir: File) {
        val newerPayload = syntheticSecureBootPayload("1.1.99")
        val bundledPayload = syntheticSecureBootPayload("1.1.18")
        val device = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))

        VentoyInstaller(newerPayload, scratchDir = tempDir).install(
            device = device,
            options = VentoyInstallOptions(
                forceInstall = true,
                partitionStyle = VentoyPartitionStyle.Gpt,
                secureBoot = false,
            ),
        )
        // Corrupt the primary GPT header so metadata-only repair is needed.
        device.writeZeros(512, 512)
        val degraded = VentoyDiskScanner().scan(device)!!
        assertTrue(degraded.needsRepair)
        assertEquals(false, degraded.secureBootEnabled)

        val repaired = VentoyInstaller(bundledPayload, scratchDir = tempDir).upgrade(device)

        assertFalse(repaired.needsRepair)
        assertEquals("1.1.99", repaired.installedVersion)
        assertEquals(false, repaired.secureBootEnabled)
    }

    @Test
    fun `explicit upgrade override can switch Secure Boot on or off`(@TempDir tempDir: File) {
        val payload = syntheticSecureBootPayload("1.1.18")
        val device = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))

        VentoyInstaller(payload, scratchDir = tempDir).install(
            device = device,
            options = VentoyInstallOptions(forceInstall = true, secureBoot = true),
        )
        assertEquals(true, VentoyDiskScanner().scan(device)!!.secureBootEnabled)

        val disabled = VentoyInstaller(payload, scratchDir = tempDir).upgrade(device, secureBoot = false)
        assertEquals(false, disabled.secureBootEnabled)

        val reenabled = VentoyInstaller(payload, scratchDir = tempDir).upgrade(device, secureBoot = true)
        assertEquals(true, reenabled.secureBootEnabled)
    }

    @Test
    fun `scanner preserves installed version when EFI directory chain is damaged`(@TempDir tempDir: File) {
        val payload = syntheticSecureBootPayload("1.1.18")
        val device = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(DISK_BYTES, 512))
        val plan = VentoyInstaller(payload, scratchDir = tempDir).install(
            device = device,
            options = VentoyInstallOptions(forceInstall = true, secureBoot = true),
        )

        // Corrupt the /EFI directory's firstCluster pointer in the root directory so reading /EFI throws.
        val fat = Fat16Reader(device, plan.partition2StartSector)
        val rootDir = fat.loadDirectory("/")!!
        val efiEntry = rootDir.entries.first { it.isDirectory && it.matches("EFI") }
        rootDir.rawBytes.writeUInt16Le(efiEntry.entryOffset + 26, 0xFF00)
        fat.writeDirectory(rootDir)

        val scanned = VentoyDiskScanner().scan(device)
        assertNotNull(scanned)
        assertEquals("1.1.18", scanned!!.installedVersion)
        assertNull(scanned.secureBootEnabled)

        // Because the version is preserved, Repair/upgrade can still restore VTOYEFI.
        val repaired = VentoyInstaller(payload, scratchDir = tempDir).upgrade(device)
        assertEquals("1.1.18", repaired.installedVersion)
        assertEquals(true, repaired.secureBootEnabled)
    }

    private fun buildSecureBootVtoyEfi(version: String): ByteArray {
        val builder = Fat16TestBuilder()
        builder.addRootFile(
            longName = "ENROLL_THIS_KEY_IN_MOKMANAGER.cer",
            shortName11 = "ENROLL~1CER",
            content = mokCertBytes,
        )
        builder.addSubdirFile("VENTOY", "VENTOY     ", "version", "VERSION    ", version.encodeToByteArray())
        builder.addEfiBootFiles(
            listOf(
                TestFatFile("BOOTX64.EFI", "BOOTX64 EFI", shimX64Bytes, useLfn = false),
                TestFatFile("grubx64.efi", "GRUBX64 EFI", grubX64Bytes, useLfn = false),
                TestFatFile("grubx64_real.efi", "GRUBX6~1EFI", grubX64RealBytes, useLfn = true),
                TestFatFile("MokManager.efi", "MOKMAN~1EFI", mokManagerBytes, useLfn = true),
                TestFatFile("mmx64.efi", "MMX64   EFI", mmX64Bytes, useLfn = false),
                TestFatFile("BOOTIA32.EFI", "BOOTIA32EFI", shimIa32Bytes, useLfn = false),
                TestFatFile("grubia32.efi", "GRUBIA32EFI", grubIa32Bytes, useLfn = false),
                TestFatFile("grubia32_real.efi", "GRUBIA~1EFI", grubIa32RealBytes, useLfn = true),
                TestFatFile("mmia32.efi", "MMIA32  EFI", mmIa32Bytes, useLfn = false),
            ),
        )
        return builder.build()
    }

    private fun syntheticSecureBootPayload(version: String): VentoyPayload {
        val boot = ByteArray(512).apply {
            this[510] = 0x55
            this[511] = 0xAA.toByte()
        }
        val coreRaw = ByteArray(2047 * 512) { ((it * 7) and 0xff).toByte() }
        val coreXz = xzCompress(coreRaw)
        val diskRaw = buildSecureBootVtoyEfi(version)
        val diskXz = xzCompress(diskRaw)
        val versionBytes = "$version\n".encodeToByteArray()

        val files = mapOf(
            "boot/boot.img" to boot,
            "boot/core.img.xz" to coreXz,
            "ventoy/ventoy.disk.img.xz" to diskXz,
            "ventoy/version" to versionBytes,
        )
        val manifestFiles = files.mapValues { (path, bytes) ->
            VentoyPayloadFile(path, bytes.size.toLong(), sha256Hex(bytes))
        }
        return VentoyPayload(VentoyPayloadManifest(version, manifestFiles)) { path ->
            ByteArrayInputStream(files.getValue(path))
        }
    }

    private fun countLiveLfnEntries(dirBytes: ByteArray): Int {
        var count = 0
        var offset = 0
        while (offset + 32 <= dirBytes.size) {
            val first = dirBytes[offset].toInt() and 0xff
            if (first == 0x00) break
            if (first != 0xE5 && (dirBytes[offset + 11].toInt() and 0xff) == 0x0F) {
                count++
            }
            offset += 32
        }
        return count
    }

    private fun rawDeviceFrom(bytes: ByteArray): RawBlockDevice {
        val driver = MemoryBufferBlockDeviceDriver(bytes.size.toLong(), 512)
        val device = BlockDeviceRawBlockDevice(driver)
        device.write(0, bytes)
        return device
    }

    private fun xzCompress(data: ByteArray): ByteArray {
        val output = ByteArrayOutputStream()
        XZOutputStream(output, LZMA2Options(1)).use { it.write(data) }
        return output.toByteArray()
    }

    private fun sha256Hex(data: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(data).joinToString("") { "%02x".format(it) }

    private data class TestFatFile(
        val name: String,
        val shortName11: String,
        val content: ByteArray,
        val useLfn: Boolean,
    )

    private class Fat16TestBuilder {
        private val bytesPerSector = 512
        private val sectorsPerCluster = 4
        private val clusterBytes = sectorsPerCluster * bytesPerSector
        private val reservedSectors = 1
        private val fatCount = 2
        private val fatSizeSectors = 128
        private val rootEntryCount = 512
        private val rootDirSectors = (rootEntryCount * 32) / bytesPerSector
        private val firstRootSector = reservedSectors + fatCount * fatSizeSectors
        private val firstDataSector = firstRootSector + rootDirSectors
        private val disk = ByteArray(32 * 1024 * 1024)
        private var nextCluster = 2
        private var rootOffset = firstRootSector * bytesPerSector

        init {
            disk[0] = 0xEB.toByte()
            disk.writeUInt16Le(11, bytesPerSector)
            disk[13] = sectorsPerCluster.toByte()
            disk.writeUInt16Le(14, reservedSectors)
            disk[16] = fatCount.toByte()
            disk.writeUInt16Le(17, rootEntryCount)
            disk[21] = 0xF8.toByte()
            disk.writeUInt16Le(22, fatSizeSectors)
            disk.writeUInt32Le(32, (disk.size / bytesPerSector).toLong())
            disk[510] = 0x55
            disk[511] = 0xAA.toByte()
            writeFatEntry(0, 0xFFF8)
            writeFatEntry(1, 0xFFFF)
        }

        fun addRootFile(longName: String, shortName11: String, content: ByteArray) {
            val cluster = allocateAndWrite(content)
            val useLfn = longName.length > 12 || longName.contains('_')
            rootOffset = writeEntry(disk, rootOffset, longName, shortName11, 0x20, cluster, content.size, useLfn)
        }

        fun addSubdirFile(
            dirName: String,
            dirShort11: String,
            fileName: String,
            fileShort11: String,
            content: ByteArray,
        ) {
            val dirCluster = allocateClusters(1).first()
            rootOffset = writeEntry(disk, rootOffset, dirName, dirShort11, 0x10, dirCluster, 0, useLfn = false)
            val fileCluster = allocateAndWrite(content)
            writeEntry(
                disk,
                clusterOffset(dirCluster),
                fileName,
                fileShort11,
                0x20,
                fileCluster,
                content.size,
                useLfn = false,
            )
        }

        fun addEfiBootFiles(files: List<TestFatFile>) {
            val efiCluster = allocateClusters(1).first()
            val bootCluster = allocateClusters(1).first()
            rootOffset = writeEntry(disk, rootOffset, "EFI", "EFI        ", 0x10, efiCluster, 0, useLfn = false)
            writeEntry(
                disk,
                clusterOffset(efiCluster),
                "BOOT",
                "BOOT       ",
                0x10,
                bootCluster,
                0,
                useLfn = false,
            )
            var cursor = clusterOffset(bootCluster)
            for (file in files) {
                val cluster = allocateAndWrite(file.content)
                cursor = writeEntry(
                    disk,
                    cursor,
                    file.name,
                    file.shortName11,
                    0x20,
                    cluster,
                    file.content.size,
                    file.useLfn,
                )
            }
        }

        fun build(): ByteArray = disk

        private fun allocateAndWrite(content: ByteArray): Int {
            if (content.isEmpty()) return 0
            val count = (content.size + clusterBytes - 1) / clusterBytes
            val clusters = allocateClusters(count)
            var written = 0
            for (cluster in clusters) {
                val len = minOf(clusterBytes, content.size - written)
                content.copyInto(disk, clusterOffset(cluster), written, written + len)
                written += len
            }
            return clusters.first()
        }

        private fun allocateClusters(count: Int): List<Int> {
            val clusters = (0 until count).map { nextCluster++ }
            clusters.forEachIndexed { idx, cluster ->
                val next = if (idx == clusters.lastIndex) 0xFFFF else clusters[idx + 1]
                writeFatEntry(cluster, next)
            }
            return clusters
        }

        private fun writeFatEntry(cluster: Int, value: Int) {
            for (fatIndex in 0 until fatCount) {
                val fatStart = (reservedSectors + fatIndex * fatSizeSectors) * bytesPerSector
                disk.writeUInt16Le(fatStart + cluster * 2, value)
            }
        }

        private fun clusterOffset(cluster: Int): Int =
            (firstDataSector + (cluster - 2) * sectorsPerCluster) * bytesPerSector

        private fun writeEntry(
            buffer: ByteArray,
            startOffset: Int,
            longName: String,
            shortName11: String,
            attributes: Int,
            firstCluster: Int,
            size: Int,
            useLfn: Boolean,
        ): Int {
            require(shortName11.length == 11)
            val shortBytes = shortName11.encodeToByteArray()
            var offset = startOffset
            if (useLfn) {
                val checksum = Fat16Reader.shortNameChecksum(shortBytes)
                val chunks = longName.chunked(13)
                for (index in chunks.lastIndex downTo 0) {
                    val ordinal = index + 1
                    val seq = if (index == chunks.lastIndex) ordinal or 0x40 else ordinal
                    buffer[offset] = seq.toByte()
                    buffer[offset + 11] = 0x0F
                    buffer[offset + 12] = 0
                    buffer[offset + 13] = checksum.toByte()
                    buffer.writeUInt16Le(offset + 26, 0)
                    val chunk = chunks[index]
                    val offsets = intArrayOf(1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30)
                    for (charIndex in offsets.indices) {
                        val code = when {
                            charIndex < chunk.length -> chunk[charIndex].code
                            charIndex == chunk.length -> 0x0000
                            else -> 0xFFFF
                        }
                        buffer.writeUInt16Le(offset + offsets[charIndex], code)
                    }
                    offset += 32
                }
            }
            shortBytes.copyInto(buffer, offset)
            buffer[offset + 11] = attributes.toByte()
            buffer.writeUInt16Le(offset + 26, firstCluster)
            buffer.writeUInt32Le(offset + 28, size.toLong())
            return offset + 32
        }
    }

    private companion object {
        const val DISK_BYTES = 40L * 1024L * 1024L
    }
}
