package io.github.xntso.vendroid.utils.exception

import android.content.Context
import io.github.xntso.vendroid.R
import io.github.xntso.vendroid.utils.exception.base.FatalException
import kotlinx.parcelize.Parcelize

/** A USB card reader has no storage medium inserted in any usable slot. */
@Parcelize
class NoMediaInsertedException :
    FatalException("No storage medium is inserted in the selected USB reader.") {
    override fun getUiMessage(context: Context): String {
        return context.getString(R.string.no_media_inserted)
    }
}
