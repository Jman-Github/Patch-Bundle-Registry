package me.jman.parser

import kotlinx.serialization.SerializationException
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.decodeFromJsonElement
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import java.io.File
import java.io.InputStreamReader
import java.net.URI
import java.net.HttpURLConnection
import java.net.URLEncoder
import java.net.URL
import java.nio.file.Files
import java.nio.file.NoSuchFileException
import java.nio.charset.CharacterCodingException
import java.nio.charset.StandardCharsets
import java.util.Locale
import java.util.Base64
import kotlin.comparisons.compareBy

private const val BUNDLE_FILE_STEM = "-patches-bundle"
private const val PATCH_LIST_SUFFIX = "patches-list.json"

private val prioritizedReleaseTags = listOf("latest", "dev", "stable")

private val prettyJson = Json { prettyPrint = true }
internal val parsingJson = Json { ignoreUnknownKeys = true }

private val githubAuthToken = sequenceOf(
    System.getenv("GH_PAT"),
    System.getenv("GIT_TOKEN")
).filterNotNull().firstOrNull { it.isNotBlank() }
private const val GITHUB_API_BASE = "https://api.github.com"
private const val USER_AGENT = "patch-bundle-registry/1.0 (+https://github.com/Jman-Github/Patch-Bundle-Registry)"

private data class GitHubRateLimitInfo(
    val limit: String?,
    val remaining: String?,
    val reset: String?,
    val resource: String?,
    val retryAfter: String?,
)

private fun Throwable.rootCause(): Throwable {
    var cause = this
    while (cause.cause != null && cause.cause !== cause) {
        cause = cause.cause!!
    }
    return cause
}

private fun Throwable.formatForLog(): String {
    val root = rootCause()
    val type = root::class.simpleName ?: root::class.java.name
    val message = root.message?.takeIf { it.isNotBlank() } ?: "no message"
    return "$type: $message"
}

private fun HttpURLConnection.rateLimitInfo(): GitHubRateLimitInfo = GitHubRateLimitInfo(
    limit = getHeaderField("x-ratelimit-limit"),
    remaining = getHeaderField("x-ratelimit-remaining"),
    reset = getHeaderField("x-ratelimit-reset"),
    resource = getHeaderField("x-ratelimit-resource"),
    retryAfter = getHeaderField("retry-after"),
)

private fun GitHubRateLimitInfo.formatForLog(): String {
    val parts = buildList {
        limit?.let { add("limit=$it") }
        remaining?.let { add("remaining=$it") }
        reset?.let { add("reset=$it") }
        resource?.let { add("resource=$it") }
        retryAfter?.let { add("retry-after=$it") }
    }
    return if (parts.isEmpty()) {
        "no rate-limit headers"
    } else {
        parts.joinToString(", ")
    }
}

private enum class ReleaseType(
    val priority: Int,
    private vararg val aliases: String
) {
    LATEST(0, "latest", "nightly"),
    DEV(1, "dev", "alpha", "beta", "snapshot", "preview", "canary"),
    STABLE(2, "stable", "release"),
    OTHER(3);

    companion object {
        fun fromTag(tag: String): ReleaseType {
            val normalized = tag.lowercase(Locale.ROOT)
            return values().firstOrNull { type ->
                if (type.aliases.isEmpty()) {
                    false
                } else {
                    type.aliases.any { it == normalized }
                }
            } ?: OTHER
        }
    }
}

private data class BundleVariant(
    val file: File,
    val releaseTag: String,
    val releaseType: ReleaseType
)

internal data class ParsedBundle(
    val version: String,
    val downloadUri: URI,
    val legacy: Boolean,
    private val declaredFamily: String? = null,
    val providerDigest: String? = null
) {
    val downloadUrl: String get() = downloadUri.toString()
    val family: String get() = declaredFamily?.takeIf { it.isNotEmpty() } ?: when {
        legacy -> "ReVanced:v21"
        downloadUri.path?.endsWith(".reseam", ignoreCase = true) == true -> "Reseam"
        isMorphePatchBundle(downloadUri) -> "Morphe:V1"
        else -> "ReVanced:v22"
    }
}

private fun extractReleaseTag(bundleName: String, fileName: String): String {
    val withoutExtension = fileName.removeSuffix(".json")
    val prefix = "$bundleName-"
    val withoutPrefix = when {
        withoutExtension.startsWith(prefix) -> withoutExtension.removePrefix(prefix)
        withoutExtension == bundleName -> ""
        else -> withoutExtension
    }
    val trimmed = when {
        withoutPrefix.endsWith(BUNDLE_FILE_STEM) -> withoutPrefix.removeSuffix(BUNDLE_FILE_STEM)
        withoutPrefix.endsWith("-patches") -> withoutPrefix.removeSuffix("-patches")
        withoutPrefix.endsWith("-bundle") -> withoutPrefix.removeSuffix("-bundle")
        else -> withoutPrefix
    }
    val cleaned = trimmed.trim('-')
    val releaseTag = cleaned.substringBefore('-').ifBlank { cleaned }
    if (releaseTag.isNotBlank()) {
        return releaseTag
    }
    val fallback = withoutPrefix.ifBlank { withoutExtension }
    val fallbackTrimmed = fallback
        .removeSuffix(BUNDLE_FILE_STEM)
        .removeSuffix("-patches")
        .removeSuffix("-bundle")
        .trim('-')
    return fallbackTrimmed.ifBlank { fallback }
}

private fun normalizeMetadataValue(value: String?): String? {
    if (value == null) {
        return null
    }
    val trimmed = value.trim()
    if (trimmed.isEmpty()) {
        return null
    }
    if (trimmed.equals("N/A", ignoreCase = true)) {
        return null
    }
    return trimmed
}

private fun parseDownloadUri(value: String?): URI? {
    val text = normalizeMetadataValue(value) ?: return null
    return runCatching {
        val uri = URI(text)
        val url = uri.toURL()
        uri.takeUnless {
            url.protocol in setOf("http", "https") && (url.host.isEmpty() || url.port !in -1..65535)
        }
    }.getOrNull()
}

internal fun parseBundleMetadata(file: File): ParsedBundle? {
    val document = try {
        val text = file.readBytes().decodeToString(throwOnInvalidSequence = true)
        parsingJson.parseToJsonElement(text) as? JsonObject
    } catch (_: CharacterCodingException) {
        null
    } catch (_: SerializationException) {
        null
    }
    if (document == null || !isPublishableJson(document)) {
        Logger.warning("Bundle is not supported.")
        return null
    }
    // Match catalog selection even when the modern input is incomplete.
    if ("download_url" in document) {
        val modern = try {
            parsingJson.decodeFromJsonElement<BundleFile>(document)
        } catch (_: SerializationException) {
            Logger.warning("Modern bundle metadata is invalid.")
            return null
        }
        val version = normalizeMetadataValue(modern.version)
        if (version == null) {
            Logger.warning("Version is invalid.")
            return null
        }
        val uri = parseDownloadUri(modern.downloadUrl)
        if (uri == null) {
            Logger.warning("Download URL is invalid.")
            return null
        }
        return ParsedBundle(version, uri, legacy = false,
            declaredFamily = canonicalBundleFamily(modern.bundleType), providerDigest = modern.providerDigest)
    }

    val parsedLegacy = try {
        parsingJson.decodeFromJsonElement<LegacyBundleFile>(document)
    } catch (_: SerializationException) {
        null
    }
    parsedLegacy?.takeIf { legacy ->
        legacy.patches != null || legacy.integrations != null
    }?.let { legacy ->
        val patches = legacy.patches
        val version = normalizeMetadataValue(patches?.version)
        if (version == null) {
            Logger.warning("Version is invalid.")
            return null
        }
        val uri = parseDownloadUri(patches?.url)
        if (uri == null) {
            Logger.warning("Download URL is invalid.")
            return null
        }
        return ParsedBundle(version, uri, legacy = true,
            declaredFamily = canonicalBundleFamily(legacy.bundleType), providerDigest = legacy.providerDigest)
    }

    Logger.warning("Bundle is not supported.")
    return null
}

private fun loadBundleVariants(files: Sequence<File>, bundleName: String): List<BundleVariant> {
    val grouped = linkedMapOf<String, MutableList<BundleVariant>>()

    files.filter { it.isFile }
        .filter { it.extension.equals("json", ignoreCase = true) }
        .filterNot { it.name.endsWith(PATCH_LIST_SUFFIX, ignoreCase = true) || it.name.endsWith("-extraction.json") }
        .forEach { file ->
            val releaseTag = extractReleaseTag(bundleName, file.name)
            val releaseType = ReleaseType.fromTag(releaseTag)
            val key = releaseTag.lowercase(Locale.ROOT)
            grouped.getOrPut(key) { mutableListOf() }.add(
                BundleVariant(
                    file = file,
                    releaseTag = releaseTag,
                    releaseType = releaseType
                )
            )
        }

    val ordered = mutableListOf<BundleVariant>()

    for (preferred in prioritizedReleaseTags) {
        grouped.remove(preferred)?.let { variants ->
            variants.sortBy { it.file.name }
            ordered.addAll(variants)
        }
    }

    grouped.values
        .flatten()
        .sortedWith(compareBy<BundleVariant> { it.releaseType.priority }.thenBy { it.file.name })
        .let(ordered::addAll)

    return ordered
}

private fun readExistingPatches(file: File, family: String, record: ExtractionRecord?): LocalPatchesFile? {
    val bytes = try {
        Files.readAllBytes(file.toPath())
    } catch (_: NoSuchFileException) {
        return null
    }
    return ExtractionCache.readAndSeed(family, record, bytes)
}

private fun canonicalizeElement(element: JsonElement): JsonElement {
    return when (element) {
        is JsonObject -> {
            val sortedKeys = element.keys.sorted()
            buildJsonObject {
                for (key in sortedKeys) {
                    put(key, canonicalizeElement(element.getValue(key)))
                }
            }
        }
        is JsonArray -> JsonArray(element.map(::canonicalizeElement))
        else -> element
    }
}

private fun extractPatchName(element: JsonElement): String {
    val obj = element as? JsonObject ?: return ""
    val primitive = obj["name"] as? JsonPrimitive ?: return ""
    return primitive.contentOrNull?.trim() ?: ""
}

private fun canonicalizePatchArray(patches: JsonArray): JsonArray {
    require(isUsablePatchArray(patches)) { "Cannot canonicalize invalid patch metadata." }
    val cleaned = sanitizeCompatiblePackages(sanitizeDependencies(patches))
    val canonicalized = cleaned.mapIndexed { index, element ->
        Triple(index, extractPatchName(element), canonicalizeElement(element))
    }
    val comparator = compareBy<Triple<Int, String, JsonElement>> { it.second.lowercase(Locale.ROOT) }
        .thenBy { it.second }
        .thenBy { it.first }
    val sorted = canonicalized.sortedWith(comparator).map { it.third }
    return JsonArray(sorted)
}

private fun sanitizeDependencies(patches: JsonArray): JsonArray {
    return JsonArray(
        patches.map { element ->
            val obj = element as? JsonObject ?: return@map element
            val dependencies = obj["dependencies"] as? JsonArray ?: return@map element
            val sanitized = JsonArray(
                dependencies.filter { it != JsonNull }.map { dep ->
                    val primitive = dep as? JsonPrimitive ?: return@map dep
                    JsonPrimitive(primitive.content.substringBefore("@"))
                }
            )
            buildJsonObject {
                for ((key, value) in obj) {
                    if (key == "dependencies") {
                        put(key, sanitized)
                    } else {
                        put(key, value)
                    }
                }
            }
        }
    )
}

private fun removeNullFields(element: JsonElement): JsonElement {
    return when (element) {
        is JsonObject -> buildJsonObject {
            for ((key, value) in element) {
                if (value != JsonNull) {
                    put(key, removeNullFields(value))
                }
            }
        }
        is JsonArray -> JsonArray(element.map(::removeNullFields))
        else -> element
    }
}

private fun compatibilityVersion(value: JsonElement?): JsonPrimitive? =
    (value as? JsonPrimitive)?.takeIf { it.isString || (it != JsonNull && it.booleanOrNull == null) }

private fun versionValues(value: JsonElement): List<JsonPrimitive> =
    if (value is JsonArray) value.mapNotNull(::compatibilityVersion) else listOfNotNull(compatibilityVersion(value))

private fun validStoredVersions(value: JsonElement): Boolean =
    isNullableString(value) || (value is JsonArray && value.all { compatibilityVersion(it) != null })

private fun normalizedVersions(value: JsonElement): JsonElement =
    if (validStoredVersions(value)) value else JsonArray(versionValues(value))

private fun deriveTargetVersions(packageObject: JsonObject): JsonArray? {
    if ("versions" in packageObject || "targets" !in packageObject) return null

    val targets = packageObject["targets"] as? JsonArray ?: return JsonArray(emptyList())
    val versions = targets.mapNotNull { target ->
        val targetObject = target as? JsonObject ?: return@mapNotNull null
        val version = compatibilityVersion(targetObject["version"])?.content
        version?.takeIf { it.isNotBlank() }
    }.distinct()

    return JsonArray(versions.map(::JsonPrimitive))
}

private fun compatibilityPackageName(entry: JsonElement): String? {
    fun name(value: JsonElement?) = (value as? JsonPrimitive)
        ?.takeIf { it.isString && it.content.isNotBlank() }?.content

    return if (entry is JsonObject) name(entry["packageName"]) ?: name(entry["name"]) else name(entry)
}

internal fun sanitizeCompatiblePackages(patches: JsonArray): JsonArray {
    return JsonArray(
        patches.map { element ->
            val obj = element as? JsonObject ?: return@map element
            val compatiblePackages = obj["compatiblePackages"]
            if (compatiblePackages is JsonObject) {
                if (compatiblePackages.values.all(::validStoredVersions)) return@map element
                val packages = JsonObject(compatiblePackages.mapValues { normalizedVersions(it.value) })
                return@map JsonObject(obj + ("compatiblePackages" to packages))
            }
            if (compatiblePackages !is JsonArray) return@map element
            val sanitizedPackages = JsonArray(
                compatiblePackages.mapNotNull { packageElement ->
                    val packageName = compatibilityPackageName(packageElement) ?: return@mapNotNull null
                    val packageObject = packageElement as? JsonObject ?: return@mapNotNull buildJsonObject {
                        put("name", JsonPrimitive(packageName))
                        put("versions", JsonNull)
                    }
                    val derivedVersions = deriveTargetVersions(packageObject)
                    buildJsonObject {
                        put("name", JsonPrimitive(packageName))
                        for ((key, value) in packageObject) {
                            if (key == "name") {
                                continue
                            }
                            if (key == "versions") {
                                put(key, normalizedVersions(value))
                            } else if (value != JsonNull) {
                                put(key, removeNullFields(value))
                            }
                        }
                        if (derivedVersions != null) {
                            put("versions", derivedVersions)
                        }
                    }
                }
            )
            buildJsonObject {
                for ((key, value) in obj) {
                    if (key == "compatiblePackages") {
                        put(key, sanitizedPackages)
                    } else {
                        put(key, value)
                    }
                }
            }
        }
    )
}

private fun isMorphePatchBundle(downloadUri: URI): Boolean {
    return downloadUri.path?.endsWith(".mpp", ignoreCase = true) == true
}

private fun isNullableString(value: JsonElement?): Boolean =
    value == null || value == JsonNull || (value is JsonPrimitive && value.isString)

private fun validStoredPackage(entry: JsonElement): Boolean {
    if (entry !is JsonObject) return false
    val name = entry["name"] as? JsonPrimitive ?: return false
    return name.isString && name.content.isNotBlank() && entry["versions"]?.let(::validStoredVersions) != false
}

// The regex matches Unicode code points, so a valid surrogate pair remains usable.
private val loneSurrogate = Regex("""[\uD800-\uDFFF]""")
private val jsonNumber = Regex("""-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?""")

private fun publishableLiteral(token: String): Boolean {
    if (token == "null" || token == "true" || token == "false") return true
    if (!jsonNumber.matches(token)) return false
    if (token.any { it == '.' || it == 'e' || it == 'E' }) return token.toDoubleOrNull()?.isFinite() == true
    // The catalog's Python JSON decoder accepts up to 4300 decimal digits in an integer.
    return token.removePrefix("-").length <= 4300
}

internal fun isPublishableJson(value: JsonElement): Boolean {
    val pending = ArrayDeque<JsonElement>()
    pending.addLast(value)
    while (pending.isNotEmpty()) {
        when (val item = pending.removeLast()) {
            is JsonObject -> {
                if (item.keys.any(loneSurrogate::containsMatchIn)) return false
                pending.addAll(item.values)
            }
            is JsonArray -> pending.addAll(item)
            is JsonPrimitive -> {
                if (item.isString) {
                    if (loneSurrogate.containsMatchIn(item.content)) return false
                } else if (!publishableLiteral(item.content)) return false
            }
        }
    }
    return true
}

internal fun isUsablePatchArray(patches: JsonArray, stored: Boolean = false): Boolean =
    hasUsablePatchEntries(patches, stored) && isPublishableJson(patches)

internal fun hasUsablePatchEntries(patches: JsonArray, stored: Boolean): Boolean =
    patches.all { patch ->
        if (patch !is JsonObject) return@all false
        val packages = patch["compatiblePackages"]
        isNullableString(patch["name"]) && isNullableString(patch["description"]) && when (packages) {
            null, JsonNull -> true
            is JsonObject -> !stored || packages.values.all(::validStoredVersions)
            is JsonArray -> if (stored) packages.all(::validStoredPackage)
                else packages.isEmpty() || packages.any { compatibilityPackageName(it) != null }
            else -> false
        }
    }

private fun generatePatchListFromReleaseAsset(downloadUri: URI, expectedVersion: String): JsonArray? {
    val location = parseReleaseLocation(downloadUri) ?: return null
    val releaseJson = fetchReleaseMetadata(location) ?: return generatePatchListFromRepositoryFile(location, expectedVersion)
    releaseAssetPatchList(releaseJson, expectedVersion, ::downloadPlainText)?.let { return canonicalizePatchArray(it) }
    Logger.warning("No usable patch metadata asset in ${location.owner}/${location.repo} release ${location.tag}.")
    return generatePatchListFromRepositoryFile(location, expectedVersion)
}

private fun generateMorphePatchListFromSource(downloadUri: URI, expectedVersion: String): JsonArray? {
    parseReleaseLocation(downloadUri)?.let { location ->
        return generatePatchListFromRepositoryFile(location, expectedVersion, logMissing = false)
    }

    parseGitLabReleaseLocation(downloadUri)?.let { location ->
        return generatePatchListFromGitLabRepositoryFile(location, expectedVersion)
    }

    return null
}

private fun writePatchList(outputFile: File, version: String, patches: JsonArray): ByteArray {
    require(isUsablePatchArray(patches, stored = true)) {
        "Refusing to overwrite ${outputFile.name} with invalid patch entries."
    }
    val payload = LocalPatchesFile(version, patches, PATCH_METADATA_SCHEMA_VERSION)
    val bytes = prettyJson.encodeToString(payload).encodeToByteArray(throwOnInvalidSequence = true)
    atomicWriteBytes(outputFile, bytes)
    return bytes
}

private fun generateFallbackPatchList(downloadUri: URI, version: String, family: String? = null): JsonArray? =
    if (family == "Reseam") {
        null // Only the signed catalog supplies Reseam metadata.
    } else if (family == "Morphe:V1" || isMorphePatchBundle(downloadUri)) {
        generateMorphePatchListFromSource(downloadUri, version)
            ?: generatePatchListFromReleaseAsset(downloadUri, version)
    } else {
        generatePatchListFromReleaseAsset(downloadUri, version)
    }

internal fun processBundle(
    bundleFolder: File,
    extract: ((URI, Boolean) -> RuntimeResult)? = null,
    fallback: ((URI, String) -> JsonArray?)? = null,
    selectedInputs: List<File>? = null,
    disabledInputs: Set<String> = emptySet(),
) {
    val bundleName = bundleFolder.name.removeSuffix("-patch-bundles")
    val folderKey = "${bundleFolder.absoluteFile.parentFile.name}/${bundleFolder.name}"
    val files = selectedInputs?.asSequence() ?: bundleFolder.listFiles().orEmpty().asSequence()
    val variants = loadBundleVariants(files, bundleName)

    variants.forEachGroupLogged({ "Processing file ${it.file.name}" }) processVariant@{ variant ->
        try {
            val stem = if (variant.file.name.endsWith("$BUNDLE_FILE_STEM.json"))
                variant.file.name.removeSuffix("$BUNDLE_FILE_STEM.json") else "$bundleName-${variant.releaseTag}"
            val canonicalName = "$stem$BUNDLE_FILE_STEM.json"
            if ("$folderKey/$canonicalName" in disabledInputs) return@processVariant
            if (variant.file.name != canonicalName) {
                val preferred = sequenceOf(canonicalName, "$stem.json", "$stem-patches.json", "$stem-bundle.json")
                    .map { File(bundleFolder, it) }.firstOrNull { it.isFile }
                if (preferred != null && variant.file != preferred) return@processVariant
            }
            Logger.info("Processing ${variant.releaseTag} release...")
            val parsedBundle = parseBundleMetadata(variant.file) ?: return@processVariant
            val outputPatchesFile = File(bundleFolder, "$stem-$PATCH_LIST_SUFFIX")
            val downloadUri = parsedBundle.downloadUri

            Logger.info("Resolving patch list for ${parsedBundle.downloadUrl}...")
            val legacy = parsedBundle.legacy
            val family = parsedBundle.family
            val recordFile = File(bundleFolder, "$stem-extraction.json")
            val previous = readExtractionRecord(recordFile)
            val existingContent = readExistingPatches(outputPatchesFile, family, previous)
            if (existingContent == null) {
                Logger.info("No previous version found. Processing for the first time...")
            } else if (existingContent.version != parsedBundle.version) {
                Logger.info("Version ${existingContent.version} -> ${parsedBundle.version}")
            } else {
                Logger.info("Version ${parsedBundle.version} exists; verifying content")
            }
            val force = previous?.force_pending == true || System.getenv("CATALOG_FORCE") == "true"
            val paused = previous?.takeIf {
                !force && pausedFailure(it, parsedBundle.version, parsedBundle.downloadUrl, family,
                              parsedBundle.providerDigest, runtimeFingerprint())
            }
            val extracted = extract?.invoke(downloadUri, legacy)
                ?: extractWithRuntimes(downloadUri, legacy, family, paused, force, parsedBundle.providerDigest)
            val digestMatches = extracted.hash == null || matchesProviderDigest(
                parsedBundle.providerDigest, extracted.hash, parsedBundle.providerDigest)
            val extraction = if (digestMatches) extracted else
                extracted.copy(patches = null, embeddedMetadata = emptyList(),
                    status = "artifact_digest_mismatch", terminal = false, paused = false)
            if (extraction.paused) return@processVariant
            // Revoke old proof before writing. A terminal binary rejection can be
            // committed once the fallback lookup and any patch-list write finish.
            val pending = if (extraction.patches == null) extraction.copy(terminal = false) else
                extraction.copy(patches = null, status = "metadata_processing_failure")
            recordExtraction(recordFile, parsedBundle.version,
                downloadUri, pending, parsedBundle.providerDigest, family)
            // Keep existing metadata fallback behavior; only binary extraction receives artifact proof.
            val created = extraction.patches?.let(::canonicalizePatchArray)
                ?: embeddedFallbackPatches(extraction.embeddedMetadata, parsedBundle.version)?.let(::canonicalizePatchArray)
                ?: if (fallback != null) fallback(downloadUri, parsedBundle.version)
                else generateFallbackPatchList(downloadUri, parsedBundle.version, family)
            if (created == null) {
                recordExtraction(recordFile, parsedBundle.version,
                    downloadUri, extraction, parsedBundle.providerDigest, family)
                return@processVariant
            }
            val result = if (extraction.patches == null) extraction.copy(fallbackPatchCount = created.size)
                else extraction.copy(patches = created)
            val publishedList = writePatchList(outputPatchesFile, parsedBundle.version, created)
            FreshAppPackages.add(folderKey, parsedBundle.version, parsedBundle.downloadUrl, created)
            recordExtraction(recordFile, parsedBundle.version,
                downloadUri, result, parsedBundle.providerDigest, family, publishedList)
            Logger.info("Wrote ${outputPatchesFile.name}.")
        } catch (e: Exception) {
            Logger.error("Failed processing ${variant.file.name}. ${e.formatForLog()}")
        }
    }
}

fun main(args: Array<String>) {
    if (args.firstOrNull() == "--extract-one") {
        val result = extractWithRuntimes(File(args[1]).toURI(), args[2] == "legacy")
        File(args[3]).writeText(buildJsonObject {
            put("status", JsonPrimitive(result.status))
            put("terminal", JsonPrimitive(result.terminal))
            put("runtime", result.runtime?.let(::JsonPrimitive) ?: JsonNull)
            put("file_hash", result.hash?.let(::JsonPrimitive) ?: JsonNull)
            put("patch_count", JsonPrimitive(result.patches?.size ?: 0))
            if (args.getOrNull(4) == "--patch-names") {
                put("patch_names", JsonArray(result.patches.orEmpty().map { it.jsonObject["name"] ?: JsonNull }))
            }
            put("parser_revision", JsonPrimitive(parserRevision()))
            put("attempts", parsingJson.parseToJsonElement(parsingJson.encodeToString(result.attempts)))
        }.toString())
        return
    }
    if (args.firstOrNull() == "--runtime-worker") {
        runtimeWorker(args)
        return
    }
    val batchSetting = System.getenv("CATALOG_HISTORICAL_BATCH_SIZE")?.takeIf(String::isNotBlank)
    val batchSize = batchSetting?.let {
        it.toIntOrNull() ?: error("CATALOG_HISTORICAL_BATCH_SIZE must be an integer")
    } ?: DEFAULT_HISTORICAL_BATCH_SIZE
    require(batchSize in 1..MAX_HISTORICAL_BATCH_SIZE)
    val secondsSetting = System.getenv("CATALOG_HISTORICAL_MAX_SECONDS")?.takeIf(String::isNotBlank)
    val historySeconds = secondsSetting?.let {
        it.toLongOrNull() ?: error("CATALOG_HISTORICAL_MAX_SECONDS must be an integer")
    } ?: 900L
    require(historySeconds in 1..21600)
    val policy = File("..", "internal/cache/disabled-extraction.json")
    val disabledFolders = if (policy.isFile)
        parsingJson.decodeFromString<Set<String>>(policy.readText()) else emptySet()
    val workers = System.getenv("CATALOG_EXTRACTION_WORKERS")?.takeIf(String::isNotBlank)?.let {
        it.toIntOrNull() ?: error("CATALOG_EXTRACTION_WORKERS must be an integer")
    } ?: 2
    require(workers in 1..4) { "CATALOG_EXTRACTION_WORKERS must be between 1 and 4" }
    val bundleRoot = File("..", "internal/cache/bundles")
    val current = bundleRoot.listFiles()?.filter {
        it.isDirectory && it.name !in disabledFolders && "bundles/${it.name}" !in disabledFolders
    }?.sortedBy { it.name } ?: emptyList()
    FreshAppPackages.reset()
    try {
        Logger.info("Extraction workers: $workers")
        processDirectories(current, workers) { folder -> processBundle(folder, disabledInputs = disabledFolders) }
        val work = historicalWork(File("..", "internal/cache/history"), batchSize, runtimeFingerprint(), disabledFolders)
        Logger.info("History extraction queue: ${work.latest.size} latest, ${work.historical.size} older selected, ${work.deferred} deferred")
        fun processHistory(folders: Map<File, List<File>>, maxSeconds: Long? = null): Int =
            processDirectories(folders.keys.toList(), workers, maxSeconds) { folder ->
                processBundle(folder, selectedInputs = folders.getValue(folder))
            }
        processHistory(work.latest)
        val attempted = processHistory(work.historical, historySeconds)
        Logger.info("Historical extraction attempted $attempted bundles; ${work.deferred + work.historical.size - attempted} deferred to the next refresh")
    } finally { FreshAppPackages.flush() }
}

internal data class ReleaseLocation(
    val owner: String,
    val repo: String,
    val tag: String
) {
    val metadataUrl: String get() = "$GITHUB_API_BASE/repos/$owner/$repo/releases/tags/${encodeComponent(tag)}"
}

internal data class GitLabReleaseLocation(
    val projectPath: String,
    val tag: String
)

private val releaseDownloadRegex = Regex("^/([^/]+)/([^/]+)/releases/download/([^/]+)/.+$")
private val gitLabReleaseDownloadRegex = Regex("^/(.+)/-/releases/([^/]+)/downloads/.+$")

private fun encodeComponent(value: String): String =
    URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20")

// Decode only after matching path boundaries. A slash may be part of a release tag.
private fun decodeRawPath(rawPath: String): String = URI("/$rawPath").path.substring(1)

internal fun parseReleaseLocation(uri: URI): ReleaseLocation? {
    if (!uri.host.equals("github.com", ignoreCase = true)) {
        return null
    }
    val match = releaseDownloadRegex.matchEntire(uri.rawPath) ?: return null
    val (owner, repo, rawTag) = match.destructured
    val tag = decodeRawPath(rawTag)
    if (owner.isBlank() || repo.isBlank() || tag.isBlank()) {
        return null
    }
    return ReleaseLocation(owner, repo, tag)
}

internal fun parseGitLabReleaseLocation(uri: URI): GitLabReleaseLocation? {
    if (!uri.host.equals("gitlab.com", ignoreCase = true)) {
        return null
    }
    val match = gitLabReleaseDownloadRegex.matchEntire(uri.rawPath) ?: return null
    val (rawProjectPath, rawTag) = match.destructured
    val projectPath = decodeRawPath(rawProjectPath)
    val tag = decodeRawPath(rawTag)
    if (projectPath.isBlank() || tag.isBlank()) {
        return null
    }
    return GitLabReleaseLocation(projectPath, tag)
}

private fun openMetadataConnection(url: String): HttpURLConnection =
    (URL(url).openConnection() as HttpURLConnection).apply {
        connectTimeout = 10_000
        readTimeout = 30_000
        setRequestProperty("User-Agent", USER_AGENT)
    }

private fun HttpURLConnection.readMetadataText(): String =
    InputStreamReader(inputStream, StandardCharsets.UTF_8.newDecoder()).buffered().use { it.readText() }

private fun fetchReleaseMetadata(location: ReleaseLocation): JsonObject? {
    val apiUrl = location.metadataUrl
    val attemptAuthFirst = !githubAuthToken.isNullOrBlank()
    val attempts = if (attemptAuthFirst) listOf(true, false) else listOf(false)

    for (useAuth in attempts) {
        val connection = openMetadataConnection(apiUrl)
        try {
            connection.requestMethod = "GET"
            connection.setRequestProperty("Accept", "application/vnd.github+json")
            if (useAuth) {
                connection.setRequestProperty("Authorization", "Bearer $githubAuthToken")
            }
            val code = connection.responseCode
            val rateLimitInfo = connection.rateLimitInfo()
            if (code == HttpURLConnection.HTTP_OK) {
                val body = connection.readMetadataText()
                if (useAuth) {
                    Logger.info(
                        "GitHub API rate limit for ${location.owner}/${location.repo}: ${rateLimitInfo.formatForLog()}"
                    )
                }
                return Json.parseToJsonElement(body).jsonObject
            }
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED && useAuth) {
                Logger.warning(
                    "GitHub token was rejected for ${location.owner}/${location.repo}; " +
                        "retrying release metadata anonymously. ${rateLimitInfo.formatForLog()}"
                )
                continue
            }
            Logger.warning(
                "Failed to fetch release metadata for ${location.owner}/${location.repo} ($code). " +
                    rateLimitInfo.formatForLog()
            )
            return null
        } catch (e: Exception) {
            if (useAuth) {
                Logger.warning("Authenticated release metadata fetch failed. ${e.message}")
                continue
            }
            Logger.warning("Failed to fetch release metadata. ${e.message}")
            return null
        } finally {
            connection.disconnect()
        }
    }

    return null
}

internal fun releaseAssetPatchList(
    releaseJson: JsonObject,
    expectedVersion: String,
    download: (String) -> String?,
): JsonArray? = patchMetadataAssetUrls(releaseJson).firstNotNullOfOrNull { url ->
    download(url)?.let { convertPatchMetadataPayload(it, expectedVersion) }
}

internal fun patchMetadataAssetUrls(releaseJson: JsonObject): List<String> {
    val assets = releaseJson["assets"] as? JsonArray ?: return emptyList()
    fun JsonObject.text(key: String) = (this[key] as? JsonPrimitive)?.takeIf { it.isString }?.content

    return assets.mapNotNull { entry ->
        val asset = entry as? JsonObject ?: return@mapNotNull null
        val name = asset.text("name")?.lowercase(Locale.ROOT) ?: return@mapNotNull null
        val priority = when {
            name == "patches.json" -> 0
            name == "patches-list.json" -> 1
            name != "patches-bundle.json" && "patch" in name && name.endsWith(".json") -> 2
            else -> return@mapNotNull null
        }
        val uri = parseDownloadUri(asset.text("browser_download_url")) ?: return@mapNotNull null
        if (uri.scheme.lowercase(Locale.ROOT) in setOf("http", "https")) priority to uri.toString() else null
    }.sortedBy { it.first }.map { it.second }.distinct()
}

private fun generatePatchListFromRepositoryFile(
    location: ReleaseLocation,
    expectedVersion: String,
    logMissing: Boolean = true,
): JsonArray? {
    val attempts = listOf(location.tag, null)

    for (ref in attempts) {
        val payload = downloadRepositoryFile(location, "patches-list.json", ref?.let { "refs/tags/$it" }) ?: continue
        val sourceLabel = ref?.let { "ref $it" } ?: "default branch"
        val parsed = parseRepositoryPatchListPayload(payload, expectedVersion, ref?.takeIf { it == location.tag })
        if (parsed == null) {
            Logger.warning(
                "Repository patches-list.json from ${location.owner}/${location.repo} ($sourceLabel) " +
                    "is not usable for version $expectedVersion."
            )
            continue
        }
        Logger.info("Using repository patches-list.json from ${location.owner}/${location.repo} ($sourceLabel).")
        return canonicalizePatchArray(parsed)
    }

    if (logMissing) {
        Logger.warning(
            "No usable repository patches-list.json found for ${location.owner}/${location.repo} " +
                "release ${location.tag}."
        )
    }
    return null
}

internal fun generatePatchListFromGitLabRepositoryFile(
    location: GitLabReleaseLocation,
    expectedVersion: String,
    download: (String) -> String? = ::downloadPlainText,
): JsonArray? {
    val fileUrl = "https://gitlab.com/api/v4/projects/${encodeComponent(location.projectPath)}" +
        "/repository/files/patches-list.json/raw"
    val tagRef = "refs/tags/${location.tag}"
    for (ref in listOf(tagRef, "HEAD", "refs/heads/main", "refs/heads/master")) {
        val payload = download("$fileUrl?ref=${encodeComponent(ref)}") ?: continue
        val parsed = parseRepositoryPatchListPayload(payload, expectedVersion, location.tag.takeIf { ref == tagRef })
        if (parsed == null) {
            Logger.warning(
                "Repository patches-list.json from ${location.projectPath} (ref $ref) " +
                    "is not usable for version $expectedVersion."
            )
            continue
        }
        Logger.info(
            "Using repository patches-list.json from ${location.projectPath} (ref $ref)."
        )
        return canonicalizePatchArray(parsed)
    }

    return null
}

internal fun parseRepositoryPatchListPayload(
    payload: String, expectedVersion: String, releaseTag: String? = null
): JsonArray? {
    val element = runCatching { Json.parseToJsonElement(payload) }.getOrNull() ?: return null
    if (element is JsonArray || (element is JsonObject && "version" !in element)) {
        // A default branch's unversioned list cannot describe a historical release.
        if (releaseTag == null || !versionsMatch(releaseTag, expectedVersion)) return null
        return convertPatchMetadataPayload(payload)
    }
    val parsed = try {
        parsingJson.decodeFromString<LocalPatchesFile>(payload)
    } catch (e: SerializationException) {
        Logger.warning("Repository patches-list.json is not valid JSON. ${e.message}")
        return null
    } catch (e: IllegalArgumentException) {
        Logger.warning("Repository patches-list.json is not valid JSON. ${e.message}")
        return null
    }

    if (!versionsMatch(parsed.version, expectedVersion)) {
        Logger.warning(
            "Repository patches-list.json version ${parsed.version} does not match expected $expectedVersion."
        )
        return null
    }

    return parsed.patches.takeIf(::isUsablePatchArray)
}

internal fun versionsMatch(left: String, right: String): Boolean =
    normalizeVersionForComparison(left) == normalizeVersionForComparison(right)

private fun normalizeVersionForComparison(value: String): String =
    value.trim().removePrefix("v").removePrefix("V").lowercase(Locale.ROOT)

private fun downloadRepositoryFile(location: ReleaseLocation, path: String, ref: String?): String? {
    val encodedPath = path.split('/').joinToString("/") {
        URLEncoder.encode(it, StandardCharsets.UTF_8).replace("+", "%20")
    }
    val refQuery = ref?.let {
        "?ref=" + encodeComponent(it)
    }.orEmpty()
    val apiUrl = "$GITHUB_API_BASE/repos/${location.owner}/${location.repo}/contents/$encodedPath$refQuery"
    val attemptAuthFirst = !githubAuthToken.isNullOrBlank()
    val attempts = if (attemptAuthFirst) listOf(true, false) else listOf(false)

    for (useAuth in attempts) {
        val connection = openMetadataConnection(apiUrl)
        try {
            connection.requestMethod = "GET"
            connection.setRequestProperty("Accept", "application/vnd.github+json")
            if (useAuth) {
                connection.setRequestProperty("Authorization", "Bearer $githubAuthToken")
            }

            val code = connection.responseCode
            val rateLimitInfo = connection.rateLimitInfo()
            when (code) {
                HttpURLConnection.HTTP_OK -> {
                    val body = connection.readMetadataText()
                    val response = Json.parseToJsonElement(body).jsonObject
                    val content = response["content"]?.jsonPrimitive?.contentOrNull
                    val encoding = response["encoding"]?.jsonPrimitive?.contentOrNull
                    if (!content.isNullOrBlank() && encoding.equals("base64", ignoreCase = true)) {
                        val normalized = content.replace("\n", "").replace("\r", "")
                        return Base64.getDecoder().decode(normalized).decodeToString(throwOnInvalidSequence = true)
                    }

                    // Prefer the body bound to this exact ref; it also saves a second request.
                    val downloadUrl = response["download_url"]?.jsonPrimitive?.contentOrNull
                    if (!downloadUrl.isNullOrBlank()) {
                        return downloadPlainText(downloadUrl)
                    }

                    Logger.warning(
                        "Repository file response for ${location.owner}/${location.repo} did not include usable content."
                    )
                    return null
                }

                HttpURLConnection.HTTP_NOT_FOUND -> continue

                HttpURLConnection.HTTP_UNAUTHORIZED -> {
                    if (useAuth) {
                        Logger.warning(
                            "GitHub token was rejected for ${location.owner}/${location.repo}; " +
                                "retrying repository file fetch anonymously. ${rateLimitInfo.formatForLog()}"
                        )
                        continue
                    }
                    return null
                }

                else -> {
                    Logger.warning(
                        "Failed to fetch repository file for ${location.owner}/${location.repo} ($code). " +
                            rateLimitInfo.formatForLog()
                    )
                    return null
                }
            }
        } catch (e: Exception) {
            if (useAuth) {
                Logger.warning("Authenticated repository file fetch failed. ${e.message}")
                continue
            }
            Logger.warning("Failed to fetch repository file. ${e.message}")
            return null
        } finally {
            connection.disconnect()
        }
    }

    return null
}

internal fun downloadPlainText(url: String): String? {
    val connection = openMetadataConnection(url)
    return try {
        connection.requestMethod = "GET"
        val code = connection.responseCode
        if (code in 200..299) {
            connection.readMetadataText()
        } else {
            Logger.warning("Failed to download $url ($code). ${connection.rateLimitInfo().formatForLog()}")
            null
        }
    } catch (e: Exception) {
        Logger.warning("Failed to download $url. ${e.message}")
        null
    } finally {
        connection.disconnect()
    }
}

internal fun convertPatchMetadataPayload(payload: String, expectedVersion: String? = null): JsonArray? {
    val element = try {
        Json.parseToJsonElement(payload)
    } catch (e: SerializationException) {
        Logger.warning("Patch metadata is not valid JSON. ${e.message}")
        return null
    } catch (e: IllegalArgumentException) {
        Logger.warning("Patch metadata is not valid JSON. ${e.message}")
        return null
    }
    val patches = when (element) {
        is JsonArray -> element
        is JsonObject -> {
            val version = element["version"]
            if (expectedVersion != null && version != null && version != JsonNull) {
                if (version !is JsonPrimitive || !version.isString) return null
                if (!versionsMatch(version.content, expectedVersion)) return null
            }
            element["patches"] as? JsonArray
        }
        else -> null
    } ?: return null
    // Preserve legitimate empty results, but never manufacture one by silently
    // dropping malformed entries from a nonempty fallback payload.
    if (!isUsablePatchArray(patches)) return null
    val converted = patches.mapNotNull { convertExternalPatchObject(it) }
    return JsonArray(converted)
}

private fun convertExternalPatchObject(element: JsonElement): JsonObject? {
    val obj = element as? JsonObject ?: return null
    val compatObject = when (val compatible = obj["compatiblePackages"]) {
        is JsonObject -> compatible
        else -> convertCompatibilityArray(compatible as? JsonArray)
    }
    val dependencies = (obj["dependencies"] as? JsonArray) ?: JsonArray(emptyList())
    val options = (obj["options"] as? JsonArray) ?: JsonArray(emptyList())
    val hasUseField = "use" in obj
    return buildJsonObject {
        for ((key, value) in obj) {
            when (key) {
                "compatiblePackages" -> put(key, compatObject)
                "dependencies" -> put(key, dependencies)
                "options" -> put(key, options)
                else -> put(key, value)
            }
        }
        if ("compatiblePackages" !in obj) {
            put("compatiblePackages", compatObject)
        }
        if ("dependencies" !in obj) {
            put("dependencies", dependencies)
        }
        if ("options" !in obj) {
            put("options", options)
        }
        if (!hasUseField) {
            val excluded = (obj["excluded"] as? JsonPrimitive)?.booleanOrNull ?: false
            put("use", JsonPrimitive(!excluded))
        }
    }
}

internal fun convertCompatibilityArray(array: JsonArray?): JsonElement {
    if (array == null) {
        return JsonObject(emptyMap())
    }
    val mapped = array.mapNotNull { entry ->
        val packageName = compatibilityPackageName(entry) ?: return@mapNotNull null
        val compatObj = entry as? JsonObject ?: return@mapNotNull packageName to JsonNull
        val versions = when (val value = compatObj["versions"]) {
            null -> deriveTargetVersions(compatObj) ?: JsonNull
            JsonNull -> JsonNull
            else -> JsonArray(versionValues(value).map { JsonPrimitive(it.content) })
        }
        packageName to versions
    }
    return compatibilityJson(mapped)
}
