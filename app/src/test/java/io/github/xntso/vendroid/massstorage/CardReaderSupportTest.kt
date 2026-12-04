package io.github.xntso.vendroid.massstorage

import android.content.Context
import android.os.Parcel
import androidx.test.core.app.ApplicationProvider
import io.github.xntso.vendroid.Intents
import io.github.xntso.vendroid.MemoryBufferBlockDeviceDriver
import io.github.xntso.vendroid.VENTOY_INSTALL_URI
import io.github.xntso.vendroid.VendroidApplication
import io.github.xntso.vendroid.VentoyJobOptions
import io.github.xntso.vendroid.service.selectBlockDeviceForJob
import io.github.xntso.vendroid.ui.ConfirmOperationActivityViewModel
import io.github.xntso.vendroid.ui.VentoyDriveState
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.NoMediaInsertedException
import io.github.xntso.vendroid.utils.exception.WriteProtectedException
import io.github.xntso.vendroid.ventoy.BlockDeviceRawBlockDevice
import io.github.xntso.vendroid.ventoy.VentoyLogicalUnit
import io.github.xntso.vendroid.ventoy.VentoyMediaIdentity
import io.github.xntso.vendroid.ventoy.VentoyPartitionStyle
import me.jahnen.libaums.core.driver.BlockDeviceDriver
import me.jahnen.libaums.core.driver.scsi.commands.sense.DataProtect
import me.jahnen.libaums.core.driver.scsi.commands.sense.MediaNotInserted
import me.jahnen.libaums.core.driver.scsi.commands.sense.NotReady
import me.jahnen.libaums.core.driver.scsi.commands.sense.NotReadyTryAgain
import me.jahnen.libaums.core.driver.scsi.commands.sense.ScsiRequestSenseResponse
import me.jahnen.libaums.core.driver.scsi.commands.sense.UnitAttention
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNotEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertSame
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.extension.ExtendWith
import org.robolectric.annotation.Config
import tech.apter.junit.jupiter.robolectric.RobolectricExtension
import java.io.IOException
import java.nio.ByteBuffer

@ExtendWith(RobolectricExtension::class)
@Config(application = VendroidApplication::class, sdk = [35])
class CardReaderSupportTest {
    @Test
    fun `parseMaxLun reads unsigned values up to 15 and falls back to 0 on stall or overflow`() {
        assertEquals(0, parseMaxLun(1, 0))
        assertEquals(1, parseMaxLun(1, 1))
        assertEquals(3, parseMaxLun(1, 3))
        assertEquals(15, parseMaxLun(1, 15))
        assertEquals(0, parseMaxLun(-1, 3))
        assertEquals(0, parseMaxLun(0, 3))
        assertEquals(0, parseMaxLun(1, 16))
        assertEquals(0, parseMaxLun(1, 0x80.toByte()))
        assertEquals(0, parseMaxLun(1, 0xFF.toByte()))
    }

    @Test
    fun `initializeMassStorageLuns skips empty unready and non-disk LUNs without aborting reader`() {
        val readyLun1 = MemoryBufferBlockDeviceDriver(1024 * 1024, 512)
        val readyLun3 = MemoryBufferBlockDeviceDriver(2 * 1024 * 1024, 512)

        val result = initializeMassStorageLuns(maxLun = 4) { lun ->
            when (lun) {
                0 -> FailingInitDriver(MediaNotInserted(sense(0x02, 0x3A, 0x00)))
                1 -> readyLun1
                2 -> FailingInitDriver(UnsupportedLunDeviceException(0, 0x05))
                3 -> readyLun3
                4 -> FailingInitDriver(IOException("retries exhausted", NotReadyTryAgain(sense(0x02, 0x04, 0x01))))
                else -> error("Unexpected LUN $lun")
            }
        }

        assertEquals(listOf(1, 3), result.keys.toList())
        assertSame(readyLun1, result[1])
        assertSame(readyLun3, result[3])
    }

    @Test
    fun `initializeMassStorageLuns skips plain NotReady and propagates real transport failures`() {
        val empty = initializeMassStorageLuns(maxLun = 1) { lun ->
            if (lun == 0) FailingInitDriver(NotReady(sense(0x02, 0x04, 0x12)))
            else FailingInitDriver(MediaNotInserted(sense(0x02, 0x3A, 0x00)))
        }
        assertTrue(empty.isEmpty())

        assertThrows<IOException> {
            initializeMassStorageLuns(maxLun = 0) {
                FailingInitDriver(IOException("USB bus reset failed"))
            }
        }
    }

    @Test
    fun `raw block device maps DataProtect UnitAttention and MediaNotInserted to user-facing exceptions`() {
        val dataProtectDevice = BlockDeviceRawBlockDevice(
            FailingWriteDriver(DataProtect(sense(0x07, 0x27, 0x00))),
        )
        assertThrows<WriteProtectedException> {
            dataProtectDevice.write(0, ByteArray(512))
        }

        val swappedDevice = BlockDeviceRawBlockDevice(
            FailingWriteDriver(UnitAttention(sense(0x06, 0x28, 0x00))),
        )
        assertThrows<MediaChangedException> {
            swappedDevice.write(0, ByteArray(512))
        }

        val removedDevice = BlockDeviceRawBlockDevice(
            FailingWriteDriver(MediaNotInserted(sense(0x02, 0x3A, 0x00))),
        )
        assertThrows<NoMediaInsertedException> {
            removedDevice.write(0, ByteArray(512))
        }
    }

    @Test
    fun `media identity detects card swap by size header tail or LUN before any write`() {
        val cardA = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x11 })
            write(sizeBytes - 512, ByteArray(512) { 0x22 })
        }
        val identity = VentoyMediaIdentity.capture(cardA, lun = 1)

        // Same card on same LUN passes.
        identity.verifyMatches(cardA, actualLun = 1)

        // Different LUN fails.
        assertThrows<MediaChangedException> { identity.verifyMatches(cardA, actualLun = 0) }

        // Different capacity fails.
        val differentSize = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(2 * 1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x11 })
            write(sizeBytes - 512, ByteArray(512) { 0x22 })
        }
        assertThrows<MediaChangedException> { identity.verifyMatches(differentSize, actualLun = 1) }

        // Same size, different MBR/GPT header fails.
        val differentHead = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x33 })
            write(sizeBytes - 512, ByteArray(512) { 0x22 })
        }
        assertThrows<MediaChangedException> { identity.verifyMatches(differentHead, actualLun = 1) }

        // Same size and head, different last sector (backup GPT) fails.
        val differentTail = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x11 })
            write(sizeBytes - 512, ByteArray(512) { 0x44 })
        }
        assertThrows<MediaChangedException> { identity.verifyMatches(differentTail, actualLun = 1) }
    }

    @Test
    fun `media identity tolerates an unreadable GPT header sector so degraded GPT repair still scans`() {
        val backing = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x11 })
            write(512, ByteArray(512) { 0x22 })
            write(sizeBytes - 512, ByteArray(512) { 0x33 })
        }
        val unreadablePrimaryGpt = object : io.github.xntso.vendroid.ventoy.RawBlockDevice by backing {
            override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
                if (offset == 512L) throw IOException("Primary GPT sector unreadable")
                backing.read(offset, destination, destinationOffset, length)
            }
        }

        val identity = VentoyMediaIdentity.capture(unreadablePrimaryGpt, lun = 0)
        assertNull(identity.gptHeaderSha256)
        identity.verifyMatches(unreadablePrimaryGpt, actualLun = 0)

        // Swapping in a different card still fails via the readable sectors.
        val differentCard = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x99.toByte() })
            write(sizeBytes - 512, ByteArray(512) { 0x33 })
        }
        assertThrows<MediaChangedException> { identity.verifyMatches(differentCard, actualLun = 0) }
    }

    @Test
    fun `retry after zeroing accepts the zeroed same-size card while rejecting a different populated card`() {
        val original = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x11 })
            write(512, ByteArray(512) { 0x22 })
            write(sizeBytes - 512, ByteArray(512) { 0x33 })
        }
        val retryIdentity = VentoyMediaIdentity.capture(original, lun = 0).copy(allowZeroedOnRetry = true)

        // Same drive after zeroInstallAreas wiped head and tail passes reconnect retry.
        val zeroedSameDrive = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512))
        retryIdentity.verifyMatches(zeroedSameDrive, actualLun = 0)

        // Swapping in a different populated card of the same size is still blocked.
        val differentCard = BlockDeviceRawBlockDevice(MemoryBufferBlockDeviceDriver(1024 * 1024, 512)).apply {
            write(0, ByteArray(512) { 0x77 })
        }
        assertThrows<MediaChangedException> { retryIdentity.verifyMatches(differentCard, actualLun = 0) }
    }

    @Test
    fun `selectBlockDeviceForJob honors non-zero targetLun and classifies missing slots`() {
        val lun1 = MemoryBufferBlockDeviceDriver(1024 * 1024, 512)
        val lun2 = MemoryBufferBlockDeviceDriver(2 * 1024 * 1024, 512)
        val identity = VentoyMediaIdentity.capture(BlockDeviceRawBlockDevice(lun1), lun = 1)

        val (selectedLun, driver) = selectBlockDeviceForJob(
            mapOf(1 to lun1, 2 to lun2),
            VentoyJobOptions(targetLun = 1, expectedMediaIdentity = identity),
        )
        assertEquals(1, selectedLun)
        assertSame(lun1, driver)

        assertThrows<NoMediaInsertedException> {
            selectBlockDeviceForJob(emptyMap(), VentoyJobOptions(targetLun = 0))
        }
        assertThrows<MediaChangedException> {
            selectBlockDeviceForJob(
                mapOf(2 to lun2),
                VentoyJobOptions(targetLun = 1, expectedMediaIdentity = identity),
            )
        }
    }

    @Test
    fun `viewModel preserves selected LUN and media identity across options edits and rescans on slot change`() {
        val viewModel = ConfirmOperationActivityViewModel()
        val device = UsbMassStorageDeviceDescriptor(previewUsbDevice = PreviewUsbDevice("Card Reader", "1234:5678"))
        viewModel.init(VENTOY_INSTALL_URI, device, Intents.OPERATION_VENTOY_INSTALL)
        viewModel.setPermission(true)

        val luns = listOf(
            VentoyLogicalUnit(lun = 1, sizeBytes = 16L * 1024 * 1024 * 1024, blockSize = 512),
            VentoyLogicalUnit(lun = 2, sizeBytes = 32L * 1024 * 1024 * 1024, blockSize = 512),
        )
        val identity = VentoyMediaIdentity(
            lun = 1,
            sizeBytes = luns[0].sizeBytes,
            blockSize = 512,
            headSha256 = "a".repeat(64),
            gptHeaderSha256 = "b".repeat(64),
            tailSha256 = "c".repeat(64),
        )

        viewModel.setVentoyScanResult(
            diskInfo = null,
            hasAnyPartition = false,
            diskSizeBytes = luns[0].sizeBytes,
            bundledVersion = "1.1.18",
            supportsGpt = true,
            selectedLun = 1,
            availableLuns = luns,
            mediaIdentity = identity,
        )

        assertEquals(1, viewModel.state.value.selectedLun)
        assertEquals(1, viewModel.state.value.ventoyOptions.targetLun)
        assertEquals(identity, viewModel.state.value.ventoyOptions.expectedMediaIdentity)

        // Editing options keeps targetLun and expectedMediaIdentity intact.
        viewModel.setVentoyOptions(
            VentoyJobOptions(label = "MyCard", partitionStyle = VentoyPartitionStyle.Gpt),
        )
        assertEquals("MyCard", viewModel.state.value.ventoyOptions.label)
        assertEquals(1, viewModel.state.value.ventoyOptions.targetLun)
        assertEquals(identity, viewModel.state.value.ventoyOptions.expectedMediaIdentity)

        // Switching to slot 2 clears the old identity and requests a fresh scan of LUN 2.
        val previousGeneration = viewModel.state.value.ventoyScanGeneration
        viewModel.selectVentoyLun(2)
        assertEquals(2, viewModel.state.value.selectedLun)
        assertEquals(2, viewModel.state.value.ventoyOptions.targetLun)
        assertNull(viewModel.state.value.ventoyOptions.expectedMediaIdentity)
        assertEquals(VentoyDriveState.AwaitingPermission, viewModel.state.value.ventoyDriveState)
        assertNotEquals(previousGeneration, viewModel.state.value.ventoyScanGeneration)
        assertEquals(2, viewModel.state.value.ventoyScanRequest?.preferredLun)
    }

    @Test
    fun `card reader exceptions parcel cleanly and expose localized UI messages`() {
        val context: Context = ApplicationProvider.getApplicationContext()
        val exceptions = listOf(
            WriteProtectedException(),
            MediaChangedException(),
            NoMediaInsertedException(),
        )
        for (exception in exceptions) {
            assertTrue(exception.getUiMessage(context).isNotBlank())
            val parcel = Parcel.obtain()
            try {
                parcel.writeParcelable(exception, 0)
                parcel.setDataPosition(0)
                @Suppress("DEPRECATION")
                val restored = parcel.readParcelable<io.github.xntso.vendroid.utils.exception.base.VendroidException>(
                    exception::class.java.classLoader,
                )
                assertEquals(exception::class.java, restored?.javaClass)
            } finally {
                parcel.recycle()
            }
        }
    }

    private fun sense(key: Int, asc: Int, ascq: Int): ScsiRequestSenseResponse {
        val bytes = ByteArray(18)
        bytes[0] = 0x70
        bytes[2] = key.toByte()
        bytes[7] = 10
        bytes[12] = asc.toByte()
        bytes[13] = ascq.toByte()
        return ScsiRequestSenseResponse.read(ByteBuffer.wrap(bytes))
    }

    private class FailingInitDriver(private val failure: Exception) : BlockDeviceDriver {
        override val blockSize: Int = 512
        override val blocks: Long = 0
        override fun init() = throw failure
        override fun read(deviceOffset: Long, buffer: ByteBuffer) = Unit
        override fun write(deviceOffset: Long, buffer: ByteBuffer) = Unit
    }

    private class FailingWriteDriver(private val failure: IOException) : BlockDeviceDriver {
        override val blockSize: Int = 512
        override val blocks: Long = 64
        override fun init() = Unit
        override fun read(deviceOffset: Long, buffer: ByteBuffer) = Unit
        override fun write(deviceOffset: Long, buffer: ByteBuffer) = throw failure
    }
}
