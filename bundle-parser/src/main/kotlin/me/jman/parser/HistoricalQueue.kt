package me.jman.parser

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.booleanOrNull
import java.io.File
import java.security.MessageDigest
import java.time.DateTimeException
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

private val historyJson = Json { ignoreUnknownKeys = true }
private val binaryHash = Regex("[a-fA-F0-9]{64}")
private val attemptTimestamp = DateTimeFormatter.ISO_DATE_TIME.withZone(ZoneOffset.UTC)

/** A changed runtime configuration or availability retries old failures promptly. */
internal fun runtimeFingerprint(): String {
    val files = listOf(
        File(System.getProperty("catalog.runtime.config") ?: "../config/patcher-runtimes.json"),
        File(System.getProperty("catalog.runtime.manifest") ?: "build/runtime-classpaths.json")
    )
    val digest = MessageDigest.getInstance("SHA-256")
    files.forEach { if (it.isFile) digest.update(it.readBytes()) }
    digest.update(parserRevision().toByteArray(Charsets.UTF_8))
    digest.update(workerJavaHome().toByteArray(Charsets.UTF_8))
    return digest.digest().joinToString("") { "%02x".format(it) }
}

internal fun runtimeConfigHash(): String {
    val config = File(System.getProperty("catalog.runtime.config") ?: "../config/patcher-runtimes.json")
    val digest = MessageDigest.getInstance("SHA-256")
    if (config.isFile) digest.update(config.readBytes())
    return digest.digest().joinToString("") { "%02x".format(it) }
}

internal fun pausedFailure(
    record: ExtractionRecord?, version: String?, download: String?, family: String?,
    providerDigest: String?, fingerprint: String
): Boolean = record?.terminal == true && record.status != "verified" && record.file_hash?.matches(binaryHash) == true &&
    record.version == version && record.download_url == download &&
    canonicalBundleFamily(record.bundle_type) == family && record.failure_fingerprint == fingerprint &&
    matchesProviderDigest(providerDigest, record.file_hash, record.provider_digest)

internal const val DEFAULT_HISTORICAL_BATCH_SIZE = 1000
internal const val MAX_HISTORICAL_BATCH_SIZE = 10000

internal data class HistoricalWork(
    val latest: Map<File, List<File>>, val historical: Map<File, List<File>>, val deferred: Int
)

internal fun historicalCandidates(root: File, limit: Int, fingerprint: String, disabledFolders: Set<String> = emptySet()): List<File> =
    historicalWork(root, limit, fingerprint, disabledFolders).let { (it.latest.keys + it.historical.keys).toList() }

internal fun historicalWork(root: File, limit: Int, fingerprint: String, disabledFolders: Set<String> = emptySet()): HistoricalWork {
    require(limit in 1..MAX_HISTORICAL_BATCH_SIZE) { "Historical batch size must be between 1 and $MAX_HISTORICAL_BATCH_SIZE" }
    val registry = File(root, "sources.json")
    val settings = if (registry.isFile) {
        buildMap<File, Boolean> {
            for (item in historyJson.parseToJsonElement(registry.readText()).jsonObject.values) {
                val row = item.jsonObject
                val path = row["cache_path"]?.jsonPrimitive?.contentOrNull ?: continue
                val input = File(path)
                val folder = input.parentFile?.name ?: continue
                val latest = (row["is_latest"] as? JsonPrimitive)?.booleanOrNull == true
                put(File(root, "$folder/${input.name}"), latest)
            }
        }
    } else null
    val registeredFolders = settings?.keys?.mapTo(mutableSetOf()) { it.parentFile }
    val pending = root.listFiles().orEmpty().asSequence().filter { folder ->
        folder.isDirectory && (registeredFolders == null || folder in registeredFolders) &&
            folder.name !in disabledFolders && "history/${folder.name}" !in disabledFolders
    }.flatMap { folder -> folder.listFiles().orEmpty().asSequence() }
        .filter { it.name.endsWith("-patches-bundle.json") && (settings == null || it in settings) && it.isFile }
        .filterNot { "history/${it.parentFile.name}/${it.name}" in disabledFolders }
        .mapNotNull { input -> historicalPriority(input, fingerprint)?.let { input to it } }
        .sortedWith(compareBy<Pair<File, Instant>>({ it.second }, { it.first.name }, { it.first.parentFile.name }))
    val latest = linkedMapOf<File, MutableList<File>>()
    val historical = linkedMapOf<File, MutableList<File>>()
    val deferred = mutableSetOf<File>()
    for ((input, _) in pending) {
        val folder = input.parentFile
        if (settings?.get(input) == true) {
            latest.getOrPut(folder) { mutableListOf() }.add(input)
            continue
        }
        val selected = historical[folder]
        if (selected != null) {
            selected.add(input)
        } else if (historical.size == limit) {
            deferred.add(folder)
        } else {
            historical[folder] = mutableListOf(input)
        }
    }
    return HistoricalWork(latest, historical, deferred.size)
}

private fun attemptTime(value: String?): Instant {
    if (value.isNullOrBlank()) return Instant.MIN
    return try {
        if (value.length == 10) LocalDate.parse(value).atStartOfDay(ZoneOffset.UTC).toInstant()
        else attemptTimestamp.parse(value, Instant::from)
    } catch (_: DateTimeException) {
        Instant.MIN
    }
}

/** Null skips completed work; older attempts are scheduled first. */
private fun historicalPriority(input: File, fingerprint: String): Instant? {
    val metadata = runCatching { parseBundleMetadata(input) }.getOrNull() ?: return null
    val stem = input.name.removeSuffix("-patches-bundle.json")
    val folder = input.parentFile
    val record = readExtractionRecord(File(folder, "$stem-extraction.json")) ?: return Instant.MIN
    if (record.force_pending) return attemptTime(record.attempted_at)
    // Never-attempted work and failures under a changed runtime get priority.
    val priority = if (record.failure_fingerprint == fingerprint) attemptTime(record.attempted_at) else Instant.MIN
    if (record.status != "verified" && !record.terminal) return priority
    val version = metadata.version
    val download = metadata.downloadUrl
    val providerDigest = metadata.providerDigest
    val family = metadata.family
    if (record.status != "verified") {
        return if (pausedFailure(record, version, download, family, providerDigest, fingerprint)) null else priority
    }
    if (record.file_hash?.matches(binaryHash) != true ||
        record.runtime.isNullOrBlank() || canonicalBundleFamily(record.bundle_type) != family ||
        record.version != version || record.download_url != download ||
        !matchesProviderDigest(providerDigest, record.file_hash, record.provider_digest)) return priority

    val bytes = runCatching { File(folder, "$stem-patches-list.json").readBytes() }.getOrNull() ?: return priority
    if (record.patch_list_hash != sha256(bytes)) return priority
    val content = decodePatchList(bytes) ?: return priority
    val verified = content.version == version && content.metadata_schema_version == PATCH_METADATA_SCHEMA_VERSION &&
        hasCurrentPatchCompleteness(family, content.patches, record.completeness_version)
    return if (verified) null else priority
}
