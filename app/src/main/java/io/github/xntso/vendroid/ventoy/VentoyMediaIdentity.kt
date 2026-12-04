package io.github.xntso.vendroid.ventoy

import android.os.Parcelable
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import kotlinx.parcelize.Parcelize
import java.security.MessageDigest

/**
 * Snapshot of the storage medium present in one USB logical unit at scan time.
 * Compared again in the worker before any write so swapping an SD card inside an attached
 * reader cannot silently overwrite the replacement card.
 */
@Parcelize
data class VentoyMediaIdentity(
    val lun: Int,
    val sizeBytes: Long,
    val blockSize: Int,
    val headSha256: String,
    val tailSha256: String,
) : Parcelable {
    fun verifyMatches(device: RawBlockDevice, actualLun: Int) {
        val actual = capture(device, actualLun)
        if (actual != this) {
            throw MediaChangedException()
        }
    }

    companion object {
        private const val HEAD_SAMPLE_BYTES = 1024

        fun capture(device: RawBlockDevice, lun: Int): VentoyMediaIdentity {
            val blockSize = device.blockSize
            val sizeBytes = device.sizeBytes
            require(blockSize > 0 && sizeBytes >= blockSize) {
                "Medium is too small to identify (size=$sizeBytes, blockSize=$blockSize)"
            }
            val headLength = minOf(sizeBytes, maxOf(blockSize, HEAD_SAMPLE_BYTES).toLong()).toInt()
            val headBytes = device.readBytes(0L, headLength)
            val tailBytes = device.readBytes(sizeBytes - blockSize, blockSize)
            return VentoyMediaIdentity(
                lun = lun,
                sizeBytes = sizeBytes,
                blockSize = blockSize,
                headSha256 = sha256Hex(headBytes),
                tailSha256 = sha256Hex(tailBytes),
            )
        }

        private fun sha256Hex(bytes: ByteArray): String =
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
