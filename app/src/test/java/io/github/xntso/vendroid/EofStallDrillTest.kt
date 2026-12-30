package io.github.xntso.vendroid

import io.github.xntso.vendroid.massstorage.BlockDeviceInputStream
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import me.jahnen.libaums.core.driver.BlockDeviceDriver
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.extension.ExtendWith
import org.robolectric.annotation.Config
import tech.apter.junit.jupiter.robolectric.RobolectricExtension
import java.nio.ByteBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

@ExtendWith(RobolectricExtension::class)
@Config(application = VendroidApplication::class)
class EofStallDrillTest {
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
        val scope = CoroutineScope(Dispatchers.IO)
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
            println("Dispatched rewind by $offset bytes during worker EOF check")
            device.release.countDown()
            assertEquals(if (offset == -1L) 1 else 0, next.await())
        } finally {
            device.release.countDown()
            scope.cancel()
        }
    }

    @Test fun rewindToFirstBlock() = runBlocking { withTimeout(10_000) { rewind(-1024L) } }
    @Test fun rewindToLastByte() = runBlocking { rewind(-1L) }
}
