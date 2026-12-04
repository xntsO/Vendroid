package io.github.xntso.vendroid.service

import io.github.xntso.vendroid.ventoy.VentoyInstallProgress
import io.github.xntso.vendroid.ventoy.VentoyInstallStage
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test

class VentoyProgressThrottleTest {
    @Test
    fun `maps stages and byte fractions to expected percentage ranges`() {
        assertEquals(0L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.ValidatingPayload)))
        assertEquals(5L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.Partitioning)))
        assertEquals(15L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.WritingBootloader, 50, 100)))
        assertEquals(45L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload, 50, 100)))
        assertEquals(95L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.FormattingExFat, 200, 100)))
        assertEquals(97L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.Verifying, 50, 100)))
        assertEquals(100L, ventoyProgressPercent(VentoyInstallProgress(VentoyInstallStage.Complete)))
    }

    @Test
    fun `coalesces rapid intra-stage updates while broadcasting transitions and completion immediately`() {
        var now = 1_000L
        val throttle = VentoyProgressThrottle(minIntervalMillis = 250L, clock = { now })

        assertTrue(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload, 0, 100)))

        now += 50L
        assertFalse(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload, 10, 100)))

        now += 200L
        assertTrue(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload, 20, 100)))

        // Same computed percent after interval does not emit a duplicate broadcast.
        now += 500L
        assertFalse(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload, 20, 100)))

        // Stage transitions always emit immediately.
        assertTrue(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.FormattingExFat, 0, 100)))

        // Heartbeat resets the interval window.
        now += 100L
        throttle.recordHeartbeat()
        now += 200L
        assertFalse(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.FormattingExFat, 50, 100)))
        now += 50L
        assertTrue(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.FormattingExFat, 50, 100)))

        // Completion always emits immediately even at dt = 0.
        assertTrue(throttle.shouldBroadcast(VentoyInstallProgress(VentoyInstallStage.Complete)))
    }
}
