package io.github.xntso.vendroid

import io.github.xntso.vendroid.massstorage.BlockDeviceInputStream
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.TimeoutCancellationException
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.job
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import me.jahnen.libaums.core.driver.BlockDeviceDriver
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.extension.ExtendWith
import org.robolectric.annotation.Config
import tech.apter.junit.jupiter.robolectric.RobolectricExtension
import java.io.IOException
import java.nio.ByteBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

@ExtendWith(RobolectricExtension::class)
@Config(application = VendroidApplication::class)
class BlockDeviceEndOfStreamTest {
    private val scope = CoroutineScope(Dispatchers.IO)

    @AfterEach
    fun stopWorkers() = scope.stopTestWorkers()

    // Stop at the first capacity check after sending the final block to the reader.
    private class TwoBlocks : BlockDeviceDriver {
        val parked = CountDownLatch(1)
        val release = CountDownLatch(1)
        private val first = AtomicBoolean(true)
        @Volatile private var worker: Thread? = null
        override val blockSize = 512
        override val blocks: Long
            get() {
                if (Thread.currentThread() === worker && first.compareAndSet(true, false)) {
                    parked.countDown()
                    check(release.await(10, TimeUnit.SECONDS)) { "Did not receive the seek" }
                }
                return 2L
            }

        override fun init() {}
        override fun write(deviceOffset: Long, buffer: ByteBuffer) = error("read-only")
        override fun read(deviceOffset: Long, buffer: ByteBuffer) {
            buffer.put(ByteArray(buffer.remaining()) { deviceOffset.toByte() })
            if (deviceOffset == 1L) worker = Thread.currentThread()
        }
    }

    private suspend fun rewind(offset: Long) = coroutineScope {
        val device = TwoBlocks()
        val input = BlockDeviceInputStream(device, scope, bufferBlocks = 1, prefetchBuffers = 1)
        try {
            assertEquals(1023L, input.seekAsync(1023))
            assertEquals(1, input.readAsync())
            assertEquals(-1, input.readAsync())
            check(device.parked.await(5, TimeUnit.SECONDS)) { "Did not enter the EOF check" }
            val next = async(start = CoroutineStart.UNDISPATCHED) {
                assertEquals(offset, input.seekAsync(offset))
                input.readAsync()
            }
            device.release.countDown()
            assertEquals(if (offset == -1L) 1 else 0, next.await())
            input.closeAsync()
        } finally {
            device.release.countDown()
        }
    }

    @Test
    fun rewindToFirstBlockWhileWorkerChecksEof() = runBlocking {
        withTimeout(10_000) { rewind(-1024L) }
    }

    @Test
    fun rewindToLastByteWhileWorkerChecksEof() = runBlocking {
        withTimeout(10_000) { rewind(-1L) }
    }

    @Test
    fun sequentialReadsKeepTheLastPrefetchedBlock() = runBlocking {
        val device = MemoryBufferBlockDeviceDriver(1024, 512)
        device.backingBuffer[1023] = 42
        withTimeout(30_000) {
            repeat(1000) {
                val input = BlockDeviceInputStream(device, scope, bufferBlocks = 1, prefetchBuffers = 1)
                val bytes = ByteArray(1024)
                assertEquals(bytes.size, input.readAsync(bytes))
                assertEquals(42, bytes.last().toInt())
                assertEquals(-1, input.readAsync())
                input.closeAsync()
            }
        }
    }

    @Test
    fun completedPrefetchFailureReachesTheReaderWithoutRestarting() = runBlocking {
        val device = MemoryBufferBlockDeviceDriver(1024, 512).apply {
            throwAtBlockOffset = 1L
            exceptionToThrow = { IOException("read failed") }
        }
        val input = BlockDeviceInputStream(device, scope, bufferBlocks = 1, prefetchBuffers = 1)
        withTimeout(5_000) {
            assertEquals(512, input.readAsync(ByteArray(512)))
            scope.coroutineContext.job.children.forEach { it.join() }
            val failure = assertThrows<IOException> { input.readAsync() }
            assertEquals("read failed", failure.message)
        }
    }

    @Test
    fun aCancelledWorkerWakesTheReaderEvenBeforeStarting() = runBlocking {
        val device = MemoryBufferBlockDeviceDriver(1024, 512)
        val input = BlockDeviceInputStream(device, scope)
        scope.cancel()
        withTimeout(5_000) {
            val failure = assertThrows<CancellationException> { input.readAsync() }
            assertFalse(failure is TimeoutCancellationException)
        }
    }
}
