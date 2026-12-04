package io.github.xntso.vendroid.plugins.telemetry

import android.util.Log
import java.util.Date
import java.util.concurrent.ConcurrentHashMap

data class TelemetryBreadcrumb(
    val timestamp: Date? = null,
    var message: String? = null,
    var type: String? = null,
    var data: MutableMap<String, Any> = ConcurrentHashMap(),
    var category: String? = null,
    var origin: String? = null,
    var level: TelemetryLevel? = null,
) {
    companion object {
        fun debug(message: String, category: String? = null): TelemetryBreadcrumb {
            return TelemetryBreadcrumb(
                    type = "debug",
                    message = message,
                    category = category,
                    level = TelemetryLevel.DEBUG,
            )
        }

        fun error(message: String, category: String? = null): TelemetryBreadcrumb {
            return TelemetryBreadcrumb(
                    type = "error",
                    message = message,
                    category = category,
                    level = TelemetryLevel.ERROR,
            )
        }

        fun info(message: String, category: String? = null): TelemetryBreadcrumb {
            return TelemetryBreadcrumb(
                    type = "info",
                    message = message,
                    category = category,
                    level = TelemetryLevel.INFO,
            )
        }
    }
}

fun TelemetryBreadcrumb.log() {
    val logPrio = when (level) {
        TelemetryLevel.DEBUG -> Log.DEBUG
        TelemetryLevel.INFO -> Log.INFO
        TelemetryLevel.WARNING -> Log.WARN
        TelemetryLevel.ERROR -> Log.ERROR
        TelemetryLevel.FATAL -> Log.ERROR
        null -> Log.INFO
    }
    val category = category ?: "Vendroid"
    val tag = if (Telemetry.isStub) "debug" else "tmtry"
    Log.println(logPrio, "$tag.$category", message ?: "[no message]")
}
