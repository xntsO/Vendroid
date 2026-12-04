package io.github.xntso.vendroid.utils.exception

import android.content.Context
import io.github.xntso.vendroid.R
import io.github.xntso.vendroid.utils.exception.base.FatalException
import kotlinx.parcelize.Parcelize

/** The USB drive or SD card rejected a write with SCSI DATA PROTECT (e.g. lock switch enabled). */
@Parcelize
class WriteProtectedException :
    FatalException("The storage medium is write-protected.") {
    override fun getUiMessage(context: Context): String {
        return context.getString(R.string.storage_write_protected)
    }
}
