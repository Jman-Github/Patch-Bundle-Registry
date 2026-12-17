package me.jman.parser

import kotlinx.serialization.json.*

internal const val LEGACY_RESEAM_RUNTIME = "builtin:reseam-jvm-inspector:1"

/** Keep Reseam's stable patch name/id unchanged while labeling unnamed internal helpers. */
internal fun reseamInternalDisplayName(id: String?): String? {
    if (id.isNullOrBlank() || id.length > 512 ||
        !Regex("[A-Za-z0-9_.$/:-]+").matches(id)) return null
    val symbol = id.substringAfterLast('/').substringAfterLast('.').substringAfterLast(':')
    if (symbol.isBlank()) return null
    val words = symbol.replace(Regex("([a-z0-9])([A-Z])"), "$1 $2")
        .replace(Regex("([A-Z])([A-Z][a-z])"), "$1 $2")
        .replace(Regex("[_$-]+"), " ").trim()
    if (words.isEmpty()) return null
    return words.replaceFirstChar { it.uppercaseChar() }
        .replace(Regex("(?i)\\bTik Tok\\b|\\bTiktok\\b"), "TikTok")
        .replace(Regex("(?i)\\bYou Tube\\b|\\bYoutube\\b"), "YouTube")
}

/**
 * Independent adapter for Reseam's published CLI JSON protocol; no upstream code is copied.
 * https://git.reseam.app/reseam/reseam/src/commit/b0f1fcba5f4e681e5526c267eae453242c21ca8f/crates/model/src/sdk.rs
 * https://git.reseam.app/reseam/reseam/src/commit/b0f1fcba5f4e681e5526c267eae453242c21ca8f/crates/model/src/patch.rs
 */
internal fun parseReseamInspection(payload: String, hash: String, runtime: String): RuntimeResult =
    parseReseamInspection(Json.parseToJsonElement(payload).jsonObject, hash, runtime)

internal fun parseReseamInspection(response: JsonObject, hash: String, runtime: String): RuntimeResult {
    val bundles = response.getValue("bundles").jsonArray
    require(bundles.size == 1) { "Expected one inspected bundle" }
    val bundle = bundles.single().jsonObject
    if (bundle["problem"] != null && bundle["problem"] != JsonNull) {
        val problem = bundle["problem"] as? JsonObject
        val kind = (problem?.get("type") as? JsonPrimitive)?.contentOrNull
        val required = if (kind in setOf("bundle_too_old", "bundle_too_new", "engine_too_old"))
            (problem?.get("built") as? JsonPrimitive)?.contentOrNull else null
        return RuntimeResult(null, "runtime_parsing_failure", hash, terminal = true, requiredEngine = required,
            cause = kind?.takeIf { Regex("[a-z0-9_]{1,80}").matches(it) })
    }
    fun JsonObject.text(key: String): String {
        val value = getValue(key).jsonPrimitive
        require(value.isString)
        return value.content
    }
    fun JsonObject.flag(key: String): Boolean {
        val value = getValue(key).jsonPrimitive
        require(!value.isString) { "Invalid Reseam boolean field $key" }
        return value.boolean
    }
    val publisher = buildJsonObject {
        for (key in listOf("name", "author", "description", "public_key"))
            put(key, bundle.text(key))
    }
    require(Regex("[a-fA-F0-9]{64}").matches(publisher.getValue("public_key").jsonPrimitive.content))
    val inventory = response.getValue("patches").jsonArray.map { it.jsonObject }
    val declaredCount = bundle["patch_count"]
    if (declaredCount != null && declaredCount != JsonNull) {
        val count = (declaredCount as? JsonPrimitive)?.takeUnless { it.isString }?.content?.toIntOrNull()
        if (count != inventory.size)
            throw IncompletePatchInventory("Inspector patch count does not match its inventory")
    }
    val ids = inventory.mapNotNull { (it["id"] as? JsonPrimitive)?.contentOrNull }
    if (ids.size != ids.distinct().size)
        throw IncompletePatchInventory("Inspector repeated a patch ID")
    fun JsonObject.patchText(key: String): JsonElement {
        val value = getValue(key)
        require(value == JsonNull || value is JsonPrimitive && value.isString) {
            "Invalid Reseam patch $key"
        }
        return value
    }
    val patches = inventory.map { patch ->
            val name = patch.patchText("name")
            val hidden = patch.flag("hidden")
            val id = (patch["id"] as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
            val officialLabel = (patch["display_name"] as? JsonPrimitive)
                ?.takeIf { it.isString }?.contentOrNull?.takeIf { it.isNotBlank() }
            val publishedName = (name as? JsonPrimitive)?.contentOrNull
            val fallbackLabel = if (hidden && (publishedName.isNullOrBlank() || publishedName == id))
                reseamInternalDisplayName(id) else null
            val compatibility = patch.getValue("compatibility").jsonObject
            val packages = when (compatibility.text("kind")) {
                "universal" -> JsonNull
                "packages" -> compatibilityJson(compatibility.getValue("packages").jsonArray.map {
                    val entry = it.jsonObject
                    val rawVersions = entry["versions"]
                    val versions = if (rawVersions == null || rawVersions == JsonNull) JsonArray(emptyList())
                        else rawVersions.jsonArray
                    require(versions.all { version -> version is JsonPrimitive && version.isString })
                    entry.text("package") to if (versions.isEmpty()) JsonNull else versions
                })
                else -> error("Unsupported Reseam compatibility")
            }
            buildJsonObject {
                put("name", name)
                (officialLabel ?: fallbackLabel)?.let { put("display_name", it) }
                put("hidden", hidden)
                if (hidden) put("loader_excluded", true)
                put("description", patch.patchText("description"))
                put("use", patch.flag("enabled_by_default"))
                put("dependencies", patch.getValue("dependencies").jsonArray)
                put("compatiblePackages", packages)
                put("options", JsonArray(patch.getValue("options").jsonArray.map { value ->
                    val option = value.jsonObject
                    buildJsonObject {
                        for (key in listOf("key", "title", "description")) put(key, option.text(key))
                        put("required", option.flag("required"))
                        put("type", option.text("option_type"))
                        put("default", (option["default_value"] as? JsonObject)?.get("value") ?: JsonNull)
                        val values = (option["valid_values"] as? JsonArray)?.takeIf { it.isNotEmpty() }
                        put("values", values?.let {
                            buildJsonObject { it.forEach { value -> put(value.jsonPrimitive.content, value) } }
                        } ?: JsonNull)
                    }
                }))
            }
        }
    val published = JsonArray(patches)
    require(isPublishableJson(publisher) && isUsablePatchArray(published)) {
        "Reseam inspection contains unpublishable metadata"
    }
    return RuntimeResult(published, "verified", hash, runtime, reseamBundle = publisher,
        completenessVersion = if (runtime == LEGACY_RESEAM_RUNTIME) 5 else 1)
}

/** Supply an explicit key to older inspectors without changing their global trust store. */
internal fun reseamSigningKey(artifact: java.io.File): String? = runCatching {
    java.util.zip.ZipFile(artifact).use { archive ->
        val entry = archive.getEntry("manifest.pubkey") ?: return@use null
        require(entry.size == 32L)
        archive.getInputStream(entry).use { input ->
            val bytes = input.readNBytes(33)
            require(bytes.size == 32)
            bytes.joinToString("") { "%02x".format(it) }
        }
    }
}.getOrNull()

internal val firstNativeReseamEngine = PatcherVersion.parse("0.8.0")

/** Format 1 and JARs survived the switch to native inspection. Only early SDKs prefer the JVM. */
internal fun isLegacyJvmReseamContainer(artifact: java.io.File): Boolean = runCatching {
    java.util.zip.ZipFile(artifact).use { archive ->
        val entry = archive.getEntry("manifest.toml") ?: return@use false
        if (entry.size > 1024L * 1024L) return@use false
        val hasJar = archive.entries().asSequence().any { !it.isDirectory && it.name.endsWith(".jar", ignoreCase = true) }
        if (!hasJar) return@use false
        val bytes = archive.getInputStream(entry).use { it.readNBytes(1024 * 1024 + 1) }
        if (bytes.size > 1024 * 1024) return@use false
        val text = bytes.toString(Charsets.UTF_8)
        // This is only a routing hint. The chosen inspector verifies the signed manifest.
        val fields = text.lineSequence().map { it.substringBefore('#').trim() }
            .dropWhile { it != "[bundle]" }.drop(1).takeWhile { !it.startsWith('[') }
            .filter { it.contains('=') }
            .associate { it.substringBefore('=').trim() to it.substringAfter('=').trim() }
        if (fields["format_version"] != "1") return@use false
        // The earliest manifests predate the engine field and the signed patch inventory.
        val engine = fields["engine"] ?: return@use !text.contains("[[patches]]")
        val version = engine.removeSurrounding("\"").removeSurrounding("'")
        version.isBlank() || PatcherVersion.parse(version) < firstNativeReseamEngine
    }
}.getOrDefault(false)

private val versionedFamily = Regex("(Reseam|ReSeam|Morphe):[A-Za-z0-9._-]+")

internal fun canonicalBundleFamily(value: String?): String? = when (value) {
    "ReVanced:V3" -> "ReVanced:v21"
    "ReVanced:V4" -> "ReVanced:v22"
    "ReSeam" -> "Reseam"
    else -> if (value != null && versionedFamily.matches(value)) {
        if (value.startsWith("Morphe:")) "Morphe:V1" else "Reseam"
    } else value
}
