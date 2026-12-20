package me.jman.parser

import java.io.File
import java.io.IOException
import java.nio.charset.CharacterCodingException
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.decodeFromJsonElement

private const val EMPTY_JVM_COMPLETENESS = 2
internal const val AUDITED_EXPORT_COMPLETENESS = 6
private val exportFamilies = setOf("Morphe:V1", "ReVanced:v21", "ReVanced:v22")

private val primitiveArrayTypes = setOf(
    "kotlin.BooleanArray", "kotlin.ByteArray", "kotlin.CharArray", "kotlin.DoubleArray",
    "kotlin.FloatArray", "kotlin.IntArray", "kotlin.LongArray", "kotlin.ShortArray"
)

private fun shadowedReseamDefault(option: JsonObject): Boolean {
    // A null active getter let an inactive getter supply a value of another type.
    val value = option["default"] ?: return false
    if (value == JsonNull) return false
    val scalar = value as? JsonPrimitive
    return when ((option["type"] as? JsonPrimitive)?.content) {
        "string", "path" -> scalar?.isString != true
        "bool", "boolean" -> scalar == null || scalar.isString || scalar.booleanOrNull == null
        "int", "integer", "long" -> scalar == null || scalar.isString || scalar.content.toLongOrNull() == null
        "float", "double", "number" -> scalar == null || scalar.isString ||
            scalar.content.toDoubleOrNull() == null || scalar.content.toLongOrNull() != null
        "string_list" -> value !is JsonArray
        else -> false
    }
}

private fun hasNamedJvmExports(family: String, patches: JsonArray): Boolean =
    family in exportFamilies && patches.any {
        !((it as? JsonObject)?.get("name") as? JsonPrimitive)?.contentOrNull.isNullOrBlank()
    }

// V4 could pair a missing named export with another identical export. V5 could
// miss runtime-specific subtypes or record a named singleton as an unnamed helper,
// even in lists with no public patches. Recheck once without deleting stored lists.
internal fun needsExportAudit(family: String, patches: JsonArray, version: Int): Boolean =
    (version == 4 && hasNamedJvmExports(family, patches)) || (version == 5 && family in exportFamilies)

private fun hasLegacyOptionMetadata(family: String, patches: JsonArray, runtime: String?): Boolean {
    val morphe = family == "Morphe:V1"
    val reseam = family == "Reseam" && runtime == LEGACY_RESEAM_RUNTIME
    if (!morphe && !reseam && family != "ReVanced:v21" && family != "ReVanced:v22") return false
    // Patcher 21.1 copies key into name. Patcher 22 uses name alone for the same .rvp format.
    val nameAliasesKey = family == "ReVanced:v22" && runtime == "app.revanced:revanced-patcher:21.1.0-dev.5"
    for (patch in patches) {
        val options = (patch as? JsonObject)?.get("options") as? JsonArray ?: continue
        for (entry in options) {
            val option = entry as? JsonObject ?: continue
            if (reseam) {
                if (shadowedReseamDefault(option)) return true
                continue
            }
            val name = option["name"] as? JsonPrimitive
            if (!morphe && name?.isString == true) {
                if (name.content.isBlank()) return true
                if (nameAliasesKey && "key" !in option && "title" !in option) return true
            }
            val type = (option["type"] as? JsonPrimitive)?.content.orEmpty().removeSuffix("?")
            val collection = morphe && (type.startsWith("kotlin.collections.") || type.startsWith("kotlin.Array<"))
            if (!collection && type !in primitiveArrayTypes) continue
            if ((option["default"] as? JsonPrimitive)?.isString == true) return true
            val choices = option["values"] as? JsonObject ?: continue
            if (choices.values.any { it is JsonPrimitive && it.isString }) return true
        }
    }
    return false
}

internal fun unclassifiedMorpheExport(patch: kotlinx.serialization.json.JsonElement): Boolean {
    val row = patch as? JsonObject ?: return false
    return (row["name"] as? JsonPrimitive)?.contentOrNull.isNullOrBlank() &&
        row["loader_excluded"] != JsonPrimitive(true)
}

/** Recheck older option encodings and mixed Morphe inventories without invalidating healthy checkpoints. */
internal fun hasCurrentPatchCompleteness(
    family: String, patches: JsonArray, version: Int, runtime: String? = null
): Boolean {
    if (version < 5 && hasLegacyOptionMetadata(family, patches, runtime)) return false
    if (family == "Morphe:V1" && patches.any(::unclassifiedMorpheExport)) return false
    // All remaining Morphe thresholds are at most 4, including empty inventories.
    if (family == "Morphe:V1" && version >= 4) return true
    return version >= when {
        family == "Reseam" -> 1
        family == "Morphe:V1" && patches.any {
            ((it as? JsonObject)?.get("name") as? JsonPrimitive)?.contentOrNull.isNullOrBlank()
        } -> 4
        patches.isEmpty() -> EMPTY_JVM_COMPLETENESS
        else -> 0
    }
}

/** Ownership of exact bytes is independent of eligibility to seed the extraction cache. */
internal data class InventoryBinding(
    val fileHash: String, val listHash: String, val embeddedCount: Int? = null,
    val emptyJvmVersion: Int? = null, val requireAuditedExports: Boolean = false,
    val unattributed: Boolean = false, val unclassifiedMorphe: Boolean = false
) {
    val obsoleteEmpty: Boolean get() = emptyJvmVersion != null && emptyJvmVersion < EMPTY_JVM_COMPLETENESS
}

internal class CheckpointBytes(private val bytes: ByteArray) {
    val digest by lazy(LazyThreadSafetyMode.NONE) { sha256(bytes) }
    fun decode() = decodePatchList(bytes)
}

internal fun ExtractionRecord.inventoryBinding(
    bundle: ParsedBundle, list: LocalPatchesFile, checkpoint: CheckpointBytes
): InventoryBinding? {
    if (version != bundle.version || download_url != bundle.downloadUrl || list.version != version) return null
    // Early proofs omitted the family. Only an explicit mismatch disowns an otherwise exact list.
    if (!bundle_type.isNullOrEmpty() && canonicalBundleFamily(bundle_type) != bundle.family) return null
    val verified = status == "verified"
    // Early proofs lack attribution. Exact hashes still identify bytes to retire, not a cache hit.
    if (verified && runtime != null && runtime.isBlank()) return null
    // Snapshot restoration preserves a successful extraction's status, but a list awaiting
    // migration has only an ownership checksum. It cannot seed the verified result cache.
    val direct = verified && patch_list_hash != null
    val checksum = checkpoint.digest
    // The pending list only belongs to file_hash after the new bytes reach disk.
    val installed = pending_inventory?.takeIf {
        !verified && !terminal && file_hash != null && it.list_hash == checksum
    }
    if (installed == null && checksum != (if (direct) patch_list_hash else retained_audit_list_hash)) return null
    // Older retries stored the owner in file_hash after downloading the same bytes.
    val owner = if (direct || installed != null) file_hash else retained_audit_file_hash
        ?: file_hash?.takeUnless { status == "artifact_digest_mismatch" }
    // After a failed download, provider_digest describes the attempted release, not the retained bytes.
    if (owner?.matches(Regex("[a-fA-F0-9]{64}")) != true) return null
    if (file_hash != null && (!file_hash.equals(owner, ignoreCase = true) ||
            !matchesProviderDigest(provider_digest, file_hash, provider_digest))) return null
    val count = if (installed != null) installed.fallback_patch_count else fallback_patch_count
    val embeddedCount = count?.takeIf { !verified && it == list.patches.size }
    val completeness = installed?.completeness_version ?: completeness_version
    // Older loaders could report an empty inventory for an unsupported archive.
    val emptyJvmVersion = completeness.takeIf {
        list.patches.isEmpty() && bundle.family != "Reseam" && embeddedCount == null
    }
    // A retry preserves the audit version for empty JVM lists, but not for named lists.
    val requireAuditedExports = when {
        embeddedCount != null -> false
        completeness >= 5 -> bundle.family in exportFamilies
        !direct -> bundle.family in exportFamilies && list.patches.isNotEmpty()
        else -> needsExportAudit(bundle.family, list.patches, completeness)
    }
    // Failed inspections usually lack a runtime, even when the original list had one.
    val unattributed = if (verified) runtime == null
        else installed == null && retained_audit_unattributed && embeddedCount == null
    return InventoryBinding(owner.lowercase(), checksum, embeddedCount, emptyJvmVersion,
        requireAuditedExports, unattributed,
        bundle.family == "Morphe:V1" && list.patches.any(::unclassifiedMorpheExport))
}

/** Bound retained JSON as well as entry count; eviction only causes normal extraction. */
internal class RuntimeResultCache(
    private val maxEntries: Int = 128, private val maxBytes: Long = 16L * 1024 * 1024
) {
    private val entries = LinkedHashMap<String, Pair<RuntimeResult, Long>>(16, 0.75f, true)
    private var bytes = 0L
    @Synchronized operator fun get(key: String): RuntimeResult? = entries[key]?.first
    operator fun set(key: String, result: RuntimeResult) = put(key, result, protectAudit = false)

    fun put(key: String, result: RuntimeResult, protectAudit: Boolean) {
        val weight = 256L + 2L * (result.patches?.toString()?.length ?: 0) +
            2L * (result.reseamBundle?.toString()?.length ?: 0) +
            result.attempts.sumOf { 128L + 2L * (it.runtime.length + it.status.length + (it.cause?.length ?: 0)) }
        store(key, result, weight, protectAudit)
    }

    @Synchronized private fun store(key: String, result: RuntimeResult, weight: Long, protectAudit: Boolean) {
        // A different source can seed an older checkpoint while this artifact is being audited.
        if (protectAudit && result.completenessVersion < AUDITED_EXPORT_COMPLETENESS &&
            (entries[key]?.first?.completenessVersion ?: 0) >= AUDITED_EXPORT_COMPLETENESS) return
        entries.remove(key)?.let { bytes -= it.second }
        if (weight > maxBytes) return
        entries[key] = result to weight
        bytes += weight
        while (entries.size > maxEntries || bytes > maxBytes) {
            val oldest = entries.entries.iterator().next()
            bytes -= oldest.value.second
            entries.remove(oldest.key)
        }
    }
    @Synchronized fun clear() { entries.clear(); bytes = 0 }
}

private fun JsonObject.hasIntegerIfPresent(key: String): Boolean {
    val value = this[key] ?: return true
    return value is JsonPrimitive && !value.isString && value.content.toIntOrNull() != null
}

internal fun readExtractionRecord(file: File): ExtractionRecord? {
    return try {
        val text = file.readBytes().decodeToString(throwOnInvalidSequence = true)
        val record = parsingJson.parseToJsonElement(text)
        if (record !is JsonObject || !record.hasIntegerIfPresent("completeness_version") ||
            !isPublishableJson(record)) return null
        for (key in listOf("terminal", "force_pending", "retained_audit_unattributed")) {
            val flag = record[key] ?: continue
            if (flag != JsonPrimitive(true) && flag != JsonPrimitive(false)) return null
        }
        parsingJson.decodeFromJsonElement<ExtractionRecord>(record)
    } catch (_: IOException) {
        null
    } catch (_: IllegalArgumentException) {
        null
    }
}

internal fun decodePatchList(bytes: ByteArray): LocalPatchesFile? = try {
    val document = parsingJson.parseToJsonElement(bytes.decodeToString(throwOnInvalidSequence = true))
    if (document !is JsonObject || !document.hasIntegerIfPresent("metadata_schema_version") ||
        !isPublishableJson(document)) null else
        parsingJson.decodeFromJsonElement<LocalPatchesFile>(document).takeIf {
            (it.version?.isNotEmpty() == true || (it.version == null && it.patches.isNotEmpty())) &&
                hasUsablePatchEntries(it.patches, stored = true)
        }
} catch (_: CharacterCodingException) {
    null
} catch (_: IllegalArgumentException) {
    null
}

/** Successful metadata remains owned by its source's existing checkpoint files. */
internal object ExtractionCache {
    private val results = RuntimeResultCache()
    private val locks = Array(64) { java.util.concurrent.locks.ReentrantLock() }
    private fun key(family: String, hash: String) =
        "$family:$hash:${PATCH_METADATA_SCHEMA_VERSION}:${runtimeConfigHash()}"

    fun <T> withArtifact(family: String, hash: String, deadline: Long? = null, action: () -> T): T =
        locks[Math.floorMod(key(family, hash).hashCode(), locks.size)].withDeadline(deadline, action)

    fun get(family: String, hash: String,
            force: Boolean = System.getenv("CATALOG_FORCE") == "true"): RuntimeResult? =
        if (force) null else results[key(family, hash)]

    fun put(family: String, result: RuntimeResult) {
        if (result.status != "verified" || result.hash == null || result.runtime.isNullOrBlank() ||
            result.patches == null || !isUsablePatchArray(result.patches)) return
        putValidated(family, result)
    }

    private fun putValidated(family: String, result: RuntimeResult) {
        val cacheKey = key(family, requireNotNull(result.hash))
        results.put(cacheKey, result, protectAudit = family in exportFamilies)
    }

    fun readAndSeed(family: String, record: ExtractionRecord?, bytes: ByteArray) =
        readAndSeed(family, record, CheckpointBytes(bytes))

    fun readAndSeed(family: String, record: ExtractionRecord?, checkpoint: CheckpointBytes): LocalPatchesFile? {
        val content = checkpoint.decode() ?: run {
            Logger.warning("Existing patch list is invalid JSON.")
            return null
        }
        if (System.getenv("CATALOG_FORCE") == "true" || record?.status != "verified" || record.force_pending ||
            record.file_hash == null || record.runtime.isNullOrBlank() ||
            !matchesProviderDigest(record.provider_digest, record.file_hash, record.provider_digest) ||
            canonicalBundleFamily(record.bundle_type) != family ||
            content.version != record.version ||
            content.metadata_schema_version != PATCH_METADATA_SCHEMA_VERSION ||
            !hasCurrentPatchCompleteness(family, content.patches, record.completeness_version, record.runtime) ||
            needsExportAudit(family, content.patches, record.completeness_version) ||
            record.patch_list_hash == null || record.patch_list_hash != checkpoint.digest) return content
        // decodePatchList already checked publishability and the stricter stored shape.
        putValidated(family, RuntimeResult(content.patches, "verified", record.file_hash.lowercase(), record.runtime,
            reseamBundle = record.reseam_bundle, attempts = record.runtime_attempts,
            completenessVersion = record.completeness_version, fallbackPatchCount = record.fallback_patch_count))
        return content
    }

    internal fun clear() = results.clear()
}
