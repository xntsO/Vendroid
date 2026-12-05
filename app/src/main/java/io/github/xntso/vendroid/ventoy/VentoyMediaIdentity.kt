package io.github.xntso.vendroid.ventoy

import android.os.Parcelable
import io.github.xntso.vendroid.utils.exception.MediaChangedException
import io.github.xntso.vendroid.utils.exception.UsbCommunicationException
import io.github.xntso.vendroid.utils.exception.base.FatalException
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
        } catch (fatal: FatalException) {
            throw fatal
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
            if (current == null) {
                throw MediaChangedException()
            }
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
        } catch (fatal: FatalException) {
            throw fatal
        } catch (error: UsbCommunicationException) {
            onFailure(error)
            null
        } catch (error: IOException) {
            onFailure(error)
            null
        }

        internal fun sha256Hex(bytes: ByteArray): String =
            MessageDigest.getInstance("SHA-256").digest(bytes)
                .joinToString("") { "%02x".format(it) }

        /**
         * Refreshes an existing [VentoyMediaIdentity] after a sampled-sector write. Transient I/O
         * errors retain [current], whereas fatal media errors ([MediaChangedException],
         * [NoMediaInsertedException], [WriteProtectedException]) propagate immediately so the job
         * aborts instead of consuming a card-swap signal.
         */
        fun refresh(
            current: VentoyMediaIdentity?,
            device: RawBlockDevice,
            lun: Int,
        ): VentoyMediaIdentity? {
            if (current == null) return null
            val captured = try {
                capture(device, lun)
            } catch (fatal: FatalException) {
                throw fatal
            } catch (_: UsbCommunicationException) {
                return current
            } catch (_: IOException) {
                return current
            }
            // Never weaken a previously required sample to null on a transient per-sector error.
            return captured.copy(
                headSha256 = captured.headSha256 ?: current.headSha256,
                gptHeaderSha256 = captured.gptHeaderSha256 ?: current.gptHeaderSha256,
                tailSha256 = captured.tailSha256 ?: current.tailSha256,
            )
        }
    }
}

/** One ready direct-access logical unit exposed by a USB mass-storage device or card reader. */
data class VentoyLogicalUnit(
    val lun: Int,
    val sizeBytes: Long,
    val blockSize: Int,
)

/**
 * Wraps a [RawBlockDevice] so every write that touches any sector sampled by [VentoyMediaIdentity]
 * (LBA 0, LBA 1, or the final sector) keeps the job's retry identity in sync, including individual
 * backup/primary GPT header writes, protective MBR writes, MBR core LBA 1 writes, and zero wipes.
 */
internal class IdentityTrackingRawBlockDevice(
    private val delegate: RawBlockDevice,
    private val onZeroingSampledSector: () -> Unit,
    private val onSampledSectorWritten: () -> Unit,
) : RawBlockDevice by delegate {
    override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
        val touchesSampled = length > 0 && touchesSampledSector(offset, length)
        if (touchesSampled && isAllZeros(source, sourceOffset, length)) {
            onZeroingSampledSector()
        }
        delegate.write(offset, source, sourceOffset, length)
        if (touchesSampled) {
            onSampledSectorWritten()
        }
    }

    private fun touchesSampledSector(offset: Long, length: Int): Boolean {
        val end = offset + length
        val headEnd = minOf(2L * VentoyDiskLayout.SECTOR_SIZE, sizeBytes)
        if (offset < headEnd) return true
        val tailStart = maxOf(0L, sizeBytes - VentoyDiskLayout.SECTOR_SIZE)
        return end > tailStart
    }

    private fun isAllZeros(source: ByteArray, sourceOffset: Int, length: Int): Boolean {
        for (index in sourceOffset until sourceOffset + length) {
            if (source[index].toInt() != 0) return false
        }
        return true
    }
}
