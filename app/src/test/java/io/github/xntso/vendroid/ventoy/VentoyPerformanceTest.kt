package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.MemoryBufferBlockDeviceDriver
import io.github.xntso.vendroid.utils.exception.VentoyVerificationFailedException
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.io.TempDir
import org.tukaani.xz.LZMA2Options
import org.tukaani.xz.XZOutputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.nio.file.Path
import java.security.MessageDigest

class VentoyPerformanceTest {
    @Test
    fun `stages decompressed payload once per install and cleans up scratch directory`(@TempDir tempDir: Path) {
        val scratch = tempDir.toFile()
        val openCounts = mutableMapOf<String, Int>()
        val payload = countingPayload("1.1.16", openCounts)
        val device = memoryDevice(40L * 1024 * 1024)

        VentoyInstaller(payload, scratchDir = scratch).install(
            device,
            VentoyInstallOptions(forceInstall = true),
        )

        // 1 open in payload.validate() + 1 open in prepareWritableImages(); write and verify reuse staged data.
        assertEquals(2, openCounts["boot/core.img.xz"])
        assertEquals(2, openCounts["ventoy/ventoy.disk.img.xz"])
        assertTrue(scratch.listFiles().orEmpty().isEmpty())
    }

    @Test
    fun `stages decompressed payload once per upgrade and cleans up scratch directory`(@TempDir tempDir: Path) {
        val scratch = tempDir.toFile()
        val device = memoryDevice(40L * 1024 * 1024)
        VentoyInstaller(countingPayload("1.1.15", mutableMapOf())).install(
            device,
            VentoyInstallOptions(forceInstall = true),
        )

        val openCounts = mutableMapOf<String, Int>()
        val upgraded = VentoyInstaller(countingPayload("1.1.16", openCounts), scratchDir = scratch)
            .upgrade(device)

        assertEquals("1.1.16", upgraded.installedVersion)
        assertEquals(2, openCounts["boot/core.img.xz"])
        assertEquals(2, openCounts["ventoy/ventoy.disk.img.xz"])
        assertTrue(scratch.listFiles().orEmpty().isEmpty())
    }

    @Test
    fun `cleans up staged temp file on verification failure and reports exact mismatch offset`(@TempDir tempDir: Path) {
        val scratch = tempDir.toFile()
        val payload = countingPayload("1.1.16", mutableMapOf())
        val backing = memoryDevice(40L * 1024 * 1024)
        val plan = VentoyDiskLayout.plan(backing.sizeBytes, backing.blockSize, "1.1.16")
        val corruptOffset = plan.partition2StartSector * 512 + 1_500_123L
        val corruptingDevice = object : RawBlockDevice by backing {
            override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
                backing.read(offset, destination, destinationOffset, length)
                if (corruptOffset in offset until offset + length) {
                    val idx = destinationOffset + (corruptOffset - offset).toInt()
                    destination[idx] = (destination[idx].toInt() xor 0xFF).toByte()
                }
            }
        }

        val error = assertThrows<VentoyVerificationFailedException> {
            VentoyInstaller(payload, scratchDir = scratch).install(
                corruptingDevice,
                VentoyInstallOptions(forceInstall = true),
            )
        }

        assertEquals(corruptOffset, error.deviceOffset)
        assertTrue(scratch.listFiles().orEmpty().isEmpty())
    }

    @Test
    fun `falls back to streaming when scratch directory is unwritable`(@TempDir tempDir: Path) {
        val blockingFile = File(tempDir.toFile(), "not-a-directory").apply { writeText("occupied") }
        val openCounts = mutableMapOf<String, Int>()
        val payload = countingPayload("1.1.16", openCounts)
        val device = memoryDevice(40L * 1024 * 1024)

        VentoyInstaller(payload, scratchDir = blockingFile).install(
            device,
            VentoyInstallOptions(forceInstall = true),
        )

        // core.img.xz is still decompressed once in memory; ventoy.disk.img.xz falls back cleanly.
        assertEquals(2, openCounts["boot/core.img.xz"])
        assertTrue((openCounts["ventoy/ventoy.disk.img.xz"] ?: 0) >= 3)
        assertEquals("1.1.16", VentoyDiskScanner().scan(device)?.installedVersion)
    }

    @Test
    fun `install flushes the device once after formatting and before verification`() {
        val backing = memoryDevice(40L * 1024 * 1024)
        var flushCalls = 0
        var writesAfterFlush = 0
        val tracking = object : RawBlockDevice by backing {
            override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
                if (flushCalls > 0) writesAfterFlush++
                backing.write(offset, source, sourceOffset, length)
            }

            override fun flush() {
                flushCalls++
                backing.flush()
            }
        }

        VentoyInstaller(countingPayload("1.1.16", mutableMapOf())).install(
            tracking,
            VentoyInstallOptions(forceInstall = true),
        )

        assertEquals(1, flushCalls)
        assertEquals(0, writesAfterFlush)
    }

    @Test
    fun `exFatFormatter flushes by default and skips flush when disabled`() {
        val backing = memoryDevice(40L * 1024 * 1024)
        var flushes = 0
        val tracking = object : RawBlockDevice by backing {
            override fun flush() {
                flushes++
                backing.flush()
            }
        }

        ExFatFormatter().format(tracking, partitionStartSector = 2048, partitionSectorCount = 16384)
        assertEquals(1, flushes)

        ExFatFormatter().format(tracking, partitionStartSector = 2048, partitionSectorCount = 16384, flush = false)
        assertEquals(1, flushes)
    }

    private fun countingPayload(version: String, openCounts: MutableMap<String, Int>): VentoyPayload {
        val core = ByteArray(1024 * 1024 - 512) { (it % 251).toByte() }
        val disk = syntheticDiskImage(version)
        val files = mapOf(
            "boot/boot.img" to ByteArray(512) { 0x42 },
            "boot/core.img.xz" to xz(core),
            "ventoy/ventoy.disk.img.xz" to xz(disk),
            "ventoy/version" to version.encodeToByteArray(),
        )
        val manifest = VentoyPayloadManifest(
            version = version,
            files = files.mapValues { (path, bytes) ->
                VentoyPayloadFile(
                    path = path,
                    size = bytes.size.toLong(),
                    sha256 = MessageDigest.getInstance("SHA-256").digest(bytes)
                        .joinToString("") { "%02x".format(it) },
                )
            },
        )
        return VentoyPayload(manifest) { path ->
            openCounts[path] = (openCounts[path] ?: 0) + 1
            ByteArrayInputStream(files.getValue(path))
        }
    }

    private fun xz(bytes: ByteArray): ByteArray {
        val output = ByteArrayOutputStream()
        XZOutputStream(output, LZMA2Options(1)).use { it.write(bytes) }
        return output.toByteArray()
    }

    private fun memoryDevice(size: Long): RawBlockDevice =
        BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(size, 512))

    private fun syntheticDiskImage(version: String): ByteArray {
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
        val directory = 289 * 512
        "VERSION    ".encodeToByteArray().copyInto(disk, directory)
        disk[directory + 11] = 0x20
        disk.writeUInt16Le(directory + 26, 3)
        val versionBytes = version.encodeToByteArray()
        disk.writeUInt32Le(directory + 28, versionBytes.size.toLong())
        versionBytes.copyInto(disk, 293 * 512)
        return disk
    }
}
