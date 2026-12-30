package io.github.xntso.vendroid

import io.github.xntso.vendroid.plugins.telemetry.Telemetry
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.job
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout

fun setUpMockTelemetry() {
    Telemetry.TESTS_ONLY_setTestMode(true)
}

// A stream may still have an I/O worker waiting for a buffer when its test ends.
fun CoroutineScope.stopTestWorkers() {
    val workers = coroutineContext.job
    runBlocking { withTimeout(5_000) { workers.cancelAndJoin() } }
}
