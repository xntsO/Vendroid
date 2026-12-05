package io.github.xntso.vendroid.ventoy

class Fat16Reader(
    private val device: RawBlockDevice,
    private val partitionStartSector: Long,
) {
    internal val partitionOffsetBytes = partitionStartSector * VentoyDiskLayout.SECTOR_SIZE
    private val bootSector = device.readBytes(partitionOffsetBytes, VentoyDiskLayout.SECTOR_SIZE)
    internal val bytesPerSector = bootSector.readUInt16Le(11)
    internal val sectorsPerCluster = bootSector[13].toInt() and 0xff
    internal val reservedSectorCount = bootSector.readUInt16Le(14)
    internal val numberOfFats = bootSector[16].toInt() and 0xff
    internal val rootEntryCount = bootSector.readUInt16Le(17)
    internal val totalSectors = bootSector.readUInt16Le(19).takeIf { it != 0 }?.toLong()
        ?: bootSector.readUInt32Le(32)
    internal val fatSizeSectors = bootSector.readUInt16Le(22)
    internal val rootDirSectors = ((rootEntryCount * 32) + bytesPerSector - 1) / bytesPerSector
    internal val firstFatSector = reservedSectorCount
    internal val firstRootDirSector = reservedSectorCount + numberOfFats * fatSizeSectors
    internal val firstDataSector = firstRootDirSector + rootDirSectors
    internal val clusterBytes = sectorsPerCluster * bytesPerSector
    internal val totalDataClusters = ((totalSectors - firstDataSector) / sectorsPerCluster).toInt()

    init {
        require(bytesPerSector == VentoyDiskLayout.SECTOR_SIZE) { "Only 512-byte FAT16 sectors are supported" }
        require(sectorsPerCluster > 0) { "Invalid FAT16 sectors per cluster" }
        require(numberOfFats > 0) { "Invalid FAT16 FAT count" }
        require(fatSizeSectors > 0) { "Invalid FAT16 FAT size" }
        require(totalSectors > firstDataSector) { "Invalid FAT16 layout" }
    }

    fun readText(path: String): String? =
        readFile(path)?.decodeToString()?.trimEnd('\u0000', '\r', '\n', ' ')

    fun fileExists(path: String): Boolean {
        val entry = findEntry(path) ?: return false
        return !entry.isDirectory
    }

    fun listDirectory(path: String): List<String>? {
        val dir = loadDirectory(path) ?: return null
        return dir.entries.map { it.longName ?: it.shortDisplayName() }
    }

    fun readFile(path: String): ByteArray? {
        val entry = findEntry(path) ?: return null
        if (entry.isDirectory) return null
        return readClusterChain(entry.firstCluster, entry.size.toInt()).copyOf(entry.size.toInt())
    }

    internal fun findEntry(path: String): FatDirectoryEntry? {
        val parts = path.trim('/').split('/').filter { it.isNotBlank() }
        if (parts.isEmpty()) return null

        var directory = readRootDirectory().entries
        parts.forEachIndexed { index, part ->
            val entry = directory.firstOrNull { it.matches(part) } ?: return null
            if (index == parts.lastIndex) return entry
            if (!entry.isDirectory) return null
            directory = readSubdirectory(entry.firstCluster).entries
        }
        return null
    }

    internal fun loadDirectory(path: String): LoadedDirectory? {
        val parts = path.trim('/').split('/').filter { it.isNotBlank() }
        var current = readRootDirectory()
        for (part in parts) {
            val entry = current.entries.firstOrNull { it.matches(part) } ?: return null
            if (!entry.isDirectory) return null
            current = readSubdirectory(entry.firstCluster)
        }
        return current
    }

    internal fun writeDirectory(directory: LoadedDirectory) {
        if (directory.clusters == null) {
            device.write(
                partitionOffsetBytes + firstRootDirSector.toLong() * bytesPerSector,
                directory.rawBytes,
            )
            return
        }
        directory.clusters.forEachIndexed { index, cluster ->
            val sourceOffset = index * clusterBytes
            if (sourceOffset >= directory.rawBytes.size) return@forEachIndexed
            val length = minOf(clusterBytes, directory.rawBytes.size - sourceOffset)
            val sector = firstDataSector + (cluster - 2).toLong() * sectorsPerCluster
            device.write(
                partitionOffsetBytes + sector * bytesPerSector,
                directory.rawBytes,
                sourceOffset,
                length,
            )
        }
    }

    internal fun readFatTable(): ByteArray =
        device.readBytes(
            partitionOffsetBytes + firstFatSector.toLong() * bytesPerSector,
            fatSizeSectors * bytesPerSector,
        )

    internal fun writeFatTables(fatBytes: ByteArray) {
        require(fatBytes.size == fatSizeSectors * bytesPerSector) {
            "FAT table buffer size mismatch"
        }
        for (fatIndex in 0 until numberOfFats) {
            val sector = firstFatSector.toLong() + fatIndex.toLong() * fatSizeSectors
            device.write(partitionOffsetBytes + sector * bytesPerSector, fatBytes)
        }
    }

    internal fun freeClusterChain(fatBytes: ByteArray, firstCluster: Int) {
        if (firstCluster < 2) return
        val maxCluster = (fatBytes.size / 2) - 1
        var cluster = firstCluster
        var steps = 0
        val maxSteps = maxOf(totalDataClusters, 1)
        while (cluster in 2..maxCluster && cluster < FAT16_EOC_MIN && steps < maxSteps) {
            val next = fatBytes.readUInt16Le(cluster * 2)
            fatBytes.writeUInt16Le(cluster * 2, 0)
            if (next == cluster) break
            cluster = next
            steps++
        }
    }

    private fun readRootDirectory(): LoadedDirectory {
        val bytes = device.readBytes(
            partitionOffsetBytes + firstRootDirSector.toLong() * bytesPerSector,
            rootDirSectors * bytesPerSector,
        )
        return LoadedDirectory(
            clusters = null,
            rawBytes = bytes,
            entries = parseDirectoryEntries(bytes),
        )
    }

    private fun readSubdirectory(firstCluster: Int): LoadedDirectory {
        val clusters = collectClusterChain(firstCluster)
        val rawBytes = ByteArray(clusters.size * clusterBytes)
        clusters.forEachIndexed { index, cluster ->
            val chunk = readCluster(cluster)
            chunk.copyInto(rawBytes, index * clusterBytes)
        }
        return LoadedDirectory(
            clusters = clusters,
            rawBytes = rawBytes,
            entries = parseDirectoryEntries(rawBytes),
        )
    }

    private fun parseDirectoryEntries(bytes: ByteArray): List<FatDirectoryEntry> {
        val entries = mutableListOf<FatDirectoryEntry>()
        val pendingLfn = mutableListOf<PendingLfnEntry>()
        var expectedOrdinal = 0
        var expectedChecksum = -1

        var offset = 0
        while (offset + 32 <= bytes.size) {
            val first = bytes[offset].toInt() and 0xff
            if (first == 0x00) break
            if (first == 0xE5) {
                pendingLfn.clear()
                expectedOrdinal = 0
                expectedChecksum = -1
                offset += 32
                continue
            }

            val attributes = bytes[offset + 11].toInt() and 0xff
            if (attributes == LFN_ATTRIBUTE) {
                val ordinal = first and 0x1F
                val isLast = (first and 0x40) != 0
                val checksum = bytes[offset + 13].toInt() and 0xff
                val firstClusterLo = bytes.readUInt16Le(offset + 26)
                if (firstClusterLo == 0 && ordinal in 1..20) {
                    val chars = extractLfnChars(bytes, offset)
                    if (isLast) {
                        pendingLfn.clear()
                        pendingLfn += PendingLfnEntry(offset, chars)
                        expectedOrdinal = ordinal
                        expectedChecksum = checksum
                    } else if (pendingLfn.isNotEmpty() &&
                        ordinal == expectedOrdinal - 1 &&
                        checksum == expectedChecksum
                    ) {
                        pendingLfn += PendingLfnEntry(offset, chars)
                        expectedOrdinal = ordinal
                    } else {
                        pendingLfn.clear()
                        expectedOrdinal = 0
                        expectedChecksum = -1
                    }
                } else {
                    pendingLfn.clear()
                    expectedOrdinal = 0
                    expectedChecksum = -1
                }
                offset += 32
                continue
            }

            val shortChecksum = shortNameChecksum(bytes, offset)
            val lfnValid = pendingLfn.isNotEmpty() &&
                expectedOrdinal == 1 &&
                expectedChecksum == shortChecksum
            val longName = if (lfnValid) {
                buildString {
                    for (index in pendingLfn.lastIndex downTo 0) {
                        append(pendingLfn[index].chars)
                    }
                }
            } else {
                null
            }
            val lfnOffsets = if (lfnValid) pendingLfn.map { it.offset } else emptyList()
            pendingLfn.clear()
            expectedOrdinal = 0
            expectedChecksum = -1

            // Skip volume labels (attribute 0x08 without directory bit).
            if ((attributes and VOLUME_LABEL_ATTRIBUTE) == 0) {
                val rawName = bytes.copyOfRange(offset, offset + 11)
                val firstCluster = bytes.readUInt16Le(offset + 26)
                val size = bytes.readUInt32Le(offset + 28)
                entries += FatDirectoryEntry(
                    rawName = rawName,
                    longName = longName,
                    attributes = attributes,
                    firstCluster = firstCluster,
                    size = size,
                    entryOffset = offset,
                    lfnOffsets = lfnOffsets,
                )
            }
            offset += 32
        }
        return entries
    }

    private fun extractLfnChars(bytes: ByteArray, offset: Int): String {
        val builder = StringBuilder(13)
        for (relative in LFN_CHAR_OFFSETS) {
            val code = bytes.readUInt16Le(offset + relative)
            if (code == 0x0000 || code == 0xFFFF) break
            builder.append(code.toChar())
        }
        return builder.toString()
    }

    private fun collectClusterChain(firstCluster: Int): List<Int> {
        if (firstCluster < 2) return emptyList()
        val clusters = ArrayList<Int>()
        val visited = HashSet<Int>()
        var cluster = firstCluster
        val maxSteps = maxOf(totalDataClusters, 1)
        while (cluster in 2 until FAT16_EOC_MIN && clusters.size < maxSteps && visited.add(cluster)) {
            clusters += cluster
            cluster = readFatEntry(cluster)
        }
        return clusters
    }

    private fun readClusterChain(firstCluster: Int, maxBytes: Int): ByteArray {
        if (firstCluster < 2 || maxBytes <= 0) return ByteArray(0)
        val result = ArrayList<ByteArray>()
        val visited = HashSet<Int>()
        var cluster = firstCluster
        var total = 0
        val maxSteps = maxOf(totalDataClusters, 1)

        while (cluster in 2 until FAT16_EOC_MIN && result.size < maxSteps && visited.add(cluster)) {
            val bytes = readCluster(cluster)
            result += bytes
            total += bytes.size
            if (total >= maxBytes) break
            cluster = readFatEntry(cluster)
        }

        val output = ByteArray(total.coerceAtMost(maxBytes))
        var offset = 0
        for (chunk in result) {
            val copyLength = minOf(chunk.size, output.size - offset)
            if (copyLength <= 0) break
            chunk.copyInto(output, offset, 0, copyLength)
            offset += copyLength
        }
        return output
    }

    private fun readCluster(cluster: Int): ByteArray {
        val sector = firstDataSector + (cluster - 2).toLong() * sectorsPerCluster
        return device.readBytes(partitionOffsetBytes + sector * bytesPerSector, clusterBytes)
    }

    private fun readFatEntry(cluster: Int): Int {
        val offset = partitionOffsetBytes + firstFatSector.toLong() * bytesPerSector + cluster * 2L
        return device.readBytes(offset, 2).readUInt16Le(0)
    }

    internal data class LoadedDirectory(
        val clusters: List<Int>?,
        val rawBytes: ByteArray,
        val entries: List<FatDirectoryEntry>,
    )

    internal data class FatDirectoryEntry(
        val rawName: ByteArray,
        val longName: String?,
        val attributes: Int,
        val firstCluster: Int,
        val size: Long,
        val entryOffset: Int,
        val lfnOffsets: List<Int>,
    ) {
        val isDirectory: Boolean
            get() = attributes and 0x10 != 0

        fun matches(pathPart: String): Boolean =
            (longName != null && longName.equals(pathPart, ignoreCase = true)) ||
                shortDisplayName().equals(pathPart, ignoreCase = true)

        fun shortDisplayName(): String {
            val normalized = rawName.copyOf()
            if ((normalized[0].toInt() and 0xff) == 0x05) {
                normalized[0] = 0xE5.toByte()
            }
            val text = normalized.decodeToString()
            val base = text.substring(0, 8).trimEnd(' ')
            val extension = text.substring(8, 11).trimEnd(' ')
            return if (extension.isBlank()) base else "$base.$extension"
        }
    }

    private data class PendingLfnEntry(
        val offset: Int,
        val chars: String,
    )

    internal companion object {
        const val DELETED_ENTRY_MARKER: Byte = 0xE5.toByte()
        private const val LFN_ATTRIBUTE = 0x0F
        private const val VOLUME_LABEL_ATTRIBUTE = 0x08
        private const val FAT16_EOC_MIN = 0xFFF8
        private val LFN_CHAR_OFFSETS = intArrayOf(1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30)

        internal fun shortNameChecksum(bytes: ByteArray, offset: Int = 0): Int {
            var sum = 0
            for (index in 0 until 11) {
                sum = (((sum and 1) shl 7) or (sum ushr 1)) + (bytes[offset + index].toInt() and 0xff)
                sum = sum and 0xff
            }
            return sum
        }
    }
}
