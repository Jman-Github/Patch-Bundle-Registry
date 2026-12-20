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
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.net.SocketTimeoutException
import java.net.URI
import java.net.HttpURLConnection
import java.net.URLEncoder
import java.net.URL
import java.net.http.HttpClient
import java.net.http.HttpHeaders
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.net.http.HttpTimeoutException
import java.nio.ByteBuffer
import java.nio.channels.Channels
import java.nio.file.Files
import java.nio.file.NoSuchFileException
import java.nio.charset.CharacterCodingException
import java.nio.charset.StandardCharsets
import java.time.Duration
import java.time.Instant
import java.util.Locale
import java.util.Base64
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ExecutionException
import java.util.concurrent.Flow
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import kotlin.comparisons.compareBy

private const val BUNDLE_FILE_STEM = "-patches-bundle"
private const val PATCH_LIST_SUFFIX = "patches-list.json"
private const val RETIREMENT_PENDING = "inventory_retirement_pending"

private val prioritizedReleaseTags = listOf("latest", "dev", "stable")

private val prettyJson = Json { prettyPrint = true }
internal val parsingJson = Json { ignoreUnknownKeys = true }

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

private fun HttpHeaders.rateLimitInfo(): GitHubRateLimitInfo = GitHubRateLimitInfo(
    limit = firstValue("x-ratelimit-limit").orElse(null),
    remaining = firstValue("x-ratelimit-remaining").orElse(null),
    reset = firstValue("x-ratelimit-reset").orElse(null),
    resource = firstValue("x-ratelimit-resource").orElse(null),
    retryAfter = firstValue("retry-after").orElse(null),
)

private val GitHubRateLimitInfo.indicatesRateLimit: Boolean get() = remaining == "0" || retryAfter != null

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

internal fun parseDownloadUri(value: String?): URI? {
    val text = normalizeMetadataValue(value) ?: return null
    return runCatching {
        val uri = URI(text)
        if (uri.rawUserInfo != null) return@runCatching null
        val scheme = uri.scheme?.lowercase(Locale.ROOT) ?: return@runCatching null
        val url = uri.toURL()
        when (scheme) {
            "http", "https" -> uri.takeIf { url.userInfo == null && !url.host.isNullOrBlank() && url.port in -1..65535 }
            "file" -> uri.takeIf { url.host.isNullOrEmpty() && !url.path.isNullOrBlank() }
            else -> null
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

private data class ExistingPatches(val version: String?, val binding: InventoryBinding?)

private fun readExistingPatches(
    file: File, bundle: ParsedBundle, record: ExtractionRecord?, seedCache: Boolean
): ExistingPatches? {
    val bytes = try {
        Files.readAllBytes(file.toPath())
    } catch (_: NoSuchFileException) {
        return null
    }
    val checkpoint = CheckpointBytes(bytes)
    val list = if (seedCache) ExtractionCache.readAndSeed(bundle.family, record, checkpoint) else checkpoint.decode()
    return list?.let { ExistingPatches(it.version, record?.inventoryBinding(bundle, it, checkpoint)) }
}

private fun ExtractionRecord.matchesAsset(bundle: ParsedBundle): Boolean =
    version == bundle.version && download_url == bundle.downloadUrl &&
        (bundle_type.isNullOrEmpty() || canonicalBundleFamily(bundle_type) == bundle.family)

private fun ExtractionRecord.retirements(): Map<String, String?> {
    val owner = retained_audit_file_hash
    if (status == RETIREMENT_PENDING && owner != null) {
        return retired_inventories + (owner.lowercase() to attempted_at)
    }
    return retired_inventories
}

private fun retireInventory(file: File, binding: InventoryBinding) {
    val path = file.toPath()
    if (!file.isFile) {
        if (Files.notExists(path)) return
        throw IOException("Cannot revalidate ${file.name}.")
    }
    if (sha256(file) == binding.listHash) Files.deleteIfExists(path)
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

private fun encodePatchList(outputFile: File, version: String, patches: JsonArray): ByteArray {
    require(isUsablePatchArray(patches, stored = true)) {
        "Refusing to overwrite ${outputFile.name} with invalid patch entries."
    }
    val payload = LocalPatchesFile(version, patches, PATCH_METADATA_SCHEMA_VERSION)
    return prettyJson.encodeToString(payload).encodeToByteArray(throwOnInvalidSequence = true)
}

internal fun generateFallbackPatchList(
    downloadUri: URI, version: String, family: String? = null,
    fetchRelease: ((ReleaseLocation) -> JsonObject?)? = null,
    downloadRepository: ((ReleaseLocation, String, String?) -> String?)? = null,
    bundleDeadline: Long = Long.MAX_VALUE,
    download: ((String) -> String?)? = null,
): JsonArray? {
    if (family == "Reseam") return null // Only the signed catalog supplies Reseam metadata.
    val lookup = MetadataLookup(bundleDeadline)
    val text: (String) -> String? = download ?: lookup::downloadPlainText
    val location = parseReleaseLocation(downloadUri)
    if (location == null) {
        val gitLab = parseGitLabReleaseLocation(downloadUri) ?: return null
        return lookup.finish(generatePatchListFromGitLabRepositoryFile(gitLab, version, text))
    }

    fun releaseAsset(): JsonArray? {
        val releaseJson = (fetchRelease ?: lookup::fetchReleaseMetadata)(location) ?: return null
        releaseAssetPatchList(releaseJson, version, text)?.let { return canonicalizePatchArray(it) }
        Logger.warning("No usable patch metadata asset in ${location.owner}/${location.repo} release ${location.tag}.")
        return null
    }

    fun repository() = generatePatchListFromRepositoryFile(location, version,
        downloadRepository ?: lookup::downloadRepositoryFile)
    val repositoryFirst = family == "Morphe:V1" || isMorphePatchBundle(downloadUri)
    val patches = if (repositoryFirst) repository() ?: releaseAsset() else releaseAsset() ?: repository()
    if (patches == null) {
        Logger.warning(
            "No usable repository patches-list.json found for ${location.owner}/${location.repo} " +
                "release ${location.tag}."
        )
    }
    return lookup.finish(patches)
}

internal fun processBundle(
    bundleFolder: File,
    extract: ((URI, Boolean) -> RuntimeResult)? = null,
    fallback: ((URI, String) -> JsonArray?)? = null,
    selectedInputs: List<File>? = null,
    disabledInputs: Set<String> = emptySet(),
    retireOnly: Boolean = false,
    batch: ExtractionBatch? = null,
    publishList: (File, ByteArray) -> Unit = ::atomicWriteBytes,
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
            val existingContent = readExistingPatches(outputPatchesFile, parsedBundle, previous, seedCache = !retireOnly)
            if (existingContent == null) {
                Logger.info("No previous version found. Processing for the first time...")
            } else if (existingContent.version != parsedBundle.version) {
                Logger.info("Version ${existingContent.version} -> ${parsedBundle.version}")
            } else {
                Logger.info("Version ${parsedBundle.version} exists; verifying content")
            }
            val force = previous?.force_pending == true || System.getenv("CATALOG_FORCE") == "true"
            val paused = previous?.takeIf {
                !retireOnly && !force && pausedFailure(it, parsedBundle.version, parsedBundle.downloadUrl, family,
                              parsedBundle.providerDigest, ::runtimeFingerprint)
            }
            val binding = existingContent?.binding
            val budget = ExtractionBudget()
            val extracted = when {
                retireOnly -> RuntimeResult(null, "provider_cooldown", paused = true)
                extract != null -> extract(downloadUri, legacy)
                else -> extractWithRuntimes(downloadUri, legacy, family, paused, force, parsedBundle.providerDigest,
                    exportAuditHash = binding?.takeIf { it.requireAuditedExports }?.fileHash, batch = batch, budget = budget)
            }
            val digestMismatch = extracted.status == "artifact_digest_mismatch" ||
                (extracted.hash != null && !matchesProviderDigest(
                    parsedBundle.providerDigest, extracted.hash, parsedBundle.providerDigest))
            val extraction = if (digestMismatch) RuntimeResult(null, "artifact_digest_mismatch") else extracted
            val prior = previous?.takeIf { it.matchesAsset(parsedBundle) }
            val previousHash = binding?.fileHash ?: prior?.file_hash?.takeIf {
                prior.status != "artifact_digest_mismatch" &&
                    matchesProviderDigest(prior.provider_digest, it, prior.provider_digest)
            }
            // A publisher checksum can rule out the old list without proving a successful download.
            val currentHash = extraction.hash ?: providerSha256(parsedBundle.providerDigest)
            val changed = if (currentHash != null) {
                previousHash != null && !previousHash.equals(currentHash, ignoreCase = true)
            } else {
                binding != null && previous?.status == RETIREMENT_PENDING
            }
            // Seeing B does not reconfirm A. A different channel may still hold A's old proof.
            val retirements = prior?.retirements().orEmpty().toMutableMap()
            val reconfirmed = currentHash?.let { retirements.keys.remove(it.lowercase()) } == true
            // A first download can supersede another channel's proof even if support or metadata is rate limited.
            val firstObservation = extraction.hash != null && (previousHash == null ||
                !matchesProviderDigest(parsedBundle.providerDigest, previousHash, prior?.provider_digest))
            val checkpoint = changed || reconfirmed || firstObservation
            val retained = binding?.takeUnless { changed }
            val pending = extraction.copy(
                patches = null, terminal = false, fallbackPatchCount = retained?.embeddedCount,
                // A retry must not turn a valid empty inventory into an obsolete one.
                completenessVersion = retained?.emptyJvmVersion ?: extraction.completenessVersion,
                status = if (extraction.patches == null) extraction.status else "metadata_processing_failure"
            )
            val deferral = selectedInputs?.let { historyDeferral(variant.file) }
            fun record(
                result: RuntimeResult, owner: InventoryBinding? = retained, published: ByteArray? = null,
                publishing: PendingInventory? = null
            ): ExtractionRecord {
                val proof = recordExtraction(recordFile, parsedBundle.version, downloadUri, result,
                    parsedBundle.providerDigest, family, published, owner, retirements, publishing)
                if (deferral?.isFile == true && !deferral.delete()) {
                    Logger.warning("Could not clear history deferral for ${variant.file.name}")
                }
                return proof
            }
            fun pauseExtraction(cooldown: Boolean) {
                // Catalog channels can disagree on the latest bytes at a shared URL.
                // A repeat download is an observation even when inspection cannot proceed.
                if (!checkpoint && extraction.hash != null && !downloadUri.scheme.equals("file", ignoreCase = true)) {
                    if (prior?.file_hash != null) {
                        val now = Instant.now().toString()
                        // Reconfirming rejected bytes is not a new extraction decision.
                        val observed = if (cooldown) prior.copy(attempted_at = now,
                            artifact_observed_at = null, terminal = false)
                        else prior.copy(artifact_observed_at = now)
                        atomicWriteText(recordFile, prettyJson.encodeToString(observed) + "\n")
                    } else record(pending)
                }
                if (cooldown && deferral != null && !retireOnly) {
                    atomicWriteText(deferral, JsonPrimitive(Instant.now().toString()).toString())
                }
            }

            if (changed && binding != null) {
                // Keep the first durable cutoff even if a later attempt also fails to delete.
                if (previous?.status != RETIREMENT_PENDING) {
                    val marker = record(RuntimeResult(null, RETIREMENT_PENDING,
                        fallbackPatchCount = binding.embeddedCount,
                        completenessVersion = binding.emptyJvmVersion ?: 0), owner = binding)
                    retirements[binding.fileHash] = marker.attempted_at
                }
                retireInventory(outputPatchesFile, binding)
            }
            if (checkpoint) record(pending)
            if (extraction.paused) {
                pauseExtraction(cooldown = extraction.status == "provider_cooldown")
                return@processVariant
            }
            val embedded = if (extraction.patches == null && extraction.hash != null)
                embeddedFallbackPatches(extraction.embeddedMetadata, parsedBundle.version) else null
            // A mixed legacy Morphe list is still owned, but does not establish the public exports.
            if (retained != null && !retained.unattributed && !retained.obsoleteEmpty &&
                !retained.unclassifiedMorphe && extraction.patches == null &&
                (retained.embeddedCount == null || embedded == null)) {
                // An embedded list can refresh itself, but cannot replace a trusted runtime inventory.
                record(pending)
                return@processVariant
            }
            val created = try {
                extraction.patches?.let(::canonicalizePatchArray)
                    ?: embedded?.let(::canonicalizePatchArray)
                    ?: if (fallback != null) fallback(downloadUri, parsedBundle.version)
                    else generateFallbackPatchList(downloadUri, parsedBundle.version, family, bundleDeadline = budget.deadline)
            } catch (_: ProviderCooldown) {
                pauseExtraction(cooldown = true)
                return@processVariant
            } catch (error: Exception) {
                if (!checkpoint) record(pending)
                throw error
            }
            if (created == null) {
                record(if (retained?.obsoleteEmpty == true || retained?.unclassifiedMorphe == true)
                    pending else extraction)
                return@processVariant
            }
            val result = if (extraction.patches == null) extraction.copy(fallbackPatchCount = created.size)
                else extraction.copy(patches = created)
            val publishedList = try {
                encodePatchList(outputPatchesFile, parsedBundle.version, created)
            } catch (error: Exception) {
                if (!checkpoint) record(pending)
                throw error
            }
            // Either list can survive a crash at the atomic rename. Bind both checksums,
            // but never bind an independent repository list to the downloaded binary.
            val publishing = if (result.hash != null && (extraction.patches != null || embedded != null))
                PendingInventory(sha256(publishedList), result.fallbackPatchCount, result.completenessVersion)
            else null
            if (!checkpoint || publishing != null) record(pending, publishing = publishing)
            publishList(outputPatchesFile, publishedList)
            val apps = if (family == "Morphe:V1" && extraction.patches == null)
                JsonArray(created.filterNot(::unclassifiedMorpheExport)) else created
            FreshAppPackages.add(folderKey, parsedBundle.version, parsedBundle.downloadUrl, apps)
            val owner = if (embedded != null && result.hash != null && publishing != null)
                InventoryBinding(result.hash, publishing.list_hash) else null
            record(result, owner, publishedList)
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
    if (args.firstOrNull() == "--prepare-dex" || args.firstOrNull() == "--prepare-jvm") {
        prepareExportsWorker(args)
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
    val root = catalogProjectRoot()
    val policy = File(root, "internal/cache/disabled-extraction.json")
    val disabledFolders = if (policy.isFile)
        parsingJson.decodeFromString<Set<String>>(policy.readText()) else emptySet()
    val workers = System.getenv("CATALOG_EXTRACTION_WORKERS")?.takeIf(String::isNotBlank)?.let {
        it.toIntOrNull() ?: error("CATALOG_EXTRACTION_WORKERS must be an integer")
    } ?: 2
    require(workers in 1..4) { "CATALOG_EXTRACTION_WORKERS must be between 1 and 4" }
    val bundleRoot = File(root, "internal/cache/bundles")
    val current = bundleRoot.listFiles()?.filter {
        it.isDirectory && it.name !in disabledFolders && "bundles/${it.name}" !in disabledFolders
    }?.sortedBy { it.name } ?: emptyList()
    FreshAppPackages.reset()
    val batch = ExtractionBatch()
    try {
        Logger.info("Extraction workers: $workers")
        processDirectories(current, workers) { folder ->
            processBundle(folder, disabledInputs = disabledFolders, batch = batch)
        }
        val work = historicalWork(File(root, "internal/cache/history"), batchSize, runtimeFingerprint(), disabledFolders)
        Logger.info("History extraction queue: ${work.latest.size} latest, ${work.historical.size} older selected, ${work.deferred} deferred")
        fun processHistory(folders: Map<File, List<File>>, maxSeconds: Long? = null): Int =
            processDirectories(folders.keys.toList(), workers, maxSeconds) { folder ->
                processBundle(folder, selectedInputs = folders.getValue(folder), batch = batch)
            }
        // Revalidate ownership locally, outside both extraction queues and their budgets.
        for (input in work.retirements) {
            processBundle(input.parentFile, selectedInputs = listOf(input), retireOnly = true)
        }
        processHistory(work.latest)
        val attempted = processHistory(work.historical, historySeconds)
        Logger.info("Historical extraction attempted $attempted bundles; ${work.deferred + work.historical.size - attempted} deferred to the next refresh")
    } finally {
        batch.close()
        FreshAppPackages.flush()
    }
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
    val tag: String,
    val scheme: String = "https",
    val authority: String = "gitlab.com"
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

internal fun parseGitLabReleaseLocation(
    uri: URI,
    hosts: JsonObject? = null,
): GitLabReleaseLocation? {
    val scheme = uri.scheme?.lowercase(Locale.ROOT) ?: "https"
    if (scheme !in setOf("http", "https") || uri.rawUserInfo != null) return null
    val raw = uri.rawAuthority?.lowercase(Locale.ROOT)?.takeIf(String::isNotBlank) ?: return null
    val host = uri.host?.lowercase(Locale.ROOT) ?: return null
    val defaultPort = if (scheme == "https") 443 else 80
    val gitHost = resolveGitHost(raw, host, uri.port, defaultPort, hosts) ?: return null
    if (gitHost.kind != "gitlab") return null
    val match = gitLabReleaseDownloadRegex.matchEntire(uri.rawPath) ?: return null
    val (rawProjectPath, rawTag) = match.destructured
    val projectPath = decodeRawPath(rawProjectPath)
    val tag = decodeRawPath(rawTag)
    if (projectPath.isBlank() || tag.isBlank()) {
        return null
    }
    return GitLabReleaseLocation(projectPath, tag, scheme, gitHost.authority)
}

private data class MetadataHttpResponse(
    val code: Int,
    val body: String?,
    val rateLimitInfo: GitHubRateLimitInfo,
    val sentCredentials: Boolean,
)

private fun metadataMaxBytes(): Int {
    val maxBytes = System.getProperty("catalog.metadata.max_bytes", "16777216").toLong()
    require(maxBytes in 1L..(64L * 1024 * 1024))
    return maxBytes.toInt()
}

private fun metadataDeadlineNanos(): Long {
    val seconds = System.getProperty("catalog.metadata.timeout_seconds", "60").toLong()
    require(seconds in 1L..600L)
    return System.nanoTime() + TimeUnit.SECONDS.toNanos(seconds)
}

private val downloadClient by lazy {
    HttpClient.newBuilder()
        .version(HttpClient.Version.HTTP_1_1)
        .connectTimeout(Duration.ofSeconds(10))
        .followRedirects(HttpClient.Redirect.NEVER)
        .build()
}

// Keep the exchange cancellable until the final byte. An InputStream handler completes at headers.
private class DownloadBody(
    output: OutputStream, private val maxBytes: Long, private val sizeError: String,
) : HttpResponse.BodySubscriber<Unit> {
    private var forbiddenPrefix: ByteBuffer? = null
    private val result = CompletableFuture<Unit>()
    private val channel = Channels.newChannel(output)
    private var written = 0L
    private lateinit var subscription: Flow.Subscription
    @Volatile var lastProgress = System.nanoTime()
        private set

    fun secondaryRateLimit(): Boolean {
        val prefix = forbiddenPrefix ?: return false
        return StandardCharsets.UTF_8.decode(prefix.flip()).contains("secondary rate limit", ignoreCase = true)
    }

    fun onHeaders(info: HttpResponse.ResponseInfo): DownloadBody {
        lastProgress = System.nanoTime()
        val code = info.statusCode()
        // GitHub can report a secondary limit only in the message, with primary quota left.
        if (code == 403) {
            val rate = info.headers().rateLimitInfo()
            if (rate.remaining != "0" && providerDeadline(rate.retryAfter, null) == null) {
                forbiddenPrefix = ByteBuffer.allocate(4096)
                return this
            }
        }
        if (code != HttpURLConnection.HTTP_OK) result.complete(Unit)
        else if (info.headers().firstValueAsLong("Content-Length").orElse(-1) > maxBytes) {
            onError(IllegalArgumentException(sizeError))
        }
        return this
    }

    override fun getBody() = result

    override fun onSubscribe(subscription: Flow.Subscription) {
        this.subscription = subscription
        if (result.isDone) subscription.cancel() else subscription.request(1)
    }

    override fun onNext(buffers: List<ByteBuffer>) {
        if (result.isDone) return
        lastProgress = System.nanoTime()
        try {
            val prefix = forbiddenPrefix
            for (buffer in buffers) {
                if (prefix != null) {
                    val count = minOf(buffer.remaining(), prefix.remaining())
                    prefix.put(buffer.slice(buffer.position(), count))
                    if (!prefix.hasRemaining()) {
                        result.complete(Unit)
                        subscription.cancel()
                        return
                    }
                    continue
                }
                require(buffer.remaining() <= maxBytes - written) { sizeError }
                while (buffer.hasRemaining()) written += channel.write(buffer)
            }
        } catch (error: Exception) {
            onError(error)
            subscription.cancel()
            return
        }
        subscription.request(1)
    }

    override fun onError(error: Throwable) { result.completeExceptionally(error) }
    override fun onComplete() { result.complete(Unit) }
}

private fun sendDownloadRequest(request: HttpRequest, deadline: Long, body: DownloadBody): HttpResponse<Unit> {
    val client = downloadClient
    val idleTimeout = TimeUnit.SECONDS.toNanos(30)
    if (Thread.currentThread().isInterrupted) throw InterruptedException()
    if (deadline - System.nanoTime() <= 0) throw SocketTimeoutException("Download deadline exceeded")
    val exchange = client.sendAsync(request, body::onHeaders)
    try {
        while (true) {
            val now = System.nanoTime()
            val remaining = minOf(deadline - now, idleTimeout - (now - body.lastProgress))
            if (remaining <= 0) throw SocketTimeoutException("Download deadline exceeded")
            try {
                val response = exchange.get(remaining, TimeUnit.NANOSECONDS)
                if (deadline - System.nanoTime() <= 0) throw SocketTimeoutException("Download deadline exceeded")
                return response
            } catch (_: TimeoutException) {
                // Body progress can move the idle timeout, but never the overall deadline.
            }
        }
    } catch (interrupted: InterruptedException) {
        Thread.currentThread().interrupt()
        throw interrupted
    } catch (error: ExecutionException) {
        val cause = error.cause ?: error
        if (cause is HttpTimeoutException) throw SocketTimeoutException(cause.message).initCause(cause)
        throw cause
    } finally {
        if (!exchange.isDone) exchange.cancel(true)
    }
}

private val HttpRequest.sentCredentials: Boolean get() =
    headers().firstValue("Authorization").isPresent || headers().firstValue("PRIVATE-TOKEN").isPresent

internal fun downloadHttp(
    url: URL, output: OutputStream, originHeaders: Map<String, String>, deadline: Long, maxBytes: Long,
    sizeError: String, accept: String? = null,
    cooldowns: File = File(catalogProjectRoot(), "internal/provider-cooldowns.json"),
): HttpResponse<Unit> {
    var current = url
    var credentials = originHeaders
    var redirects = 0
    while (redirects < 10) {
        current.checkProviderCooldown(cooldowns)
        val request = HttpRequest.newBuilder(current.toURI()).apply {
            setHeader("User-Agent", USER_AGENT)
            if (accept != null) setHeader("Accept", accept)
            credentials.forEach { (name, value) ->
                require(value.all { it in ' '..'~' }) { "Invalid download credential" }
                setHeader(name, value)
            }
        }.build()
        val body = DownloadBody(output, maxBytes, sizeError)
        val response = sendDownloadRequest(request, deadline, body)
        val code = response.statusCode()
        if (code >= 300) {
            val rate = response.headers().rateLimitInfo()
            val exhausted = (code == 403 || code == 429) && rate.remaining == "0"
            val rateLimited = code == 429 || exhausted || body.secondaryRateLimit()
            current.deferProvider(rate.retryAfter, rate.reset.takeIf { exhausted }, rateLimited)
        }
        if (code == HttpURLConnection.HTTP_UNAUTHORIZED && request.sentCredentials) {
            Logger.warning(
                "Download credentials were rejected; retrying this request anonymously. " +
                    response.headers().rateLimitInfo().formatForLog()
            )
            credentials = emptyMap()
            continue
        }
        if (code !in setOf(301, 302, 303, 307, 308)) return response
        val location = response.headers().firstValue("Location").orElse(null) ?: error("Redirect without Location")
        val next = URL(current, location)
        require(next.protocol.lowercase(Locale.ROOT) in setOf("http", "https")) { "Unsupported redirect scheme" }
        require(!current.protocol.equals("https", ignoreCase = true) || next.protocol.equals("https", ignoreCase = true)) {
            "Refusing HTTPS downgrade redirect"
        }
        require(next.userInfo == null && !next.host.isNullOrBlank() && next.port in -1..65535) { "Invalid redirect target" }
        // Carry forward only this hop's credentials. Returning to the origin must not restore them.
        credentials = OriginHeaders(current, credentials).forUrl(next)
        current = next
        redirects++
    }
    error("Too many download redirects")
}

private fun fetchMetadataResponse(
    url: String,
    accept: String? = null,
    originHeaders: Map<String, String> = emptyMap(),
    bundleDeadline: Long,
): MetadataHttpResponse {
    val parsedUri = parseDownloadUri(url)
        ?.takeIf { it.scheme.lowercase(Locale.ROOT) in setOf("http", "https") }
        ?: error("Invalid metadata URL")
    val output = ByteArrayOutputStream()
    val response = downloadHttp(parsedUri.toURL(), output, originHeaders, minOf(bundleDeadline, metadataDeadlineNanos()),
        metadataMaxBytes().toLong(), "Metadata response exceeds size limit", accept)
    val code = response.statusCode()
    val body = if (code == HttpURLConnection.HTTP_OK)
        output.toByteArray().decodeToString(throwOnInvalidSequence = true) else null
    if (body != null && emptyOrMarkup(body)) throw IOException("Expected a metadata response")
    return MetadataHttpResponse(code, body, response.headers().rateLimitInfo(), response.request().sentCredentials)
}

// A missing ref is conclusive only if every candidate could be checked. Keep this state local
// to one release so a successful sibling or branch can still complete the lookup.
private class MetadataLookup(private val bundleDeadline: Long = Long.MAX_VALUE) {
    private var incomplete = false
    private var cooldown: ProviderCooldown? = null

    fun finish(patches: JsonArray?): JsonArray? {
        if (patches == null) {
            cooldown?.let { throw it }
            if (incomplete) throw IOException("Metadata lookup incomplete; retry required")
        }
        return patches
    }

    fun request(url: String, accept: String? = null, originHeaders: Map<String, String>): MetadataHttpResponse {
        val response = try {
            fetchMetadataResponse(url, accept, originHeaders, bundleDeadline)
        } catch (error: Exception) {
            if (error is ProviderCooldown) cooldown = error
            if (error is InterruptedException) Thread.currentThread().interrupt()
            // Redirect validation and hop limits can fail before we get a response.
            // Only a completed exchange with undecodable content is a definitive miss.
            if (error !is CharacterCodingException) incomplete = true
            throw error
        }
        val rate = response.rateLimitInfo
        // These requests never ask for a range. A partial or empty response cannot establish a miss.
        if (response.code in 201..299 || response.code == 408 || response.code in 500..599 ||
            (response.code == 403 && rate.indicatesRateLimit)) incomplete = true
        return response
    }
}

private fun MetadataLookup.fetchGitHubMetadata(url: String) = request(
    url,
    accept = "application/vnd.github+json",
    originHeaders = gitHostHeaders(URI(url).toURL()),
)

private fun MetadataLookup.fetchReleaseMetadata(location: ReleaseLocation): JsonObject? {
    try {
        val response = fetchGitHubMetadata(location.metadataUrl)
        val rateLimitInfo = response.rateLimitInfo
        if (response.code == HttpURLConnection.HTTP_OK && response.body != null) {
            if (response.sentCredentials) {
                Logger.info(
                    "GitHub API rate limit for ${location.owner}/${location.repo}: ${rateLimitInfo.formatForLog()}"
                )
            }
            return Json.parseToJsonElement(response.body).jsonObject
        }
        Logger.warning(
            "Failed to fetch release metadata for ${location.owner}/${location.repo} (${response.code}). " +
                rateLimitInfo.formatForLog()
        )
    } catch (e: Exception) {
        Logger.warning("Failed to fetch release metadata (${e.javaClass.simpleName}).")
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
    download: (ReleaseLocation, String, String?) -> String?,
): JsonArray? {
    val attempts = listOf(location.tag, null)

    for (ref in attempts) {
        val payload = download(location, "patches-list.json", ref?.let { "refs/tags/$it" }) ?: continue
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

    return null
}

internal fun generatePatchListFromGitLabRepositoryFile(
    location: GitLabReleaseLocation,
    expectedVersion: String,
    download: (String) -> String? = ::downloadPlainText,
): JsonArray? {
    val fileUrl = "${location.scheme}://${location.authority}/api/v4/projects/${encodeComponent(location.projectPath)}" +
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

    val version = parsed.version
    if (version == null) {
        if (releaseTag == null || !versionsMatch(releaseTag, expectedVersion) || parsed.patches.isEmpty()) return null
        return convertPatchMetadataPayload(payload)
    }
    if (!versionsMatch(version, expectedVersion)) {
        Logger.warning(
            "Repository patches-list.json version $version does not match expected $expectedVersion."
        )
        return null
    }

    if (!isUsablePatchArray(parsed.patches)) return null
    return JsonArray(parsed.patches.map { it.jsonObject.withPatchSelection() })
}

internal fun versionsMatch(left: String, right: String): Boolean =
    normalizeVersionForComparison(left) == normalizeVersionForComparison(right)

private fun normalizeVersionForComparison(value: String): String =
    value.trim().removePrefix("v").removePrefix("V").lowercase(Locale.ROOT)

private fun MetadataLookup.downloadRepositoryFile(location: ReleaseLocation, path: String, ref: String?): String? {
    val encodedPath = path.split('/').joinToString("/") {
        URLEncoder.encode(it, StandardCharsets.UTF_8).replace("+", "%20")
    }
    val refQuery = ref?.let {
        "?ref=" + encodeComponent(it)
    }.orEmpty()
    val apiUrl = "$GITHUB_API_BASE/repos/${location.owner}/${location.repo}/contents/$encodedPath$refQuery"
    try {
        val meta = fetchGitHubMetadata(apiUrl)
        if (meta.code == HttpURLConnection.HTTP_NOT_FOUND) return null
        if (meta.code != HttpURLConnection.HTTP_OK) {
            Logger.warning(
                "Failed to fetch repository file for ${location.owner}/${location.repo} (${meta.code}). " +
                    meta.rateLimitInfo.formatForLog()
            )
            return null
        }
        val body = meta.body ?: return null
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
            return this.downloadPlainText(downloadUrl)
        }

        Logger.warning(
            "Repository file response for ${location.owner}/${location.repo} did not include usable content."
        )
    } catch (e: Exception) {
        Logger.warning("Failed to fetch repository file (${e.javaClass.simpleName}).")
    }
    return null
}

internal fun downloadPlainText(url: String): String? = MetadataLookup().downloadPlainText(url)

internal fun downloadPlainText(url: String, originHeaders: Map<String, String>): String? =
    MetadataLookup().downloadPlainText(url, originHeaders)

private fun MetadataLookup.downloadPlainText(url: String): String? {
    val origin = parseDownloadUri(url)?.toURL() ?: return null
    return this.downloadPlainText(url, gitHostHeaders(origin))
}

private fun MetadataLookup.downloadPlainText(url: String, originHeaders: Map<String, String>): String? {
    return try {
        val response = request(url, originHeaders = originHeaders)
        if (response.code == HttpURLConnection.HTTP_OK && response.body != null) {
            response.body
        } else {
            Logger.warning("Metadata download failed (${response.code}). ${response.rateLimitInfo.formatForLog()}")
            null
        }
    } catch (e: Exception) {
        Logger.warning("Metadata download failed (${e.javaClass.simpleName}).")
        null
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

private fun JsonObject.withPatchSelection(): JsonObject {
    if ("use" in this) return this
    val enabled = (this["default"] as? JsonPrimitive)?.takeUnless { it.isString }?.booleanOrNull
    val excluded = (this["excluded"] as? JsonPrimitive)?.booleanOrNull ?: false
    return JsonObject(this + ("use" to JsonPrimitive(enabled ?: !excluded)))
}

private fun convertExternalPatchObject(element: JsonElement): JsonObject? {
    val obj = element as? JsonObject ?: return null
    val compatObject = when (val compatible = obj["compatiblePackages"]) {
        is JsonObject -> compatible
        else -> convertCompatibilityArray(compatible as? JsonArray)
    }
    val dependencies = (obj["dependencies"] as? JsonArray) ?: JsonArray(emptyList())
    val options = obj["options"]?.takeIf { it is JsonArray || it is JsonObject } ?: JsonArray(emptyList())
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
    }.withPatchSelection()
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
