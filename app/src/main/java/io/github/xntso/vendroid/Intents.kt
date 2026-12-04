package io.github.xntso.vendroid

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Parcelable
import io.github.xntso.vendroid.massstorage.UsbMassStorageDeviceDescriptor
import io.github.xntso.vendroid.utils.exception.base.VendroidException
import io.github.xntso.vendroid.utils.ktexts.safeParcelableExtra
import io.github.xntso.vendroid.ventoy.SMALL_USB_TRANSFER_BYTES
import io.github.xntso.vendroid.ventoy.VentoyClearMode
import io.github.xntso.vendroid.ventoy.VentoyClearOptions
import io.github.xntso.vendroid.ventoy.VentoyClusterSize
import io.github.xntso.vendroid.ventoy.VentoyInstallOptions
import io.github.xntso.vendroid.ventoy.VentoyMediaIdentity
import io.github.xntso.vendroid.ventoy.VentoyPartitionStyle
import kotlinx.parcelize.IgnoredOnParcel
import kotlinx.parcelize.Parcelize
import java.util.Random

object Intents {
    const val START_JOB = "io.github.xntso.vendroid.action.START_JOB"
    val USB_PERMISSION = "${BuildConfig.APPLICATION_ID}.action.USB_PERMISSION"
    const val SKIP_VERIFY = "io.github.xntso.vendroid.action.CANCEL_VERIFY"
    const val JOB_PROGRESS = "io.github.xntso.vendroid.broadcast.JOB_PROGRESS"
    const val ERROR = "io.github.xntso.vendroid.broadcast.ERROR"
    const val FINISHED = "io.github.xntso.vendroid.broadcast.FINISHED"
    const val EXTRA_OPERATION = "operation"
    const val EXTRA_FORCE_INSTALL = "forceInstall"
    const val EXTRA_VENTOY_OPTIONS = "ventoyOptions"
    const val OPERATION_WRITE_IMAGE = "write_image"
    const val OPERATION_VENTOY_INSTALL = "ventoy_install"
    const val OPERATION_VENTOY_UPDATE = "ventoy_update"
    const val OPERATION_VENTOY_CLEAR = "ventoy_clear"

    fun isVentoyOperation(operation: String): Boolean =
        operation == OPERATION_VENTOY_INSTALL ||
            operation == OPERATION_VENTOY_UPDATE ||
            operation == OPERATION_VENTOY_CLEAR
}

val VENTOY_INSTALL_URI: Uri = Uri.parse("vendroid://ventoy/install")

@Parcelize
data class VentoyJobOptions(
    val forceInstall: Boolean = false,
    val label: String = "Ventoy",
    val reservedSpaceBytes: Long = 0,
    val clusterSize: VentoyClusterSize = VentoyClusterSize.Automatic,
    val partitionStyle: VentoyPartitionStyle = VentoyPartitionStyle.Mbr,
    val onlinePayloadVersion: String? = null,
    /** Limits each USB command to the size Linux uses, for drives that fail on larger ones. */
    val smallUsbTransfers: Boolean = false,
    /** What Clear Ventoy leaves on the drive; only read by [Intents.OPERATION_VENTOY_CLEAR]. */
    val clearMode: VentoyClearMode = VentoyClearMode.FullDriveExFat,
    /** Selected logical unit on a multi-slot USB card reader (defaults to LUN 0). */
    val targetLun: Int = 0,
    /** Snapshot of the scanned medium verified before the worker writes to the selected LUN. */
    val expectedMediaIdentity: VentoyMediaIdentity? = null,
    /** Whether Ventoy's Secure Boot shim and MOK key are kept in VTOYEFI on install. */
    val secureBoot: Boolean = true,
) : Parcelable {
    fun usbTransferLimitBytes(): Int? = if (smallUsbTransfers) SMALL_USB_TRANSFER_BYTES else null

    fun toInstallOptions(): VentoyInstallOptions = VentoyInstallOptions(
        forceInstall = forceInstall,
        label = label,
        reservedSpaceBytes = reservedSpaceBytes,
        clusterSize = clusterSize,
        partitionStyle = partitionStyle,
        secureBoot = secureBoot,
    )

    /** @param allowLargeDrives whether this build may write drives above 2 TiB. */
    fun toClearOptions(allowLargeDrives: Boolean): VentoyClearOptions = VentoyClearOptions(
        mode = clearMode,
        label = label,
        allowLargeDrives = allowLargeDrives,
    )
}

@Parcelize
data class JobStatusInfo(
    val sourceUri: Uri,
    val destDevice: UsbMassStorageDeviceDescriptor,
    val processedBytes: Long,
    val totalBytes: Long,
    val speed: Float = -1f,
    val jobId: Int,
    val isVerifying: Boolean = false,
    val exception: VendroidException? = null,
    val operation: String = Intents.OPERATION_WRITE_IMAGE,
    val forceInstall: Boolean = false,
    val ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
) : Parcelable {
    @IgnoredOnParcel
    val percent =
        if (totalBytes <= 0L) -1 else (processedBytes.toDouble() * 100 / totalBytes).toInt()
}

private fun mkIntent(
    packageContext: Context? = null, cls: Class<*>? = null,
) = if (packageContext != null && cls != null) Intent(packageContext, cls)
else Intent()

fun getConfirmOperationActivityIntent(
    sourceUri: Uri,
    destDevice: UsbMassStorageDeviceDescriptor,
    packageContext: Context? = null,
    cls: Class<*>? = null,
    operation: String = Intents.OPERATION_WRITE_IMAGE,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
): Intent {
    return mkIntent(packageContext, cls).apply {
        data = sourceUri
        putExtra("sourceUri", sourceUri)
        putExtra("destDevice", destDevice)
        putExtra(Intents.EXTRA_OPERATION, operation)
        putExtra(Intents.EXTRA_FORCE_INSTALL, forceInstall)
        putExtra(Intents.EXTRA_VENTOY_OPTIONS, ventoyOptions)
    }
}

fun getConfirmVentoyInstallActivityIntent(
    destDevice: UsbMassStorageDeviceDescriptor,
    forceInstall: Boolean,
    packageContext: Context? = null,
    cls: Class<*>? = null,
): Intent =
    getConfirmOperationActivityIntent(
        sourceUri = VENTOY_INSTALL_URI,
        destDevice = destDevice,
        packageContext = packageContext,
        cls = cls,
        operation = Intents.OPERATION_VENTOY_INSTALL,
        forceInstall = forceInstall,
    )

fun getStartJobIntent(
    sourceUri: Uri,
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    offset: Long = 0L,
    verifyOnly: Boolean = false,
    packageContext: Context? = null,
    cls: Class<*>? = null,
    operation: String = Intents.OPERATION_WRITE_IMAGE,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
): Intent {
    return mkIntent(packageContext, cls).apply {
        action = Intents.START_JOB
        data = sourceUri
        putExtra("sourceUri", sourceUri)
        putExtra("destDevice", destDevice)
        putExtra("jobId", jobId)
        putExtra("offset", offset)
        putExtra("verifyOnly", verifyOnly)
        putExtra(Intents.EXTRA_OPERATION, operation)
        putExtra(Intents.EXTRA_FORCE_INSTALL, forceInstall)
        putExtra(Intents.EXTRA_VENTOY_OPTIONS, ventoyOptions)
    }
}

fun getStartVentoyInstallJobIntent(
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
    packageContext: Context? = null,
    cls: Class<*>? = null,
): Intent {
    return mkIntent(packageContext, cls).apply {
        action = Intents.START_JOB
        data = VENTOY_INSTALL_URI
        putExtra("sourceUri", VENTOY_INSTALL_URI)
        putExtra("destDevice", destDevice)
        putExtra("jobId", jobId)
        putExtra("offset", 0L)
        putExtra("verifyOnly", false)
        putExtra(Intents.EXTRA_OPERATION, Intents.OPERATION_VENTOY_INSTALL)
        putExtra(Intents.EXTRA_FORCE_INSTALL, forceInstall)
        putExtra(Intents.EXTRA_VENTOY_OPTIONS, ventoyOptions)
    }
}

fun getStartVentoyUpdateJobIntent(
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(),
    packageContext: Context? = null,
    cls: Class<*>? = null,
): Intent = getStartJobIntent(
    sourceUri = VENTOY_INSTALL_URI,
    destDevice = destDevice,
    jobId = jobId,
    packageContext = packageContext,
    cls = cls,
    operation = Intents.OPERATION_VENTOY_UPDATE,
    forceInstall = false,
    ventoyOptions = ventoyOptions.copy(forceInstall = false),
)

fun getStartVentoyClearJobIntent(
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    clearMode: VentoyClearMode,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(),
    packageContext: Context? = null,
    cls: Class<*>? = null,
): Intent = getStartJobIntent(
    sourceUri = VENTOY_INSTALL_URI,
    destDevice = destDevice,
    jobId = jobId,
    packageContext = packageContext,
    cls = cls,
    operation = Intents.OPERATION_VENTOY_CLEAR,
    forceInstall = false,
    // Clearing writes no Ventoy payload, so a downloaded one must not be required to restart.
    ventoyOptions = ventoyOptions.copy(
        forceInstall = false,
        onlinePayloadVersion = null,
        clearMode = clearMode,
    ),
)

fun getProgressUpdateIntent(
    sourceUri: Uri,
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    speed: Float,
    processedBytes: Long,
    totalBytes: Long,
    isVerifying: Boolean = false,
    packageContext: Context? = null,
    cls: Class<*>? = null,
    operation: String = Intents.OPERATION_WRITE_IMAGE,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
) = mkIntent(packageContext, cls).apply {
    action = Intents.JOB_PROGRESS
    putExtra("sourceUri", sourceUri)
    putExtra(
        "status", JobStatusInfo(
            sourceUri, destDevice, processedBytes, totalBytes, speed, jobId,
            isVerifying = isVerifying,
            operation = operation,
            forceInstall = forceInstall,
            ventoyOptions = ventoyOptions,
        )
    )
}

fun getErrorIntent(
    sourceUri: Uri,
    destDevice: UsbMassStorageDeviceDescriptor,
    jobId: Int,
    processedBytes: Long,
    totalBytes: Long,
    exception: VendroidException,
    packageContext: Context? = null,
    cls: Class<*>? = null,
    operation: String = Intents.OPERATION_WRITE_IMAGE,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
) = mkIntent(packageContext, cls).apply {
    action = Intents.ERROR
    putExtra("sourceUri", sourceUri)
    putExtra(
        "status",
        JobStatusInfo(
            sourceUri, destDevice, processedBytes, totalBytes,
            jobId = jobId,
            exception = exception,
            operation = operation,
            forceInstall = forceInstall,
            ventoyOptions = ventoyOptions,
        )
    )
}

fun getFinishedIntent(
    sourceUri: Uri,
    destDevice: UsbMassStorageDeviceDescriptor,
    totalBytes: Long,
    packageContext: Context? = null,
    cls: Class<*>? = null,
    operation: String = Intents.OPERATION_WRITE_IMAGE,
    forceInstall: Boolean = false,
    ventoyOptions: VentoyJobOptions = VentoyJobOptions(forceInstall = forceInstall),
) = mkIntent(packageContext, cls).apply {
    action = Intents.FINISHED
    putExtra("sourceUri", sourceUri)
    putExtra(
        "status",
        JobStatusInfo(
            sourceUri,
            destDevice,
            totalBytes,
            totalBytes,
            jobId = -1,
            operation = operation,
            forceInstall = forceInstall,
            ventoyOptions = ventoyOptions,
        ),
    )
}

fun Intent.getProgressActivityPendingIntent(
    context: Context, requestCode: Int = Random().nextInt(),
): PendingIntent = PendingIntent.getActivity(context, requestCode, this.apply {
    // Set data uri to propagate the permission
    if (data == null) data = safeParcelableExtra<Uri?>("sourceUri")

    addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
    addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP)
}, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
