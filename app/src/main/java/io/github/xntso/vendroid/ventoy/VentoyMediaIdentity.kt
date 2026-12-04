package io.github.xntso.vendroid.ventoy

import android.os.Parcelable
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.UsbCommunicationException
import kotlinx.parcelize.Parcelize
import java.io.IOException
import java.security.MessageDigest

/**
 * Snapshot of the storage medium present in one USB logical unit at scan time.
 * Compared again in the worker before any write so swapping an SD card inside an attached
 * reader cannot silently overwrite the replacement card.
 *
 * Individual sample hashes may be null when one GPT header copy is unreadable so degraded-GPT
 * detection and repair still work. When [allowZeroedOnRetry] is set after a job began zeroing
 * install regions, an all-zero sector is also accepted on reconnect retry for the same LUN and
 * capacity while still rejecting replacement media with different content.
 */
@Parcelize
data class VentoyMediaIdentity(
    val lun: Int,
    val sizeBytes: Long,
    val blockSize: Int,
    val headSha256: String?,
    val gptHeaderSha256: String?,
    val tailSha256: String?,
    val allowZeroedOnRetry: Boolean = false,
) : Parcelable {
    fun verifyMatches(device: RawBlockDevice, actualLun: Int) {
        if (actualLun != lun || device.sizeBytes != sizeBytes || device.blockSize != blockSize) {
            throw MediaChangedException()
        }
        val actual = try {
            capture(device, actualLun)
        } catch (_: Exception) {
            throw MediaChangedException()
        }
        val zeroHash = if (allowZeroedOnRetry) sha256Hex(ByteArray(blockSize)) else null
        var comparedAny = false
        for ((expected, current) in listOf(
            headSha256 to actual.headSha256,
            gptHeaderSha256 to actual.gptHeaderSha256,
            tailSha256 to actual.tailSha256,
        )) {
            if (expected == null) continue
            if (current == null) continue
            comparedAny = true
            val matchesExpected = current == expected || (zeroHash != null && current == zeroHash)
            if (!matchesExpected) {
                throw MediaChangedException()
            }
        }
        if (!comparedAny) {
            throw MediaChangedException()
        }
    }

    companion object {
        fun capture(device: RawBlockDevice, lun: Int): VentoyMediaIdentity {
            val blockSize = device.blockSize
            val sizeBytes = device.sizeBytes
            require(blockSize > 0 && sizeBytes >= blockSize) {
                "Medium is too small to identify (size=$sizeBytes, blockSize=$blockSize)"
            }
            var firstFailure: Exception? = null
            val head = readSampleHash(device, 0L, blockSize) { if (firstFailure == null) firstFailure = it }
            val gptHeader = if (sizeBytes >= 2L * blockSize) {
                readSampleHash(device, blockSize.toLong(), blockSize) { if (firstFailure == null) firstFailure = it }
            } else {
                null
            }
            val tail = readSampleHash(device, sizeBytes - blockSize, blockSize) {
                if (firstFailure == null) firstFailure = it
            }
            if (head == null && gptHeader == null && tail == null) {
                throw firstFailure ?: IOException("Unable to read any identifying sector from the drive")
            }
            return VentoyMediaIdentity(
                lun = lun,
                sizeBytes = sizeBytes,
                blockSize = blockSize,
                headSha256 = head,
                gptHeaderSha256 = gptHeader,
                tailSha256 = tail,
            )
        }

        private fun readSampleHash(
            device: RawBlockDevice,
            offset: Long,
            length: Int,
            onFailure: (Exception) -> Unit,
        ): String? = try {
            sha256Hex(device.readBytes(offset, length))
        } catch (error: IOException) {
            onFailure(error)
            null
        } catch (error: UsbCommunicationException) {
            onFailure(error)
            null
        }

        internal fun sha256Hex(bytes: ByteArray): String =
            MessageDigest.getInstance("SHA-256").digest(bytes)
                .joinToString("") { "%02x".format(it) }
    }
}

/** One ready direct-access logical unit exposed by a USB mass-storage device or card reader. */
data class VentoyLogicalUnit(
    val lun: Int,
    val sizeBytes: Long,
    val blockSize: Int,
)
