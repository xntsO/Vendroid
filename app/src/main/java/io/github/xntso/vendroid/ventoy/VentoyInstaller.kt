package io.github.xntso.vendroid.ventoy

import io.github.xntso.vendroid.utils.exception.VentoyVerificationFailedException
import io.github.xntso.vendroid.utils.exception.base.FatalException
import org.tukaani.xz.XZInputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.io.RandomAccessFile
import java.security.SecureRandom

class VentoyInstaller(
    private val payload: VentoyPayload,
    private val exFatFormatter: ExFatFormatter = ExFatFormatter(),
    private val scanner: VentoyDiskScanner = VentoyDiskScanner(),
    private val random: SecureRandom = SecureRandom(),
    private val scratchDir: File? = null,
    private val onMediaMutating: () -> Unit = {},
    private val onMediaMutated: () -> Unit = {},
) {
    fun plan(
        device: RawBlockDevice,
        options: VentoyInstallOptions = VentoyInstallOptions(),
    ): VentoyInstallPlan = VentoyDiskLayout.plan(
        diskSizeBytes = device.sizeBytes,
        blockSize = device.blockSize,
        payloadVersion = payload.version,
        reservedSpaceBytes = options.reservedSpaceBytes,
        partitionStyle = options.partitionStyle,
    )

    fun install(
        device: RawBlockDevice,
        options: VentoyInstallOptions = VentoyInstallOptions(),
        onProgress: (VentoyInstallProgress) -> Unit = {},
    ): VentoyInstallPlan {
        options.validate()

        onProgress(VentoyInstallProgress(VentoyInstallStage.ValidatingPayload))
        payload.validate()
        val plan = plan(device, options)

        if (!options.forceInstall && scanner.hasAnyPartition(device)) {
            throw IllegalStateException("The USB drive already has a partition table. Use force install to overwrite it.")
        }
        prepareWritableImages(plan, options.secureBoot).use { prepared ->
            onProgress(VentoyInstallProgress(VentoyInstallStage.Partitioning))
            onMediaMutating()
            zeroInstallAreas(device)

            onProgress(VentoyInstallProgress(VentoyInstallStage.WritingBootloader))
            writePartitionLayout(device, plan)
            onMediaMutated()
            writeCoreImage(device, plan, prepared, onProgress)

            onProgress(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload))
            writeVentoyDiskImage(device, plan, prepared, onProgress)

            onProgress(VentoyInstallProgress(VentoyInstallStage.FormattingExFat))
            exFatFormatter.format(
                device = device,
                partitionStartSector = plan.partition1StartSector,
                partitionSectorCount = plan.partition1SectorCount,
                label = options.label,
                clusterSize = options.clusterSize,
                flush = false,
            ) { processedBytes, totalBytes ->
                onProgress(
                    VentoyInstallProgress(
                        VentoyInstallStage.FormattingExFat,
                        processedBytes,
                        totalBytes,
                    ),
                )
            }
            device.flush()

            onProgress(VentoyInstallProgress(VentoyInstallStage.Verifying))
            verifyPartitionLayout(device, plan)
            verifyWrittenPayloads(device, plan, prepared, onProgress)
            onProgress(VentoyInstallProgress(VentoyInstallStage.Complete))
            return plan
        }
    }

    fun upgrade(
        device: RawBlockDevice,
        onProgress: (VentoyInstallProgress) -> Unit = {},
    ): VentoyDiskInfo = upgrade(device, secureBoot = null, onProgress = onProgress)

    fun upgrade(
        device: RawBlockDevice,
        secureBoot: Boolean?,
        onProgress: (VentoyInstallProgress) -> Unit = {},
    ): VentoyDiskInfo {
        onProgress(VentoyInstallProgress(VentoyInstallStage.ValidatingPayload))
        payload.validate()

        val diskInfo = scanner.scan(device)
            ?: throw IllegalStateException("This drive is not a supported Ventoy disk.")

        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        val preservedUuid = mbr.copyOfRange(
            VentoyDiskLayout.VENTOY_UUID_OFFSET,
            VentoyDiskLayout.VENTOY_UUID_OFFSET + 16,
        )
        val preservedDiskSignature = mbr.copyOfRange(
            VentoyDiskLayout.DISK_SIGNATURE_OFFSET,
            VentoyDiskLayout.DISK_SIGNATURE_OFFSET + 4,
        )
        val preservedExtraPartitionEntries = mbr.copyOfRange(
            VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 2 * 16,
            VentoyDiskLayout.MBR_PARTITION_TABLE_OFFSET + 4 * 16,
        )
        val plan = VentoyInstallPlan(
            diskSizeBytes = device.sizeBytes,
            partition1StartSector = diskInfo.partition1StartSector,
            partition1EndSector = diskInfo.partition1EndSector,
            partition2StartSector = diskInfo.partition2StartSector,
            partition2EndSector = diskInfo.partition2EndSector,
            payloadVersion = payload.version,
            partitionStyle = diskInfo.partitionStyle,
        )
        val versionRelation = VentoyVersion.compare(diskInfo.installedVersion, payload.version)
        val canReplacePayload = when (versionRelation) {
            VentoyVersionRelation.Older, VentoyVersionRelation.Same -> true
            VentoyVersionRelation.Newer, VentoyVersionRelation.Unknown -> false
        }
        if (!canReplacePayload) {
            require(diskInfo.partitionStyle == VentoyPartitionStyle.Gpt && diskInfo.needsRepair) {
                if (versionRelation == VentoyVersionRelation.Unknown) {
                    "The installed Ventoy version could not be determined. " +
                        "Updating is blocked to avoid a possible downgrade."
                } else {
                    "Downgrading Ventoy is not supported."
                }
            }
            onProgress(VentoyInstallProgress(VentoyInstallStage.WritingBootloader))
            repairGptMetadata(
                device = device,
                plan = plan,
                bootImage = mbr,
                preservedVentoyUuid = preservedUuid,
                preservedDiskSignature = preservedDiskSignature,
            )
            onMediaMutated()
            device.flush()
            onProgress(VentoyInstallProgress(VentoyInstallStage.Verifying))
            verifyGpt(device, plan)
            onProgress(VentoyInstallProgress(VentoyInstallStage.Complete))
            return scanner.scan(device) ?: diskInfo.copy(needsRepair = false)
        }
        val targetSecureBoot = secureBoot ?: (diskInfo.secureBootEnabled != false)
        prepareWritableImages(plan, targetSecureBoot).use { prepared ->
            val preservedCoreTail = device.readBytes(
                CORE_TAIL_START_SECTOR * VentoyDiskLayout.SECTOR_SIZE,
                CORE_TAIL_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE,
            )

            onProgress(VentoyInstallProgress(VentoyInstallStage.WritingBootloader))
            if (plan.partitionStyle == VentoyPartitionStyle.Mbr) {
                writeMbr(
                    device,
                    plan,
                    preservedUuid,
                    preservedDiskSignature,
                    preservedExtraPartitionEntries,
                )
            } else {
                repairGptMetadata(
                    device = device,
                    plan = plan,
                    bootImage = payload.bootImage(),
                    preservedVentoyUuid = preservedUuid,
                    preservedDiskSignature = preservedDiskSignature,
                )
            }
            onMediaMutated()
            writeCoreImage(device, plan, prepared, onProgress, preserveTail = true)

            onProgress(VentoyInstallProgress(VentoyInstallStage.WritingVentoyPayload))
            writeVentoyDiskImage(device, plan, prepared, onProgress)
            device.flush()

            onProgress(VentoyInstallProgress(VentoyInstallStage.Verifying))
            verifyPartitionLayout(device, plan)
            verifyWrittenPayloads(device, plan, prepared, onProgress, preservedCoreTail)
            onProgress(VentoyInstallProgress(VentoyInstallStage.Complete))
            return scanner.scan(device) ?: diskInfo.copy(installedVersion = payload.version)
        }
    }

    /**
     * Validates and decompresses payload images before touching the drive so subsequent write and
     * verify passes do not re-run XZ decompression. Falls back to streaming if staging fails.
     */
    private fun prepareWritableImages(
        plan: VentoyInstallPlan,
        secureBoot: Boolean,
    ): PreparedPayloads {
        require(payload.bootImage().size >= VentoyDiskLayout.SECTOR_SIZE) {
            "boot.img must contain at least one 512-byte sector"
        }
        val coreBytes = readCoreImage(plan)
        val expectedVentoyBytes = plan.partition2SectorCount * VentoyDiskLayout.SECTOR_SIZE
        val stagedVentoyDisk = stageVentoyDiskImage(expectedVentoyBytes)
        if (stagedVentoyDisk == null) {
            val ventoyBytes = payload.openVentoyDiskImage().use(::decompressedSize)
            require(ventoyBytes == expectedVentoyBytes) {
                "Ventoy disk image decompressed to $ventoyBytes bytes."
            }
        } else if (!secureBoot) {
            try {
                FileRawBlockDevice(stagedVentoyDisk).use { stagedDevice ->
                    VentoySecureBoot.disable(stagedDevice, 0L)
                }
            } catch (error: Throwable) {
                stagedVentoyDisk.delete()
                throw error
            }
        }
        return PreparedPayloads(
            coreBytes = coreBytes,
            stagedVentoyDisk = stagedVentoyDisk,
            secureBoot = secureBoot,
            secureBootPatchedInStage = !secureBoot && stagedVentoyDisk != null,
        )
    }

    private fun readCoreImage(plan: VentoyInstallPlan): ByteArray {
        val output = ByteArrayOutputStream(MBR_CORE_SECTOR_COUNT.toInt() * VentoyDiskLayout.SECTOR_SIZE)
        payload.openCoreImage().use { compressed ->
            XZInputStream(compressed).use { input ->
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val read = input.read(buffer)
                    if (read < 0) break
                    if (output.size().toLong() + read > MAX_CORE_IMAGE_BYTES) {
                        throw IllegalArgumentException(
                            "Ventoy core image decompressed to more than $MAX_CORE_IMAGE_BYTES bytes.",
                        )
                    }
                    output.write(buffer, 0, read)
                }
            }
        }
        val bytes = output.toByteArray()
        val coreBytes = bytes.size.toLong()
        when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> require(
                coreBytes == MBR_CORE_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE,
            ) { "Ventoy core image decompressed to $coreBytes bytes." }
            VentoyPartitionStyle.Gpt -> require(
                coreBytes >= GPT_CORE_SECTOR_COUNT * VentoyDiskLayout.SECTOR_SIZE,
            ) { "Ventoy core image decompressed to $coreBytes bytes." }
        }
        return bytes
    }

    private fun stageVentoyDiskImage(expectedBytes: Long): File? {
        val directory = scratchDir ?: return null
        var tempFile: File? = null
        return try {
            directory.mkdirs()
            val file = File.createTempFile("ventoy-disk-", ".img", directory)
            tempFile = file
            var size = 0L
            payload.openVentoyDiskImage().use { compressed ->
                XZInputStream(compressed).use { input ->
                    file.outputStream().use { output ->
                        val buffer = ByteArray(1024 * 1024)
                        while (true) {
                            val read = input.read(buffer)
                            if (read < 0) break
                            size += read
                            if (size > expectedBytes) {
                                throw IllegalArgumentException(
                                    "Ventoy disk image decompressed to more than $expectedBytes bytes.",
                                )
                            }
                            output.write(buffer, 0, read)
                        }
                    }
                }
            }
            require(size == expectedBytes) {
                "Ventoy disk image decompressed to $size bytes."
            }
            file
        } catch (error: IOException) {
            tempFile?.delete()
            if (error is FatalException) throw error
            null
        } catch (error: Throwable) {
            tempFile?.delete()
            throw error
        }
    }

    private fun decompressedSize(compressed: InputStream): Long =
        XZInputStream(compressed).use { input ->
            val buffer = ByteArray(1024 * 1024)
            var size = 0L
            while (true) {
                val read = input.read(buffer)
                if (read < 0) break
                size += read
            }
            size
        }

    private inner class PreparedPayloads(
        val coreBytes: ByteArray,
        private val stagedVentoyDisk: File?,
        val secureBoot: Boolean,
        val secureBootPatchedInStage: Boolean,
    ) : Closeable {
        private val recordedSecureBootPatches = mutableListOf<PayloadReplacement>()

        val secureBootPatches: List<PayloadReplacement>
            get() = recordedSecureBootPatches

        fun recordSecureBootPatches(patches: List<PayloadReplacement>) {
            recordedSecureBootPatches.clear()
            recordedSecureBootPatches += patches
        }

        fun openCoreImage(): InputStream = ByteArrayInputStream(coreBytes)

        fun openVentoyDiskImage(): InputStream {
            stagedVentoyDisk?.let { return it.inputStream() }
            val compressed = payload.openVentoyDiskImage()
            return try {
                XZInputStream(compressed)
            } catch (error: Throwable) {
                compressed.close()
                throw error
            }
        }

        override fun close() {
            stagedVentoyDisk?.delete()
        }
    }

    private fun zeroInstallAreas(device: RawBlockDevice) {
        val zeroLength = minOf(2L * 1024L * 1024L, device.sizeBytes)
        device.writeZeros(0, zeroLength)
        if (device.sizeBytes > zeroLength) {
            device.writeZeros(device.sizeBytes - zeroLength, zeroLength)
        }
    }

    private fun writePartitionLayout(device: RawBlockDevice, plan: VentoyInstallPlan) {
        when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> writeMbr(device, plan)
            VentoyPartitionStyle.Gpt -> {
                VentoyGpt.write(device, plan, random)
                val protectiveMbr = VentoyMbr.buildProtective(
                    bootImage = payload.bootImage(),
                    diskSizeBytes = device.sizeBytes,
                    random = random,
                )
                device.write(0, protectiveMbr)
            }
        }
    }

    private fun writeMbr(
        device: RawBlockDevice,
        plan: VentoyInstallPlan,
        preservedVentoyUuid: ByteArray? = null,
        preservedDiskSignature: ByteArray? = null,
        preservedExtraPartitionEntries: ByteArray? = null,
    ) {
        val mbr = VentoyMbr.build(
            bootImage = payload.bootImage(),
            plan = plan,
            random = random,
            preservedVentoyUuid = preservedVentoyUuid,
            preservedDiskSignature = preservedDiskSignature,
            preservedExtraPartitionEntries = preservedExtraPartitionEntries,
        )
        device.write(0, mbr)
    }

    private fun repairGptMetadata(
        device: RawBlockDevice,
        plan: VentoyInstallPlan,
        bootImage: ByteArray,
        preservedVentoyUuid: ByteArray,
        preservedDiskSignature: ByteArray,
    ) {
        require(plan.partitionStyle == VentoyPartitionStyle.Gpt)
        VentoyGpt.repair(device)
        device.write(
            0,
            VentoyMbr.buildProtective(
                bootImage = bootImage,
                diskSizeBytes = device.sizeBytes,
                random = random,
                preservedVentoyUuid = preservedVentoyUuid,
                preservedDiskSignature = preservedDiskSignature,
            ),
        )
    }

    private fun writeCoreImage(
        device: RawBlockDevice,
        plan: VentoyInstallPlan,
        prepared: PreparedPayloads,
        onProgress: (VentoyInstallProgress) -> Unit,
        preserveTail: Boolean = false,
    ) {
        val startSector: Long
        val sectorCount: Long
        val requireEndOfStream: Boolean
        when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> {
                startSector = 1
                sectorCount = MBR_CORE_SECTOR_COUNT
                requireEndOfStream = true
            }
            VentoyPartitionStyle.Gpt -> {
                startSector = VentoyDiskLayout.GPT_FIRST_USABLE_SECTOR
                sectorCount = GPT_CORE_SECTOR_COUNT
                requireEndOfStream = false
            }
        }
        // Stop before the preserved sectors. Restoring them after a write cannot
        // protect them from a disconnect or partial write during the update.
        val sectorsToWrite = if (preserveTail) CORE_TAIL_START_SECTOR - startSector else sectorCount
        val expectedBytes = sectorsToWrite * VentoyDiskLayout.SECTOR_SIZE
        if (plan.partitionStyle == VentoyPartitionStyle.Mbr) {
            // MBR core.img starts at LBA 1, which is part of VentoyMediaIdentity. Write LBA 1
            // first and refresh the retry identity immediately so a disconnect later in core.img
            // or VTOYEFI still recognizes the same drive on reconnect.
            val firstSectorBytes = VentoyDiskLayout.SECTOR_SIZE
            device.write(startSector * firstSectorBytes, prepared.coreBytes, 0, firstSectorBytes)
            onMediaMutated()
            onProgress(
                VentoyInstallProgress(
                    VentoyInstallStage.WritingBootloader,
                    firstSectorBytes.toLong(),
                    expectedBytes,
                ),
            )
            val remainingBytes = expectedBytes - firstSectorBytes
            if (remainingBytes > 0) {
                ByteArrayInputStream(
                    prepared.coreBytes,
                    firstSectorBytes,
                    prepared.coreBytes.size - firstSectorBytes,
                ).use { input ->
                    copyExactToDevice(
                        input = input,
                        device = device,
                        offset = (startSector + 1) * firstSectorBytes,
                        expectedBytes = remainingBytes,
                        stage = VentoyInstallStage.WritingBootloader,
                        onProgress = { progress ->
                            onProgress(
                                VentoyInstallProgress(
                                    progress.stage,
                                    progress.processedBytes + firstSectorBytes,
                                    expectedBytes,
                                ),
                            )
                        },
                        requireEndOfStream = requireEndOfStream && !preserveTail,
                    )
                }
            }
        } else {
            prepared.openCoreImage().use { input ->
                copyExactToDevice(
                    input = input,
                    device = device,
                    offset = startSector * VentoyDiskLayout.SECTOR_SIZE,
                    expectedBytes = expectedBytes,
                    stage = VentoyInstallStage.WritingBootloader,
                    onProgress = onProgress,
                    requireEndOfStream = requireEndOfStream && !preserveTail,
                )
            }
            device.write(GPT_CORE_PATCH_OFFSET, byteArrayOf(0x23))
        }
    }

    private fun writeVentoyDiskImage(
        device: RawBlockDevice,
        plan: VentoyInstallPlan,
        prepared: PreparedPayloads,
        onProgress: (VentoyInstallProgress) -> Unit,
    ) {
        val partitionBytes = plan.partition2SectorCount * VentoyDiskLayout.SECTOR_SIZE
        prepared.openVentoyDiskImage().use { input ->
            copyToDevice(
                input = input,
                device = device,
                offset = plan.partition2StartSector * VentoyDiskLayout.SECTOR_SIZE,
                maxBytes = partitionBytes,
                expectedBytes = partitionBytes,
                stage = VentoyInstallStage.WritingVentoyPayload,
                onProgress = onProgress,
            )
        }
        if (!prepared.secureBoot && !prepared.secureBootPatchedInStage) {
            val partitionBaseOffset = plan.partition2StartSector * VentoyDiskLayout.SECTOR_SIZE
            val recorder = PatchRecordingRawBlockDevice(device, partitionBaseOffset)
            VentoySecureBoot.disable(recorder, plan.partition2StartSector)
            prepared.recordSecureBootPatches(recorder.patches)
        }
    }

    private fun copyToDevice(
        input: InputStream,
        device: RawBlockDevice,
        offset: Long,
        maxBytes: Long,
        expectedBytes: Long,
        stage: VentoyInstallStage,
        onProgress: (VentoyInstallProgress) -> Unit,
    ) {
        val buffer = ByteArray(1024 * 1024)
        var written = 0L
        while (written < maxBytes) {
            val requested = minOf(buffer.size.toLong(), maxBytes - written).toInt()
            val read = readUpTo(input, buffer, requested)
            if (read == 0) break
            device.write(offset + written, buffer, 0, read)
            written += read
            onProgress(VentoyInstallProgress(stage, written, expectedBytes))
        }
        if (written == maxBytes && input.read() >= 0) {
            throw IllegalStateException("Ventoy payload exceeds reserved disk area.")
        }
        require(written == expectedBytes) {
            "Ventoy payload decompressed to $written bytes; expected $expectedBytes bytes."
        }
    }

    private fun copyExactToDevice(
        input: InputStream,
        device: RawBlockDevice,
        offset: Long,
        expectedBytes: Long,
        stage: VentoyInstallStage,
        onProgress: (VentoyInstallProgress) -> Unit,
        requireEndOfStream: Boolean,
    ) {
        val buffer = ByteArray(1024 * 1024)
        var written = 0L
        while (written < expectedBytes) {
            val requested = minOf(buffer.size.toLong(), expectedBytes - written).toInt()
            val read = readUpTo(input, buffer, requested)
            require(read > 0) {
                "Ventoy payload decompressed to $written bytes; expected at least $expectedBytes bytes."
            }
            device.write(offset + written, buffer, 0, read)
            written += read
            onProgress(VentoyInstallProgress(stage, written, expectedBytes))
        }
        if (requireEndOfStream) {
            require(input.read() < 0) {
                "Ventoy payload exceeds its reserved disk area."
            }
        }
    }

    private fun readUpTo(input: InputStream, buffer: ByteArray, maxBytes: Int): Int {
        var total = 0
        while (total < maxBytes) {
            val read = input.read(buffer, total, maxBytes - total)
            if (read <= 0) break
            total += read
        }
        return total
    }

    private fun verifyPartitionLayout(device: RawBlockDevice, plan: VentoyInstallPlan) {
        when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> verifyMbr(device, plan)
            VentoyPartitionStyle.Gpt -> verifyGpt(device, plan)
        }
    }

    private fun verifyWrittenPayloads(
        device: RawBlockDevice,
        plan: VentoyInstallPlan,
        prepared: PreparedPayloads,
        onProgress: (VentoyInstallProgress) -> Unit,
        preservedCoreTail: ByteArray? = null,
    ) {
        val coreStartSector = when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> 1L
            VentoyPartitionStyle.Gpt -> VentoyDiskLayout.GPT_FIRST_USABLE_SECTOR
        }
        val coreSectorCount = when (plan.partitionStyle) {
            VentoyPartitionStyle.Mbr -> MBR_CORE_SECTOR_COUNT
            VentoyPartitionStyle.Gpt -> GPT_CORE_SECTOR_COUNT
        }
        val coreBytes = coreSectorCount * VentoyDiskLayout.SECTOR_SIZE
        val ventoyBytes = plan.partition2SectorCount * VentoyDiskLayout.SECTOR_SIZE
        val totalBytes = coreBytes + ventoyBytes
        prepared.openCoreImage().use { input ->
            verifyPayloadStream(
                input = input,
                device = device,
                offset = coreStartSector * VentoyDiskLayout.SECTOR_SIZE,
                expectedBytes = coreBytes,
                requireEndOfStream = plan.partitionStyle == VentoyPartitionStyle.Mbr,
                patchedByteOffset = if (plan.partitionStyle == VentoyPartitionStyle.Gpt) {
                    GPT_CORE_PATCH_OFFSET -
                        coreStartSector * VentoyDiskLayout.SECTOR_SIZE
                } else {
                    null
                },
                replacements = listOfNotNull(
                    preservedCoreTail?.let { bytes ->
                        PayloadReplacement(
                            byteOffset = CORE_TAIL_START_SECTOR *
                                VentoyDiskLayout.SECTOR_SIZE -
                                coreStartSector * VentoyDiskLayout.SECTOR_SIZE,
                            bytes = bytes,
                        )
                    },
                ),
            ) { verified ->
                onProgress(
                    VentoyInstallProgress(
                        VentoyInstallStage.Verifying,
                        verified,
                        totalBytes,
                    ),
                )
            }
        }
        prepared.openVentoyDiskImage().use { input ->
            verifyPayloadStream(
                input = input,
                device = device,
                offset = plan.partition2StartSector * VentoyDiskLayout.SECTOR_SIZE,
                expectedBytes = ventoyBytes,
                requireEndOfStream = true,
                replacements = prepared.secureBootPatches,
            ) { verified ->
                onProgress(
                    VentoyInstallProgress(
                        VentoyInstallStage.Verifying,
                        coreBytes + verified,
                        totalBytes,
                    ),
                )
            }
        }
        if (!prepared.secureBoot) {
            check(VentoySecureBoot.isEnabled(device, plan.partition2StartSector) == false) {
                "VTOYEFI still reports Secure Boot enabled after writing."
            }
        }
    }

    private fun verifyPayloadStream(
        input: InputStream,
        device: RawBlockDevice,
        offset: Long,
        expectedBytes: Long,
        requireEndOfStream: Boolean,
        patchedByteOffset: Long? = null,
        replacements: List<PayloadReplacement> = emptyList(),
        onProgress: (Long) -> Unit,
    ) {
        val expected = ByteArray(1024 * 1024)
        val actual = ByteArray(1024 * 1024)
        var verified = 0L
        while (verified < expectedBytes) {
            val requested = minOf(expected.size.toLong(), expectedBytes - verified).toInt()
            val read = readUpTo(input, expected, requested)
            require(read > 0) {
                "Ventoy payload decompressed to $verified bytes during verification; " +
                    "expected at least $expectedBytes bytes."
            }
            if (patchedByteOffset != null && patchedByteOffset in verified until verified + read) {
                expected[(patchedByteOffset - verified).toInt()] = 0x23
            }
            for (replacement in replacements) {
                val replacementEnd = replacement.byteOffset + replacement.bytes.size
                val overlapStart = maxOf(verified, replacement.byteOffset)
                val overlapEnd = minOf(verified + read, replacementEnd)
                if (overlapStart < overlapEnd) {
                    replacement.bytes.copyInto(
                        destination = expected,
                        destinationOffset = (overlapStart - verified).toInt(),
                        startIndex = (overlapStart - replacement.byteOffset).toInt(),
                        endIndex = (overlapEnd - replacement.byteOffset).toInt(),
                    )
                }
            }
            device.read(offset + verified, actual, 0, read)
            for (index in 0 until read) {
                if (expected[index] != actual[index]) {
                    throw VentoyVerificationFailedException(offset + verified + index)
                }
            }
            verified += read
            onProgress(verified)
        }
        if (requireEndOfStream) {
            require(input.read() < 0) {
                "Ventoy payload exceeds its verified disk area."
            }
        }
    }

    private fun verifyMbr(device: RawBlockDevice, plan: VentoyInstallPlan) {
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        require(VentoyMbr.hasBootSignature(mbr)) { "Missing MBR boot signature after install." }

        val entries = VentoyMbr.parse(mbr)
        require(entries[0].active == 0x80) { "Ventoy data partition is not active." }
        require(entries[0].type == VentoyDiskLayout.PARTITION1_TYPE) { "Ventoy data partition type mismatch." }
        require(entries[0].startSector == plan.partition1StartSector) { "Ventoy data partition start mismatch." }
        require(entries[0].sectorCount == plan.partition1SectorCount) { "Ventoy data partition size mismatch." }
        require(entries[1].type == VentoyDiskLayout.PARTITION2_TYPE) { "VTOYEFI partition type mismatch." }
        require(entries[1].startSector == plan.partition2StartSector) { "VTOYEFI partition start mismatch." }
        require(entries[1].sectorCount == plan.partition2SectorCount) { "VTOYEFI partition size mismatch." }
    }

    private fun verifyGpt(device: RawBlockDevice, plan: VentoyInstallPlan) {
        val mbr = device.readBytes(0, VentoyDiskLayout.SECTOR_SIZE)
        require(VentoyMbr.isProtective(mbr, device.sizeBytes)) {
            "Protective MBR is invalid."
        }

        val gpt = VentoyGpt.read(device)
        require(gpt.partition1.startSector == plan.partition1StartSector) {
            "Ventoy data partition start mismatch."
        }
        require(gpt.partition1.sectorCount == plan.partition1SectorCount) {
            "Ventoy data partition size mismatch."
        }
        require(gpt.partition2.startSector == plan.partition2StartSector) {
            "VTOYEFI partition start mismatch."
        }
        require(gpt.partition2.sectorCount == plan.partition2SectorCount) {
            "VTOYEFI partition size mismatch."
        }
        require(gpt.partition2.attributes == Long.MIN_VALUE) {
            "VTOYEFI GPT metadata mismatch."
        }
    }

    private companion object {
        const val GPT_CORE_PATCH_OFFSET = 17908L
        const val CORE_TAIL_START_SECTOR = 2040L
        const val CORE_TAIL_SECTOR_COUNT = 8
        const val MBR_CORE_SECTOR_COUNT = 2047L
        const val GPT_CORE_SECTOR_COUNT = 2014L
        const val MAX_CORE_IMAGE_BYTES = 2L * 1024L * 1024L
    }

    private data class PayloadReplacement(
        val byteOffset: Long,
        val bytes: ByteArray,
    )

    /**
     * Records the exact byte diffs applied while disabling Secure Boot directly on the drive so
     * the subsequent verification pass still validates every byte of the 32 MiB VTOYEFI partition
     * against the original payload stream plus only those intentional diffs.
     */
    private class PatchRecordingRawBlockDevice(
        private val delegate: RawBlockDevice,
        private val partitionBaseOffset: Long,
    ) : RawBlockDevice {
        override val sizeBytes: Long get() = delegate.sizeBytes
        override val blockSize: Int get() = delegate.blockSize

        private val recorded = mutableListOf<PayloadReplacement>()
        val patches: List<PayloadReplacement> get() = recorded

        override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
            delegate.read(offset, destination, destinationOffset, length)
        }

        override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
            require(offset >= partitionBaseOffset) {
                "Secure Boot patch write offset $offset is before partition base $partitionBaseOffset."
            }
            if (length == 0) {
                delegate.write(offset, source, sourceOffset, length)
                return
            }
            val before = ByteArray(length)
            delegate.read(offset, before, 0, length)
            delegate.write(offset, source, sourceOffset, length)
            var index = 0
            while (index < length) {
                if (before[index] == source[sourceOffset + index]) {
                    index++
                    continue
                }
                val start = index
                while (index < length && before[index] != source[sourceOffset + index]) {
                    index++
                }
                recorded += PayloadReplacement(
                    byteOffset = (offset - partitionBaseOffset) + start,
                    bytes = source.copyOfRange(sourceOffset + start, sourceOffset + index),
                )
            }
        }

        override fun flush() {
            delegate.flush()
        }
    }

    private class FileRawBlockDevice(file: File) : RawBlockDevice, Closeable {
        private val raf = RandomAccessFile(file, "rw")
        override val sizeBytes: Long = raf.length()
        override val blockSize: Int = VentoyDiskLayout.SECTOR_SIZE

        override fun read(offset: Long, destination: ByteArray, destinationOffset: Int, length: Int) {
            raf.seek(offset)
            raf.readFully(destination, destinationOffset, length)
        }

        override fun write(offset: Long, source: ByteArray, sourceOffset: Int, length: Int) {
            raf.seek(offset)
            raf.write(source, sourceOffset, length)
        }

        override fun close() {
            raf.close()
        }
    }
}
