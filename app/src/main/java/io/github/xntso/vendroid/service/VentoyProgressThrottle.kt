package io.github.xntso.vendroid.service

import io.github.xntso.vendroid.ventoy.VentoyInstallProgress
import io.github.xntso.vendroid.ventoy.VentoyInstallStage

internal fun ventoyProgressPercent(progress: VentoyInstallProgress): Long {
    val range = when (progress.stage) {
        VentoyInstallStage.ValidatingPayload -> 0L..5L
        VentoyInstallStage.Partitioning -> 5L..10L
        VentoyInstallStage.WritingBootloader -> 10L..20L
        VentoyInstallStage.WritingVentoyPayload -> 20L..70L
        VentoyInstallStage.FormattingExFat -> 70L..95L
        VentoyInstallStage.Verifying -> 95L..99L
        VentoyInstallStage.Complete -> 100L..100L
    }
    val fraction = if (progress.totalBytes > 0) {
        (progress.processedBytes.toDouble() / progress.totalBytes).coerceIn(0.0, 1.0)
    } else 0.0
    return range.first + ((range.last - range.first) * fraction).toLong()
}

/**
 * Coalesces rapid intra-stage Ventoy progress callbacks so foreground notifications and Compose
 * recompositions stay responsive without exceeding Android's notification rate limit.
 * Stage transitions and completion always broadcast immediately.
 */
internal class VentoyProgressThrottle(
    private val minIntervalMillis: Long = DEFAULT_MIN_INTERVAL_MILLIS,
    private val clock: () -> Long,
) {
    private var lastStage: VentoyInstallStage? = null
    private var lastPercent: Long = -1L
    private var lastBroadcastAtMillis: Long = Long.MIN_VALUE

    fun shouldBroadcast(progress: VentoyInstallProgress): Boolean {
        val percent = ventoyProgressPercent(progress)
        val now = clock()
        val mustSend = lastStage == null ||
            progress.stage == VentoyInstallStage.Complete ||
            progress.stage != lastStage ||
            (percent != lastPercent && now - lastBroadcastAtMillis >= minIntervalMillis)
        if (mustSend) {
            lastStage = progress.stage
            lastPercent = percent
            lastBroadcastAtMillis = now
        }
        return mustSend
    }

    fun recordHeartbeat() {
        lastBroadcastAtMillis = clock()
    }

    companion object {
        const val DEFAULT_MIN_INTERVAL_MILLIS = 250L
    }
}
