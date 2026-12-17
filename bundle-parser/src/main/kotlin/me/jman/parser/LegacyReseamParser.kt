package me.jman.parser

import java.io.File
import java.net.URLClassLoader
import java.security.KeyFactory
import java.security.Signature
import java.security.spec.X509EncodedKeySpec
import java.util.Base64
import java.util.IdentityHashMap
import java.util.concurrent.TimeUnit
import java.util.jar.JarFile
import java.util.zip.ZipFile
import kotlinx.serialization.json.*
import org.objectweb.asm.*

private data class ReseamExport(val owner: String, val name: String, val method: Boolean, val descriptor: String)

private fun readLegacyHeader(artifact: File, workspace: File): JsonObject {
    workspace.mkdirs()
    // A configured checkout owns its reader, even if the launch directory also contains scripts.
    val configDir = defaultRuntimeConfigFile().absoluteFile.parentFile
    val root = if (configDir.name == "config") configDir.parentFile else catalogProjectRoot()
    val script = File(root, "scripts/reseam_legacy.py")
    if (!script.isFile) throw RuntimeStartupFailure("Legacy Reseam container reader is missing")
    val headerFile = File(workspace, "manifest.json")
    val process = try {
        ProcessBuilder(System.getenv("PYTHON") ?: "python", script.absolutePath, artifact.absolutePath)
            .redirectOutput(headerFile).redirectError(ProcessBuilder.Redirect.DISCARD).start()
    } catch (error: java.io.IOException) {
        throw RuntimeStartupFailure("Could not start the legacy Reseam container reader", error)
    }
    try {
        if (!process.waitFor(15, TimeUnit.SECONDS))
            throw RuntimeStartupFailure("Legacy Reseam container reader timed out")
        val header = try {
            Json.parseToJsonElement(headerFile.readText()).jsonObject
        } catch (error: Exception) {
            throw RuntimeStartupFailure("Missing or invalid legacy Reseam reader response", error)
        }
        // Python itself can exit with code 2 before the reader even starts.
        if (process.exitValue() == 2 && header == buildJsonObject { put("failure_kind", "invalid_container") })
            throw IllegalArgumentException("Invalid legacy Reseam container")
        val publisher = header["publisher"] as? JsonObject
        val jars = header["jars"] as? JsonArray
        if (process.exitValue() != 0 || publisher == null || jars.isNullOrEmpty() ||
            listOf("name", "author", "description", "public_key").any { (publisher[it] as? JsonPrimitive)?.isString != true } ||
            jars.any { it !is JsonPrimitive || !it.isString } ||
            listOf("manifest", "signature").any { (header[it] as? JsonPrimitive)?.isString != true })
            throw RuntimeStartupFailure("Incomplete legacy Reseam reader response")
        return header
    } finally {
        if (process.isAlive) {
            runCatching { process.toHandle().descendants().forEach { it.destroyForcibly() } }
            process.destroyForcibly()
            process.waitFor(5, TimeUnit.SECONDS)
        }
    }
}

/** Early containers embed their matching JVM SDK, before the native CLI supported JSON inspection. */
internal fun inspectLegacyReseam(artifact: File, workspace: File): JsonObject {
    val header = readLegacyHeader(artifact, workspace)
    val publisher = header.getValue("publisher").jsonObject
    val keyHex = publisher.getValue("public_key").jsonPrimitive.content
    val keyBytes = keyHex.chunked(2).map { it.toInt(16).toByte() }.toByteArray()
    val prefix = byteArrayOf(0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00)
    val key = KeyFactory.getInstance("Ed25519").generatePublic(X509EncodedKeySpec(prefix + keyBytes))
    val verifier = Signature.getInstance("Ed25519")
    verifier.initVerify(key)
    verifier.update(Base64.getDecoder().decode(header.getValue("manifest").jsonPrimitive.content))
    require(verifier.verify(Base64.getDecoder().decode(header.getValue("signature").jsonPrimitive.content))) {
        "Legacy Reseam manifest signature is invalid"
    }
    val maxExtractedBytes = 128L * 1024 * 1024
    val jars = ZipFile(artifact).use { archive ->
        var extracted = 0L
        val buffer = ByteArray(64 * 1024)
        header.getValue("jars").jsonArray.mapIndexed { index, value ->
            val entry = archive.getEntry(value.jsonPrimitive.content)
                ?: error("Missing legacy Reseam JAR entry")
            require(entry.size <= maxExtractedBytes) { "Legacy Reseam archive exceeds extraction budget" }
            File(workspace, "$index.jar").also { target ->
                archive.getInputStream(entry).use { input ->
                    target.outputStream().use { output ->
                        while (true) {
                            val count = input.read(buffer)
                            if (count < 0) break
                            extracted += count
                            require(extracted <= maxExtractedBytes) {
                                "Legacy Reseam archive exceeds extraction budget"
                            }
                            output.write(buffer, 0, count)
                        }
                    }
                }
            }
        }
    }
    val patches = mutableListOf<JsonElement>()
    URLClassLoader(jars.map { it.toURI().toURL() }.toTypedArray(), ClassLoader.getPlatformClassLoader()).use { loader ->
        val oldContext = Thread.currentThread().contextClassLoader
        Thread.currentThread().contextClassLoader = loader
        try {
            val seen = IdentityHashMap<Any, Boolean>()
            val patchType = loader.loadClass("app.reseam.patch.ReseamPatch")
            fun visit(patch: Any, exportLabel: String? = null) {
                require(patchType.isInstance(patch)) { "Invalid legacy Reseam dependency" }
                if (seen.put(patch, true) != null) return
                require(seen.size <= 50000) { "Legacy Reseam patch graph exceeds its budget" }
                patches += legacyReseamPatch(patch, exportLabel)
                for (dependency in patch.property("getDependencies") as Iterable<*>) {
                    if (dependency != null && dependency !is String) visit(dependency)
                }
            }
            for (jar in jars) {
                for (export in reseamExports(jar)) {
                    val owner = loader.loadClass(export.owner)
                    val patch = if (export.method)
                        owner.patchGetter(export.name, export.descriptor).apply { isAccessible = true }.invoke(null)
                    else owner.declaredFields.single {
                        it.name == export.name && it.type == patchType
                    }.apply { isAccessible = true }.get(null)
                    require(patch != null) { "Legacy Reseam patch export is null" }
                    visit(patch, export.name.removePrefix("get"))
                }
            }
        } finally { Thread.currentThread().contextClassLoader = oldContext }
    }
    return buildJsonObject {
        put("bundles", JsonArray(listOf(JsonObject(publisher + ("problem" to JsonNull)))))
        put("patches", JsonArray(patches))
    }
}

private fun reseamExports(file: File): List<ReseamExport> {
    val exports = mutableListOf<ReseamExport>()
    JarFile(file).use { jar ->
        var totalClassBytes = 0L
        for (entry in jar.entries().asSequence().filter { it.name.endsWith(".class") &&
            !it.name.startsWith("META-INF/") && !it.name.startsWith("app/reseam/patch/") }) {
            val bytes = readPatchClass(jar, entry)
            totalClassBytes += bytes.size
            require(totalClassBytes <= 128L * 1024 * 1024) { "Legacy Reseam classes exceed inspection budget" }
            ClassReader(bytes).accept(object : ClassVisitor(Opcodes.ASM9) {
                    private lateinit var owner: String
                    override fun visit(version: Int, access: Int, name: String, signature: String?,
                                       superName: String?, interfaces: Array<out String>?) {
                        owner = name.replace('/', '.')
                    }
                    override fun visitField(access: Int, name: String, descriptor: String,
                                            signature: String?, value: Any?): FieldVisitor? {
                        if (access and Opcodes.ACC_STATIC != 0 &&
                            descriptor == "Lapp/reseam/patch/ReseamPatch;")
                            exports += ReseamExport(owner, name, false, descriptor)
                        return null
                    }
                    override fun visitMethod(access: Int, name: String, descriptor: String,
                                             signature: String?, exceptions: Array<out String>?): MethodVisitor? {
                        if (access and Opcodes.ACC_STATIC != 0 && access and Opcodes.ACC_PUBLIC != 0 &&
                            descriptor == "()Lapp/reseam/patch/ReseamPatch;")
                            exports += ReseamExport(owner, name, true, descriptor)
                        return null
                    }
            }, ClassReader.SKIP_CODE or ClassReader.SKIP_DEBUG or ClassReader.SKIP_FRAMES)
        }
    }
    return exports.sortedWith(compareBy({ it.owner }, { it.name }, { it.method }))
}

private fun Any.property(name: String): Any? = javaClass.methods.first { it.name == name && it.parameterCount == 0 }
    .apply { isAccessible = true }.invoke(this)
private fun Any.optionalGetter(name: String) =
    javaClass.methods.firstOrNull { it.name == name && it.parameterCount == 0 }?.apply { isAccessible = true }
private fun Any.optionalProperty(name: String): Any? = optionalGetter(name)?.invoke(this)
private fun Any?.jsonValue(): JsonElement = when (this) {
    null -> JsonNull
    is Boolean -> JsonPrimitive(this)
    is Number -> JsonPrimitive(this)
    is String -> JsonPrimitive(this)
    is Iterable<*> -> JsonArray(map { it.jsonValue() })
    is Array<*> -> JsonArray(map { it.jsonValue() })
    else -> if (javaClass.name == "app.reseam.patch.OptionPath") property("getPath").jsonValue()
        else error("Unsupported legacy Reseam metadata value: ${javaClass.name}")
}

private fun legacyReseamPatch(patch: Any, exportLabel: String? = null): JsonObject = buildJsonObject {
    val name = patch.property("getName") as? String
    val hidden = patch.optionalProperty("getHidden") as? Boolean ?: false
    put("name", name.jsonValue())
    if (hidden && name.isNullOrBlank()) {
        reseamInternalDisplayName(exportLabel ?: patch.javaClass.simpleName)?.let {
            put("display_name", it)
        }
    }
    put("description", patch.property("getDescription").jsonValue())
    put("hidden", hidden)
    if (hidden) put("loader_excluded", true)
    put("enabled_by_default", patch.property("getEnabled").jsonValue())
    put("dependencies", JsonArray((patch.property("getDependencies") as Iterable<*>).map { dependency ->
        if (dependency is String) JsonPrimitive(dependency)
        else requireNotNull(dependency).property("getName").jsonValue()
    }))
    val packages = patch.property("getCompatibleWith") as Iterable<*>
    val compatible = packages.map { item ->
        requireNotNull(item)
        buildJsonObject {
            put("package", item.property("getName").jsonValue())
            val versions = item.property("getVersions")
            put("versions", if (versions == null) JsonArray(emptyList()) else versions.jsonValue())
        }
    }
    val universal = patch.optionalProperty("getUniversal") as? Boolean ?: compatible.isEmpty()
    put("compatibility", buildJsonObject {
        put("kind", if (universal) "universal" else "packages")
        if (!universal) put("packages", JsonArray(compatible))
    })
    put("options", JsonArray((patch.property("getOptions") as Iterable<*>).map { item ->
        requireNotNull(item)
        val type = (item.optionalProperty("getType") ?: item.property("getKind")).toString()
        val normalized = when (type.lowercase()) {
            "stringlist", "string_list" -> "string_list"
            else -> type.lowercase()
        }
        val preferredGetter = when (normalized) {
            "string", "path" -> "getDefaultString"
            "bool", "boolean" -> "getDefaultBool"
            "int", "integer", "long" -> "getDefaultInt"
            "float", "double", "number" -> "getDefaultFloat"
            "string_list" -> "getDefaultStringList"
            else -> null
        }
        val fallbackGetters = sequenceOf(
            "getDefaultString", "getDefaultBool", "getDefaultInt", "getDefaultFloat", "getDefaultStringList"
        )
        // An active getter can return null. Only probe other types when the SDK lacks that getter.
        val getter = item.optionalGetter("getDefault") ?: preferredGetter?.let { item.optionalGetter(it) }
        val default = if (getter != null) getter.invoke(item)
            else fallbackGetters.firstNotNullOfOrNull { item.optionalProperty(it) }
        buildJsonObject {
            put("key", item.property("getKey").jsonValue())
            put("title", item.property("getTitle").jsonValue())
            put("description", item.property("getDescription").jsonValue())
            put("option_type", normalized)
            put("required", item.property("getRequired").jsonValue())
            put("valid_values", item.property("getValidValues").jsonValue())
            put("default_value", if (default == null) JsonNull else buildJsonObject {
                put("type", normalized)
                put("value", default.jsonValue())
            })
        }
    }))
}
