package io.github.xntso.vendroid.ui

import io.github.xntso.vendroid.massstorage.UsbMassStorageDeviceDescriptor
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.NoMediaInsertedException
import io.github.xntso.vendroid.ventoy.VentoyDiskInfo
import io.github.xntso.vendroid.ventoy.VentoyLogicalUnit
import io.github.xntso.vendroid.ventoy.VentoyMediaIdentity
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive

data class VentoyScanRequest(
    val device: UsbMassStorageDeviceDescriptor,
    val generation: Int,
    val preferredLun: Int? = null,
) {
    internal fun resolveLun(slots: List<VentoyLogicalUnit>): Int {
        if (slots.isEmpty()) throw NoMediaInsertedException()
        return slots.selectedSlot(preferredLun)?.lun ?: throw MediaChangedException()
    }
}

// Only the first scan may choose a default. A disappearing selection must not retarget a write.
internal fun List<VentoyLogicalUnit>.selectedSlot(lun: Int?): VentoyLogicalUnit? =
    if (lun == null) firstOrNull() else firstOrNull { it.lun == lun }

internal data class VentoyDriveScanResult(
    val diskInfo: VentoyDiskInfo?,
    val hasAnyPartition: Boolean,
    val diskSizeBytes: Long,
    val bundledVersion: String,
    val selectedLun: Int = 0,
    val availableLuns: List<VentoyLogicalUnit> = emptyList(),
    val mediaIdentity: VentoyMediaIdentity? = null,
)

internal suspend fun runVentoyScan(
    viewModel: ConfirmOperationActivityViewModel,
    request: VentoyScanRequest,
    supportsGpt: Boolean,
    supportsLargeDrives: Boolean,
    onError: (Exception) -> Unit,
    formatError: (Exception) -> String? = { it.message },
    readDrive: suspend () -> VentoyDriveScanResult,
) {
    if (viewModel.state.value.ventoyScanRequest != request) return
    viewModel.setVentoyScanning()
    try {
        val result = readDrive()
        currentCoroutineContext().ensureActive()
        if (viewModel.state.value.ventoyScanRequest != request) return
        viewModel.setVentoyScanResult(
            diskInfo = result.diskInfo,
            hasAnyPartition = result.hasAnyPartition,
            diskSizeBytes = result.diskSizeBytes,
            bundledVersion = result.bundledVersion,
            supportsGpt = supportsGpt,
            supportsLargeDrives = supportsLargeDrives,
            selectedLun = result.selectedLun,
            availableLuns = result.availableLuns,
            mediaIdentity = result.mediaIdentity,
        )
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (exception: Exception) {
        currentCoroutineContext().ensureActive()
        if (viewModel.state.value.ventoyScanRequest == request) {
            onError(exception)
            viewModel.setVentoyScanError(formatError(exception))
        }
    }
}
