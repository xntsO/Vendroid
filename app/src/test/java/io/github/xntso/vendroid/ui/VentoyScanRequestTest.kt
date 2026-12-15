package io.github.xntso.vendroid.ui

import io.github.xntso.vendroid.Intents
import io.github.xntso.vendroid.VENTOY_INSTALL_URI
import io.github.xntso.vendroid.VendroidApplication
import io.github.xntso.vendroid.massstorage.PreviewUsbDevice
import io.github.xntso.vendroid.massstorage.UsbMassStorageDeviceDescriptor
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.NoMediaInsertedException
import io.github.xntso.vendroid.ventoy.VentoyClearMode
import io.github.xntso.vendroid.ventoy.VentoyLogicalUnit
import io.github.xntso.vendroid.ventoy.VentoyMediaIdentity
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNotEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.extension.ExtendWith
import org.robolectric.annotation.Config
import tech.apter.junit.jupiter.robolectric.RobolectricExtension
import java.io.IOException

@ExtendWith(RobolectricExtension::class)
@Config(application = VendroidApplication::class, sdk = [35])
class VentoyScanRequestTest {
    private val device = device("Original USB")
    private val result = VentoyDriveScanResult(null, false, 256L * 1024 * 1024, "1.1.16")

    @Test
    fun `entering Scanning preserves the effect key until pending IO completes`() = runBlocking {
        withTimeout(5000) {
            val viewModel = readyViewModel()
            val request = viewModel.state.value.ventoyScanRequest!!
            val releaseRead = CompletableDeferred<Unit>()
            val job = launch(start = CoroutineStart.UNDISPATCHED) {
                scan(viewModel, request) {
                    releaseRead.await()
                    result
                }
            }

            assertEquals(VentoyDriveState.Scanning, viewModel.state.value.ventoyDriveState)
            assertEquals(request, viewModel.state.value.ventoyScanRequest)
            assertTrue(job.isActive)
            releaseRead.complete(Unit)
            job.join()
            assertEquals(VentoyDriveState.ReadyToInstall, viewModel.state.value.ventoyDriveState)
            assertNull(viewModel.state.value.ventoyScanRequest)
        }
    }

    @Test
    fun `explicit retry produces a fresh request after a failed scan`() = runBlocking {
        val viewModel = readyViewModel()
        val first = viewModel.state.value.ventoyScanRequest!!
        scan(viewModel, first) { throw IOException("Fixture read failed") }
        assertEquals(VentoyDriveState.ScanFailed, viewModel.state.value.ventoyDriveState)
        assertNull(viewModel.state.value.ventoyScanRequest)

        viewModel.retryVentoyScan()
        val retry = viewModel.state.value.ventoyScanRequest!!
        assertNotEquals(first, retry)
        scan(viewModel, retry) { result }
        assertEquals(VentoyDriveState.ReadyToInstall, viewModel.state.value.ventoyDriveState)
    }

    @Test
    fun `only initial discovery defaults to the first available slot`() {
        val request = readyViewModel().state.value.ventoyScanRequest!!
        val slots = listOf(
            VentoyLogicalUnit(1, result.diskSizeBytes, 512),
            VentoyLogicalUnit(2, result.diskSizeBytes, 512),
        )
        assertEquals(1, request.resolveLun(slots))
        assertEquals(2, request.copy(preferredLun = 2).resolveLun(slots))
        assertThrows<NoMediaInsertedException> { request.resolveLun(emptyList()) }
        assertThrows<MediaChangedException> { request.copy(preferredLun = 0).resolveLun(slots) }
    }

    @Test
    fun `a missing selected slot cannot retarget even a retry to the only remaining card`() = runBlocking {
        val viewModel = readyViewModel()
        val remaining = listOf(VentoyLogicalUnit(0, result.diskSizeBytes, 512))
        val slots = remaining + VentoyLogicalUnit(1, result.diskSizeBytes, 512)
        viewModel.setState(
            viewModel.state.value.copy(
                operation = Intents.OPERATION_VENTOY_UPDATE,
                selectedLun = 0,
                availableLuns = slots,
                hasRecognizedVentoy = true,
                installedVentoyVersion = "1.1.18",
                installedSecureBootEnabled = true,
                scannedDiskSizeBytes = result.diskSizeBytes,
                ventoyDriveState = VentoyDriveState.ReadyToRepair,
            ),
        )
        viewModel.selectVentoyLun(1)
        assertEquals(Intents.OPERATION_VENTOY_INSTALL, viewModel.state.value.operation)
        repeat(2) { attempt ->
            if (attempt > 0) viewModel.retryVentoyScan()
            val request = viewModel.state.value.ventoyScanRequest!!
            scan(viewModel, request) {
                viewModel.setVentoyAvailableLuns(request, remaining)
                result.copy(selectedLun = request.resolveLun(remaining), availableLuns = remaining)
            }
            val failed = viewModel.state.value
            assertEquals(VentoyDriveState.ScanFailed, failed.ventoyDriveState)
            assertEquals(Intents.OPERATION_VENTOY_INSTALL, failed.operation)
            assertEquals(1, failed.selectedLun)
            assertEquals(1, failed.ventoyOptions.targetLun)
            assertNull(failed.ventoyOptions.expectedMediaIdentity)
            assertNull(failed.availableLuns.selectedSlot(failed.selectedLun))
            assertNull(failed.installedVentoyVersion)
            assertNull(failed.installedSecureBootEnabled)
            assertEquals(0L, failed.scannedDiskSizeBytes)
            assertFalse(isVentoyClearOffered(failed.ventoyDriveState, failed.hasRecognizedVentoy))
        }
        // A deliberate choice starts a new scan. Only that scan can make the remaining card ready.
        viewModel.selectVentoyLun(0)
        val replacement = viewModel.state.value.ventoyScanRequest!!
        scan(viewModel, replacement) {
            result.copy(selectedLun = replacement.resolveLun(remaining), availableLuns = remaining)
        }
        assertEquals(VentoyDriveState.ReadyToInstall, viewModel.state.value.ventoyDriveState)
        assertEquals(0, viewModel.state.value.ventoyOptions.targetLun)
    }

    @Test
    fun `opening a different reader resets the previous reader slot`() {
        val viewModel = readyViewModel()
        val original = viewModel.state.value.ventoyScanRequest!!
        val slots = listOf(VentoyLogicalUnit(2, result.diskSizeBytes, 512))
        viewModel.setVentoyAvailableLuns(original, slots)
        viewModel.selectVentoyLun(2)
        viewModel.init(VENTOY_INSTALL_URI, device("Replacement USB"), Intents.OPERATION_VENTOY_INSTALL)
        viewModel.setPermission(true)
        viewModel.setVentoyAvailableLuns(original, slots)
        assertNull(viewModel.state.value.ventoyScanRequest!!.preferredLun)
        assertTrue(viewModel.state.value.availableLuns.isEmpty())
    }

    @Test
    fun `confirmation identifies only the scanned card and skips ordinary single drives`() {
        val viewModel = readyViewModel()
        val first = VentoyLogicalUnit(0, result.diskSizeBytes, 512)
        val second = first.copy(lun = 1)
        val identity = VentoyMediaIdentity(0, result.diskSizeBytes, 512, "a".repeat(64), null, null)
        fun scanSlot(slot: VentoyLogicalUnit, slots: List<VentoyLogicalUnit>) {
            viewModel.setVentoyScanResult(
                diskInfo = null,
                hasAnyPartition = false,
                diskSizeBytes = slot.sizeBytes,
                bundledVersion = result.bundledVersion,
                selectedLun = slot.lun,
                availableLuns = slots,
                mediaIdentity = identity.copy(lun = slot.lun),
            )
        }
        scanSlot(first, listOf(first))
        assertNull(viewModel.state.value.confirmationSlot)
        scanSlot(first, listOf(first, second))
        assertEquals(first, viewModel.state.value.confirmationSlot)
        viewModel.selectVentoyLun(second.lun)
        assertNull(viewModel.state.value.confirmationSlot)
        scanSlot(second, listOf(second))
        assertEquals(second, viewModel.state.value.confirmationSlot)
    }

    @Test
    fun `pending writes require the same completed scan and card the user confirmed`() {
        val viewModel = readyViewModel()
        val identity = VentoyMediaIdentity(2, result.diskSizeBytes, 512, "a".repeat(64), null, null)
        viewModel.setVentoyScanResult(
            diskInfo = null,
            hasAnyPartition = false,
            diskSizeBytes = result.diskSizeBytes,
            bundledVersion = result.bundledVersion,
            selectedLun = 2,
            mediaIdentity = identity,
        )
        val install = viewModel.state.value
        val repair = install.copy(
            operation = Intents.OPERATION_VENTOY_UPDATE,
            ventoyDriveState = VentoyDriveState.ReadyToRepair,
            hasRecognizedVentoy = true,
        )
        assertFalse(ConfirmedWrite(install, VentoyClearMode.Unallocated).isCurrent(install))
        val writes = listOf(
            ConfirmedWrite(install),
            ConfirmedWrite(repair),
            ConfirmedWrite(repair, VentoyClearMode.FullDriveExFat),
            ConfirmedWrite(repair, VentoyClearMode.Unallocated),
        )
        for (write in writes) {
            val state = write.state
            assertTrue(write.isCurrent(state))
            assertFalse(write.isCurrent(state.copy(hasUsbPermission = false)))
            for (status in listOf(VentoyOnlineState.Checking, VentoyOnlineState.Downloading)) {
                val busy = state.copy(onlineState = status)
                assertFalse(busy.canConfirmWrite)
                assertFalse(write.copy(state = busy).isCurrent(busy))
            }
            assertFalse(write.isCurrent(state.copy(ventoyScanGeneration = state.ventoyScanGeneration + 1)))
            val swapped = state.ventoyOptions.copy(
                expectedMediaIdentity = identity.copy(headSha256 = "b".repeat(64)),
            )
            assertFalse(write.isCurrent(state.copy(ventoyOptions = swapped)))
            assertFalse(write.isCurrent(state.copy(ventoyOptions = state.ventoyOptions.copy(label = "Changed"))))
            val wrongSlot = state.copy(selectedLun = 1)
            assertFalse(write.copy(state = wrongSlot).isCurrent(wrongSlot))
            val unscanned = state.copy(ventoyOptions = state.ventoyOptions.copy(expectedMediaIdentity = null))
            assertFalse(write.copy(state = unscanned).isCurrent(unscanned))
            viewModel.init(VENTOY_INSTALL_URI, device, Intents.OPERATION_VENTOY_INSTALL)
            viewModel.setPermission(true)
            assertFalse(write.isCurrent(viewModel.state.value))
        }
    }

    @Test
    fun `revoked detached and replaced USB requests reject stale success and failure`() = runBlocking {
        withTimeout(5000) {
            val mutations: List<(ConfirmOperationActivityViewModel) -> Unit> = listOf(
                { it.setPermission(false) },
                { it.setState(it.state.value.copy(selectedDevice = null)) },
                {
                    it.init(VENTOY_INSTALL_URI, device("Replacement USB"), Intents.OPERATION_VENTOY_INSTALL)
                    it.setPermission(true)
                },
            )
            for (mutate in mutations) {
                for (fail in listOf(false, true)) {
                    val viewModel = readyViewModel()
                    val request = viewModel.state.value.ventoyScanRequest!!
                    val releaseRead = CompletableDeferred<Unit>()
                    val job = launch(start = CoroutineStart.UNDISPATCHED) {
                        scan(viewModel, request) {
                            releaseRead.await()
                            if (fail) throw IOException("Stale read failed")
                            result
                        }
                    }
                    mutate(viewModel)
                    val expected = viewModel.state.value
                    releaseRead.complete(Unit)
                    job.join()
                    assertEquals(expected, viewModel.state.value)
                    val replacement = viewModel.state.value.ventoyScanRequest
                    if (replacement != null) {
                        scan(viewModel, replacement) { result }
                        assertEquals(VentoyDriveState.ReadyToInstall, viewModel.state.value.ventoyDriveState)
                    }
                }
            }
        }
    }

    @Test
    fun `cancelled IO cannot apply a late result even when native work ignores cancellation`() = runBlocking {
        withTimeout(5000) {
            val viewModel = readyViewModel()
            val request = viewModel.state.value.ventoyScanRequest!!
            val releaseRead = CompletableDeferred<Unit>()
            val job = launch(start = CoroutineStart.UNDISPATCHED) {
                scan(viewModel, request) {
                    withContext(NonCancellable) {
                        releaseRead.await()
                        result
                    }
                }
            }
            job.cancel()
            releaseRead.complete(Unit)
            job.cancelAndJoin()
            assertEquals(VentoyDriveState.Scanning, viewModel.state.value.ventoyDriveState)
        }
    }

    private suspend fun scan(
        viewModel: ConfirmOperationActivityViewModel,
        request: VentoyScanRequest,
        readDrive: suspend () -> VentoyDriveScanResult,
    ) = runVentoyScan(viewModel, request, false, false, {}, readDrive = readDrive)

    private fun readyViewModel() = ConfirmOperationActivityViewModel().apply {
        init(VENTOY_INSTALL_URI, device, Intents.OPERATION_VENTOY_INSTALL)
        assertNull(state.value.ventoyScanRequest)
        setPermission(true)
    }

    private fun device(name: String) = UsbMassStorageDeviceDescriptor(
        previewUsbDevice = PreviewUsbDevice(name, "1234:5678"),
    )
}
