package me.jman.parser

import java.io.File
import java.io.IOException
import java.util.jar.JarFile
import kotlinx.serialization.json.*

internal data class EmbeddedPatchMetadata(val version: String?, val patches: JsonArray)

/** A shared rejection only pauses a release if its own metadata lookup completed. */
internal fun RuntimeResult.withEmbeddedMetadata(artifact: File): RuntimeResult {
    var retry = false
    val metadata = embeddedPatchMetadata(artifact) { retry = true }
    return copy(embeddedMetadata = metadata, terminal = terminal && !retry)
}

/** Published JSON can describe an unsupported archive, but cannot verify its runtime inventory. */
internal fun embeddedPatchMetadata(artifact: File, onReadFailure: () -> Unit = {}): List<EmbeddedPatchMetadata> = try {
    JarFile(artifact).use { archive ->
        buildList {
            for (name in listOf("patches-list.json", "patches.json")) {
                val entry = archive.getJarEntry(name) ?: continue
                val maximum = 1024 * 1024
                if (entry.size > maximum) continue
                val payload = try {
                    val bytes = archive.getInputStream(entry).use { it.readNBytes(maximum + 1) }
                    if (bytes.size > maximum) continue
                    bytes.decodeToString(throwOnInvalidSequence = true)
                } catch (_: SecurityException) {
                    // The archive opened, but JarFile rejected a signed entry. Discard
                    // its metadata without reopening the rejection for identical bytes.
                    clear()
                    break
                } catch (error: IOException) {
                    if (error.retryableArchiveRead()) {
                        if (hasInvalidSignedManifest(artifact)) {
                            clear()
                            break
                        }
                        onReadFailure()
                    }
                    continue
                }
                val value = runCatching { Json.parseToJsonElement(payload) }.getOrNull() ?: continue
                val version = (value as? JsonObject)?.get("version")
                if (version != null && (version !is JsonPrimitive || !version.isString)) continue
                val patches = runCatching { convertPatchMetadataPayload(payload) }.getOrNull() ?: continue
                add(EmbeddedPatchMetadata(version?.content, patches))
                if (version == null) break
            }
        }
    }
} catch (error: Exception) {
    if (error.retryableArchiveRead()) onReadFailure()
    emptyList()
}

internal fun embeddedFallbackPatches(metadata: List<EmbeddedPatchMetadata>, version: String): JsonArray? =
    metadata.firstOrNull { it.version == null || versionsMatch(it.version, version) }?.patches
