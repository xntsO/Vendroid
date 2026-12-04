package io.github.xntso.vendroid.utils.exception

import android.content.Context
import io.github.xntso.vendroid.R
import io.github.xntso.vendroid.utils.exception.base.FatalException
import kotlinx.parcelize.Parcelize

/** The drive did not read back as cleared after Vendroid removed Ventoy from it. */
@Parcelize
class VentoyClearVerificationFailedException(val detail: String) :
    FatalException("Clear Ventoy verification failed: $detail") {
    override fun getUiMessage(context: Context): String {
        return context.getString(R.string.ventoy_clear_verification_failed)
    }
}
