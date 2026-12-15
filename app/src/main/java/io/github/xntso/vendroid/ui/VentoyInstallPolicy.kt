package io.github.xntso.vendroid.ui

import io.github.xntso.vendroid.Intents
import io.github.xntso.vendroid.ventoy.VentoyClearMode
import io.github.xntso.vendroid.ventoy.VentoyDiskLayout
import io.github.xntso.vendroid.ventoy.VentoyPartitionStyle
import io.github.xntso.vendroid.ventoy.VentoyVersionRelation

/** Only valid while the drive, scan and options shown during confirmation are still current. */
internal data class ConfirmedWrite(
    val state: ConfirmOperationActivityState,
    val clearMode: VentoyClearMode? = null,
) {
    fun isCurrent(current: ConfirmOperationActivityState): Boolean {
        if (current != state || !current.hasUsbPermission || current.selectedDevice == null) return false
        if (state.openedImage == null) return false
        if (!Intents.isVentoyOperation(state.operation)) return clearMode == null
        val identity = state.ventoyOptions.expectedMediaIdentity ?: return false
        if (identity.lun != state.selectedLun || identity.lun != state.ventoyOptions.targetLun) return false
        if (clearMode != null) return isVentoyClearOffered(state.ventoyDriveState, state.hasRecognizedVentoy)
        return when (state.ventoyDriveState) {
            VentoyDriveState.ReadyToInstall -> state.operation == Intents.OPERATION_VENTOY_INSTALL
            VentoyDriveState.UpdateAvailable,
            VentoyDriveState.ReadyToRepair -> state.operation == Intents.OPERATION_VENTOY_UPDATE
            else -> false
        }
    }
}

internal fun isVentoyInstallSelectionSupported(
    partitionStyle: VentoyPartitionStyle,
    diskSizeBytes: Long,
    supportsGpt: Boolean,
    supportsLargeDrives: Boolean,
): Boolean {
    val isLargeDrive = diskSizeBytes > VentoyDiskLayout.MAX_MBR_DISK_BYTES
    if (isLargeDrive && !supportsLargeDrives) return false
    return when (partitionStyle) {
        VentoyPartitionStyle.Mbr -> !isLargeDrive
        VentoyPartitionStyle.Gpt -> supportsGpt
    }
}

/**
 * Clear Ventoy is offered only for a drive the scanner recognized as Ventoy and this build may
 * maintain. RequiresPreview keeps drives above the capacity gate out of reach, and a forced
 * reinstall already replaces Ventoy, so neither shows the action. Unknown and newer versions
 * may still be cleared: clearing never installs an older payload.
 */
internal fun isVentoyClearOffered(
    driveState: VentoyDriveState,
    hasRecognizedVentoy: Boolean,
): Boolean = hasRecognizedVentoy && driveState in setOf(
    VentoyDriveState.UpdateAvailable,
    VentoyDriveState.ReadyToRepair,
    VentoyDriveState.NewerVersion,
    VentoyDriveState.UnknownVersion,
)

internal fun ventoyMaintenanceState(
    versionRelation: VentoyVersionRelation,
    canRepairMetadata: Boolean,
): VentoyDriveState = when (versionRelation) {
    VentoyVersionRelation.Older -> VentoyDriveState.UpdateAvailable
    VentoyVersionRelation.Same -> VentoyDriveState.ReadyToRepair
    VentoyVersionRelation.Unknown -> if (canRepairMetadata) {
        VentoyDriveState.ReadyToRepair
    } else {
        VentoyDriveState.UnknownVersion
    }
    VentoyVersionRelation.Newer -> if (canRepairMetadata) {
        VentoyDriveState.ReadyToRepair
    } else {
        VentoyDriveState.NewerVersion
    }
}
