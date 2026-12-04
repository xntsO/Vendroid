package io.github.xntso.vendroid.utils.exception

import android.content.Context
import io.github.xntso.vendroid.R
import io.github.xntso.vendroid.utils.exception.base.FatalException
import kotlinx.parcelize.Parcelize

/** The card or medium in the selected slot changed between confirmation and writing. */
@Parcelize
class MediaChangedException :
    FatalException("The storage medium changed before writing completed.") {
    override fun getUiMessage(context: Context): String {
        return context.getString(R.string.storage_media_changed)
    }
}
