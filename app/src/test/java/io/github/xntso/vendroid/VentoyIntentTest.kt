package io.github.xntso.vendroid

import android.content.Intent
import android.net.Uri
import io.github.xntso.vendroid.massstorage.PreviewUsbDevice
import io.github.xntso.vendroid.massstorage.UsbMassStorageDeviceDescriptor
import io.github.xntso.vendroid.service.WorkerService
import io.github.xntso.vendroid.utils.ktexts.safeParcelableExtra
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import io.github.xntso.vendroid.ventoy.VentoyClearMode
import io.github.xntso.vendroid.ventoy.VentoyClusterSize
import io.github.xntso.vendroid.ventoy.VentoyPartitionStyle
import org.junit.jupiter.api.extension.ExtendWith
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import tech.apter.junit.jupiter.robolectric.RobolectricExtension

@ExtendWith(RobolectricExtension::class)
@Config(application = VendroidApplication::class)
class VentoyIntentTest {
    private val device = UsbMassStorageDeviceDescriptor(
        previewUsbDevice = PreviewUsbDevice("Test USB", "1234:5678"),
    )

    @Test
    fun `the launcher stays reachable while no activity opens image files`() {
        val context = RuntimeEnvironment.getApplication()
        val packageManager = context.packageManager
        val launcher = Intent(Intent.ACTION_MAIN)
            .addCategory(Intent.CATEGORY_LAUNCHER)
            .setPackage(context.packageName)
        assertEquals(1, packageManager.queryIntentActivities(launcher, 0).size)

        val images = listOf(
            Intent(Intent.ACTION_VIEW).setDataAndType(
                Uri.parse("content://vendroid/boot.iso"),
                "application/x-iso9660-image",
            ),
            Intent(Intent.ACTION_VIEW, Uri.parse("file:///storage/emulated/0/boot.iso")),
            Intent(Intent.ACTION_VIEW, Uri.parse("content://vendroid/boot.img")),
        )
        for (image in images) {
            image.setPackage(context.packageName)
            assertTrue(packageManager.queryIntentActivities(image, 0).isEmpty())
        }
    }

    @Test
    fun `progress status preserves Ventoy force install state`() {
        val options = VentoyJobOptions(
            forceInstall = true,
            label = "TOOLS",
            reservedSpaceBytes = 1024L * 1024 * 1024,
            clusterSize = VentoyClusterSize.KiB64,
            partitionStyle = VentoyPartitionStyle.Gpt,
            smallUsbTransfers = true,
        )
        val intent = getProgressUpdateIntent(
            sourceUri = VENTOY_INSTALL_URI,
            destDevice = device,
            jobId = 42,
            speed = 0f,
            processedBytes = 25,
            totalBytes = 100,
            operation = Intents.OPERATION_VENTOY_INSTALL,
            forceInstall = true,
            ventoyOptions = options,
        )

        val status = intent.safeParcelableExtra<JobStatusInfo>("status")!!
        assertEquals(Intents.OPERATION_VENTOY_INSTALL, status.operation)
        assertTrue(status.forceInstall)
        assertEquals(options, status.ventoyOptions)
    }

    @Test
    fun `restart intent preserves Ventoy force install state`() {
        val intent = getStartJobIntent(
            sourceUri = Uri.parse("vendroid://ventoy/install"),
            destDevice = device,
            jobId = 42,
            packageContext = null,
            cls = WorkerService::class.java,
            operation = Intents.OPERATION_VENTOY_INSTALL,
            forceInstall = true,
        )

        assertEquals(Intents.OPERATION_VENTOY_INSTALL, intent.getStringExtra(Intents.EXTRA_OPERATION))
        assertTrue(intent.getBooleanExtra(Intents.EXTRA_FORCE_INSTALL, false))
    }

    @Test
    fun `smaller USB transfers are off by default and limit commands to 240 sectors`() {
        assertNull(VentoyJobOptions().usbTransferLimitBytes())
        assertEquals(
            240 * 512,
            VentoyJobOptions(smallUsbTransfers = true).usbTransferLimitBytes(),
        )
    }

    @Test
    fun `clear is a Ventoy operation that defaults to full-drive exFAT`() {
        assertTrue(Intents.isVentoyOperation(Intents.OPERATION_VENTOY_CLEAR))
        assertEquals("ventoy_clear", Intents.OPERATION_VENTOY_CLEAR)
        // Existing callers that never mention a clear mode keep working unchanged.
        assertEquals(VentoyClearMode.FullDriveExFat, VentoyJobOptions().clearMode)
        assertEquals(VentoyClearMode.FullDriveExFat, VentoyJobOptions(forceInstall = true).clearMode)
    }

    @Test
    fun `clear intent carries its mode without force install or a downloaded payload`() {
        for (mode in VentoyClearMode.entries) {
            val intent = getStartVentoyClearJobIntent(
                destDevice = device,
                jobId = 42,
                clearMode = mode,
                ventoyOptions = VentoyJobOptions(
                    forceInstall = true,
                    label = "TOOLS",
                    onlinePayloadVersion = "1.1.17",
                    smallUsbTransfers = true,
                ),
                packageContext = null,
                cls = WorkerService::class.java,
            )

            assertEquals(Intents.START_JOB, intent.action)
            assertEquals(VENTOY_INSTALL_URI, intent.data)
            assertEquals(42, intent.getIntExtra("jobId", -1))
            assertEquals(Intents.OPERATION_VENTOY_CLEAR, intent.getStringExtra(Intents.EXTRA_OPERATION))
            assertFalse(intent.getBooleanExtra(Intents.EXTRA_FORCE_INSTALL, true))
            val options = intent.safeParcelableExtra<VentoyJobOptions>(Intents.EXTRA_VENTOY_OPTIONS)!!
            assertEquals(mode, options.clearMode)
            assertFalse(options.forceInstall)
            assertNull(options.onlinePayloadVersion)
            assertEquals("TOOLS", options.label)
            assertTrue(options.smallUsbTransfers)
        }
    }

    @Test
    fun `clear mode survives progress and restart intents`() {
        val options = VentoyJobOptions(clearMode = VentoyClearMode.Unallocated)
        val progress = getProgressUpdateIntent(
            sourceUri = VENTOY_INSTALL_URI,
            destDevice = device,
            jobId = 42,
            speed = 0f,
            processedBytes = 25,
            totalBytes = 100,
            operation = Intents.OPERATION_VENTOY_CLEAR,
            ventoyOptions = options,
        )
        val status = progress.safeParcelableExtra<JobStatusInfo>("status")!!
        assertEquals(Intents.OPERATION_VENTOY_CLEAR, status.operation)
        assertEquals(VentoyClearMode.Unallocated, status.ventoyOptions.clearMode)

        // A reconnect restarts the job from the retained status.
        val restart = getStartJobIntent(
            sourceUri = VENTOY_INSTALL_URI,
            destDevice = device,
            jobId = status.jobId,
            operation = status.operation,
            forceInstall = status.forceInstall,
            ventoyOptions = status.ventoyOptions,
        )
        assertEquals(Intents.OPERATION_VENTOY_CLEAR, restart.getStringExtra(Intents.EXTRA_OPERATION))
        assertEquals(
            VentoyClearMode.Unallocated,
            restart.safeParcelableExtra<VentoyJobOptions>(Intents.EXTRA_VENTOY_OPTIONS)!!.clearMode,
        )
    }

    @Test
    fun `clear options keep the label and the requested capacity gate`() {
        val options = VentoyJobOptions(label = "DATA", clearMode = VentoyClearMode.Unallocated)

        val stable = options.toClearOptions(allowLargeDrives = false)
        val preview = options.toClearOptions(allowLargeDrives = true)

        assertEquals(VentoyClearMode.Unallocated, stable.mode)
        assertEquals("DATA", stable.label)
        assertFalse(stable.allowLargeDrives)
        assertTrue(preview.allowLargeDrives)
    }

    @Test
    fun `update intent preserves operation and options`() {
        val options = VentoyJobOptions(
            label = "RECOVERY",
            onlinePayloadVersion = "1.1.17",
            smallUsbTransfers = true,
        )

        val intent = getStartVentoyUpdateJobIntent(
            destDevice = device,
            jobId = 42,
            ventoyOptions = options,
        )

        assertEquals(Intents.OPERATION_VENTOY_UPDATE, intent.getStringExtra(Intents.EXTRA_OPERATION))
        assertEquals(
            options,
            intent.safeParcelableExtra<VentoyJobOptions>(Intents.EXTRA_VENTOY_OPTIONS),
        )
    }

    @Test
    fun `install options default Secure Boot on and carry Secure Boot off through intents`() {
        assertTrue(VentoyJobOptions().secureBoot)
        assertTrue(VentoyJobOptions().toInstallOptions().secureBoot)

        val options = VentoyJobOptions(forceInstall = true, secureBoot = false)
        assertFalse(options.toInstallOptions().secureBoot)

        val intent = getStartVentoyInstallJobIntent(
            destDevice = device,
            jobId = 43,
            forceInstall = true,
            ventoyOptions = options,
        )
        val parsed = intent.safeParcelableExtra<VentoyJobOptions>(Intents.EXTRA_VENTOY_OPTIONS)!!
        assertFalse(parsed.secureBoot)
    }
}
