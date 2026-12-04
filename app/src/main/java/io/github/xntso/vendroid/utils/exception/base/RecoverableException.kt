package io.github.xntso.vendroid.utils.exception.base

import io.github.xntso.vendroid.utils.ktexts.rootCause
import me.jahnen.libaums.libusbcommunication.LibusbError
import me.jahnen.libaums.libusbcommunication.LibusbException

abstract class RecoverableException(message: String, cause: Throwable? = null) :
    VendroidException(message, cause)

val RecoverableException.isUnplugged: Boolean
    get() = rootCause is LibusbException && (rootCause as LibusbException).libusbError == LibusbError.NO_DEVICE
