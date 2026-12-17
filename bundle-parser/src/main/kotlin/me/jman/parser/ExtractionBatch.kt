package me.jman.parser

import java.io.File
import java.nio.file.Files
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

/** One dispatch per format and observed SHA-256 across the current and history queues. */
internal class ExtractionBatch(directory: File? = null) : AutoCloseable {
    // Only successful inventories need disk space. Allocate it inside the guarded
    // write so an unavailable temp directory cannot stop local queue maintenance.
    private val storage = lazy { directory ?: Files.createTempDirectory("catalog-batch-").toFile() }
    val downloads = RuntimeResultCache()
    private val dispatched = ConcurrentHashMap.newKeySet<String>()
    private val outcomes = ConcurrentHashMap<String, String>()
    private val failures = ConcurrentHashMap<String, RuntimeResult>()

    // Called under the artifact lock. A checkpoint from another release must
    // not replace a completed inspection, even after eviction from the LRU.
    fun previous(family: String, hash: String): RuntimeResult? {
        val key = "$family:$hash"
        if (key !in dispatched) return null
        failures[key]?.let { return it }
        val digest = outcomes[key]
        if (digest != null) {
            val bytes = try { File(storage.value, digest).readBytes() } catch (_: java.io.IOException) { null }
                catch (_: SecurityException) { null }
            if (bytes != null && sha256(bytes) == digest)
                return Json.decodeFromString<RuntimeResult>(bytes.decodeToString())
            Logger.warning("Could not restore the inspection result for this refresh")
        }
        return RuntimeResult(null, "duplicate_extraction_deferred", hash)
    }

    fun inspect(family: String, hash: String, extract: () -> RuntimeResult): RuntimeResult {
        previous(family, hash)?.let { return it }
        val key = "$family:$hash"
        dispatched.add(key)
        val result = extract()
        // Keep compact verdicts and attempts even if temporary storage disappears.
        // Each release resolves its own embedded metadata after inspection.
        if (result.patches == null) {
            failures[key] = result.copy(embeddedMetadata = emptyList())
            return result
        }
        // Large verified inventories stay on disk after eviction from the memory LRU.
        try {
            val bytes = Json.encodeToString(result).encodeToByteArray()
            val digest = sha256(bytes)
            atomicWriteBytes(File(storage.value, digest), bytes)
            outcomes[key] = digest
        } catch (error: Exception) {
            if (error !is java.io.IOException && error !is SecurityException) throw error
            Logger.warning("Could not save the inspection result for this refresh")
        }
        return result
    }

    override fun close() {
        if (!storage.isInitialized()) return
        val directory = storage.value
        outcomes.values.forEach { cleanupWorkerFiles { Files.deleteIfExists(File(directory, it).toPath()) } }
        cleanupWorkerFiles { Files.deleteIfExists(directory.toPath()) }
    }
}

/** Queueing behind another download, inspection or support library consumes the same budget. */
internal inline fun <T> ReentrantLock.withDeadline(deadline: Long?, action: () -> T): T {
    if (deadline == null) lockInterruptibly() else {
        val remaining = deadline - System.nanoTime()
        if (remaining <= 0 || !tryLock(remaining, TimeUnit.NANOSECONDS))
            throw java.net.SocketTimeoutException("Bundle extraction deadline exceeded")
    }
    return try { action() } finally { unlock() }
}
