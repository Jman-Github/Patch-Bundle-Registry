package me.jman.parser

import java.io.File
import java.util.IdentityHashMap
import java.util.jar.JarFile
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.*
import org.objectweb.asm.*

internal const val MAX_PATCH_CLASS_BYTES = 8 * 1024 * 1024
private const val MAX_PATCH_CLASSES_TOTAL_BYTES = 256L * 1024 * 1024

/** Bound expanded ZIP class contents before giving a class to ASM. */
internal fun readPatchClass(jar: JarFile, entry: java.util.jar.JarEntry): ByteArray {
    require(entry.size in 1..MAX_PATCH_CLASS_BYTES.toLong()) { "Patch class exceeds inspection budget" }
    val bytes = try {
        jar.getInputStream(entry).use { it.readNBytes(MAX_PATCH_CLASS_BYTES + 1) }
    } catch (_: java.io.EOFException) {
        // Only EOF while inflating this class proves a broken entry, not EOF in a patcher.
        throw java.util.zip.ZipException("Truncated patch class")
    }
    require(bytes.size in 1..MAX_PATCH_CLASS_BYTES) { "Patch class exceeds inspection budget" }
    return bytes
}

internal fun requireJvmPatchClasses(file: File) {
    JarFile(file).use { jar ->
        if (jar.entries().asSequence().none {
            !it.isDirectory && it.name.endsWith(".class") && !it.name.startsWith("META-INF/")
        }) throw IncompletePatchInventory("Bundle contains no loadable JVM patch classes")
    }
}

// A patcher can read a class before the export audit. On EOF, confirm that the
// archive itself fails to inflate before treating the patcher's I/O as corrupt.
internal fun hasCorruptPatchClass(file: File): Boolean = try {
    JarFile(file).use { jar ->
        var remaining = MAX_PATCH_CLASSES_TOTAL_BYTES
        for (entry in jar.entries()) {
            if (entry.isDirectory || !entry.name.endsWith(".class") || entry.name.startsWith("META-INF/")) continue
            if (entry.size > remaining) return@use false
            remaining -= readPatchClass(jar, entry).size
        }
        false
    }
} catch (_: java.util.zip.ZipException) {
    true
} catch (_: Exception) {
    false
}

private data class PatchExport(val owner: String, val member: String, val method: Boolean,
                               val descriptor: String, val type: String) {
    val singleton get() = !method && member == "INSTANCE" && type == owner.replace('.', '/')
}

private data class PatchDeclarations(val parents: Map<String, String?>, val members: List<PatchExport>,
                                     val hasLegacyMarkers: Boolean)

/** Enumerate declared JVM patch exports independently of loaders that filter unnamed patches. */
private fun patchDeclarations(file: File): PatchDeclarations {
    val parents = mutableMapOf<String, String?>()
    val members = mutableListOf<PatchExport>()
    var hasLegacyMarkers = false
    JarFile(file).use { jar ->
        var totalBytes = 0L
        for (entry in jar.entries().asSequence()) {
            if (!entry.name.endsWith(".class") || entry.name.startsWith("META-INF/")) continue
            val bytes = readPatchClass(jar, entry)
            totalBytes += bytes.size
            require(totalBytes <= MAX_PATCH_CLASSES_TOTAL_BYTES) { "Patch classes exceed inspection budget" }
            ClassReader(bytes).accept(object : ClassVisitor(Opcodes.ASM9) {
                    private lateinit var owner: String
                    override fun visit(version: Int, access: Int, name: String, signature: String?,
                                       superName: String?, interfaces: Array<out String>?) {
                        owner = name
                        parents[name] = superName
                    }
                    override fun visitAnnotation(descriptor: String, visible: Boolean): AnnotationVisitor? {
                        if (descriptor in legacyPatchMarkers) hasLegacyMarkers = true
                        return null
                    }
                    private fun add(access: Int, name: String, type: Type, method: Boolean,
                                    descriptor: String) {
                        if (access and Opcodes.ACC_PUBLIC != 0 && access and Opcodes.ACC_STATIC != 0 &&
                            type.sort == Type.OBJECT)
                            members += PatchExport(owner.replace('/', '.'), name, method, descriptor, type.internalName)
                    }
                    override fun visitField(access: Int, name: String, descriptor: String,
                                            signature: String?, value: Any?): FieldVisitor? {
                        add(access, name, Type.getType(descriptor), false, descriptor)
                        return null
                    }
                    override fun visitMethod(access: Int, name: String, descriptor: String,
                                             signature: String?, exceptions: Array<out String>?): MethodVisitor? {
                        if (Type.getArgumentTypes(descriptor).isEmpty())
                            add(access, name, Type.getReturnType(descriptor), true, descriptor)
                        return null
                    }
            }, ClassReader.SKIP_CODE or ClassReader.SKIP_DEBUG or ClassReader.SKIP_FRAMES)
        }
    }
    return PatchDeclarations(parents, members, hasLegacyMarkers)
}

private val patchFamilies = buildMap {
    for (namespace in listOf("app/morphe/patcher", "app/revanced/patcher")) {
        for (type in listOf("Patch", "BytecodePatch", "ResourcePatch", "RawResourcePatch"))
            put("$namespace/patch/$type", namespace)
    }
}

// Keep the first external superclass for the selected runtime. It may supply
// a patch subtype absent from both representations of a hybrid bundle.
private fun PatchDeclarations.exportRoot(type: String): String? {
    var current: String? = type
    val seen = mutableSetOf<String>()
    while (current != null && seen.add(current)) {
        if (current == "java/lang/Object") return null
        if (current in patchFamilies || current !in parents) return current
        current = parents[current]
    }
    return null
}

private fun Class<*>.patchFamily(): String? {
    var parent = superclass
    while (parent != null) {
        patchFamilies[parent.name.replace('.', '/')]?.let { return it }
        parent = parent.superclass
    }
    return null
}

private fun matchesPatchType(type: String, namespace: String?, loader: ClassLoader?): Boolean {
    val family = patchFamilies[type] ?: try {
        loader?.loadClass(type.replace('/', '.'))?.patchFamily()
    } catch (_: ClassNotFoundException) {
        null
    } catch (_: LinkageError) {
        null
    }
    return family != null && (namespace == null || namespace == family)
}

private fun PatchDeclarations.patchExports(namespace: String, loader: ClassLoader? = null): List<PatchExport> {
    val types = mutableMapOf<String, Boolean>()
    return members.filter { member ->
        types.getOrPut(member.type) {
            exportRoot(member.type)?.let { matchesPatchType(it, namespace, loader) } == true
        }
    }
}

internal fun declaredPatchExportCount(file: File, namespace: String): Int = patchDeclarations(file).patchExports(namespace).size

internal fun hasUninspectedExports(file: File, annotated: Set<String>, loader: ClassLoader?,
                                   requiredTypes: Set<String>): Boolean {
    val declarations = patchDeclarations(file)
    return declarations.members.any { member ->
        // Kotlin objects expose themselves as INSTANCE. The reader already
        // inspected that class, but cannot infer metadata for separate exports.
        val singleton = member.singleton && member.owner in annotated
        !singleton && declarations.exportRoot(member.type)?.let {
            it in requiredTypes || matchesPatchType(it, null, loader)
        } == true
    }
}

@Serializable
internal data class DexExports(
    val types: Set<String>, val differences: Set<String>, val annotated: Boolean,
    val requiredTypes: Map<String, Set<String>> = emptyMap(),
    val requireExport: Boolean = true
) {
    fun needsAnnotationCheck() = types.none { it in patchFamilies } && differences.none { it in patchFamilies }

    // A candidate that lacks a subtype cannot prove an overlap agrees or that
    // the loader returned all exports. Keep evidence per patcher family.
    fun resolveTypes(classpaths: Map<String, List<String>>): DexExports {
        val external = (types + differences).filter { it !in patchFamilies && !it.startsWith("java/") }
        if (external.isEmpty()) return this
        val conflicts = differences.toMutableSet()
        val required = mutableMapOf<String, MutableSet<String>>()
        val unreadable = mutableSetOf<String>()
        val resolved = mutableSetOf<String>()
        for ((loader, paths) in classpaths) {
            val legacy = loader == "revanced-legacy" || loader == "revanced-v3"
            for (path in paths.distinct()) {
                val files = try {
                    checkedRuntimeClasspath(path, loader)
                } catch (_: RuntimeStartupFailure) {
                    // A broken installation may be the only one that provides a
                    // subtype. Absence from an older runtime is not proof otherwise.
                    unreadable.addAll(external)
                    continue
                }
                val urls = files.map { it.toURI().toURL() }.toTypedArray()
                ChildFirstRuntimeClassLoader(urls, legacy, ClassLoader.getSystemClassLoader()).use { runtime ->
                    for (type in external) {
                        val namespace = try {
                            val family = runtime.loadClass(type.replace('/', '.')).patchFamily()
                            resolved += type
                            family
                        } catch (_: ClassNotFoundException) {
                            continue
                        } catch (_: RuntimeStartupFailure) {
                            unreadable += type
                            continue
                        } ?: continue
                        if (type in differences) conflicts += "$namespace/patch/Patch"
                        if (type in types) required.getOrPut(namespace) { mutableSetOf() } += type
                    }
                }
            }
        }
        if (!resolved.containsAll(unreadable))
            throw RuntimeStartupFailure("Could not resolve export types across installed patchers")
        return copy(differences = conflicts, requiredTypes = required)
    }

    fun accepts(namespace: String?, loader: ClassLoader? = null, defer: Boolean = false): Boolean {
        fun matches(type: String) = matchesPatchType(type, namespace, loader)
        if (differences.any(::matches)) return false
        // The standalone annotation reader checks each member against these
        // types itself. Its own annotated INSTANCE is not a separate export.
        if (!defer && loader != null && requiredTypes.any { (family, required) ->
                (namespace == null || family == namespace) && required.any { !matchesPatchType(it, family, loader) }
            }) return false
        return !requireExport || namespace == null && annotated || types.any(::matches) ||
            defer && types.any { it !in patchFamilies && !it.startsWith("java/") && it !in differences }
    }
}

private fun PatchDeclarations.roots(exports: Collection<PatchExport>) =
    exports.map { it.type }.toSet().mapNotNullTo(mutableSetOf()) { exportRoot(it) }

// A JVM loader may legitimately return an empty collection. Only require the
// external patch types that another compatible installation can identify.
internal fun jvmExports(file: File): DexExports {
    val declarations = patchDeclarations(file)
    return DexExports(declarations.roots(declarations.members), emptySet(), annotated = false, requireExport = false)
}

// Compare complete field and method descriptors before filtering by patch type.
// Both sides use the merged hierarchy, including classes present in only one format.
internal fun dexExports(merged: File, translated: File, overlaps: Set<String>): DexExports {
    val declarations = patchDeclarations(merged)
    fun PatchDeclarations.shared() = members.filterTo(mutableSetOf()) {
        it.owner.replace('.', '/') + ".class" in overlaps
    }
    val differences = if (overlaps.isEmpty()) emptySet() else {
        val jvm = declarations.shared()
        val dex = patchDeclarations(translated).shared()
        declarations.roots((jvm - dex) + (dex - jvm))
    }
    return DexExports(declarations.roots(declarations.members), differences, annotated = false)
}

// JVM names alone cannot distinguish fields of different types or getters
// that differ only by return type. Public audits must not resolve unrelated
// private signatures, which can refer to Android classes absent on the JVM.
internal fun Class<*>.patchGetter(name: String, descriptor: String) =
    getMethod(name).takeIf { it.declaringClass == this && Type.getMethodDescriptor(it) == descriptor }
        ?: methods.single { it.declaringClass == this && it.name == name && Type.getMethodDescriptor(it) == descriptor }

private fun Class<*>.patchField(name: String, descriptor: String) =
    getField(name).takeIf { it.declaringClass == this && Type.getDescriptor(it.type) == descriptor }
        ?: fields.single { it.declaringClass == this && it.name == name && Type.getDescriptor(it.type) == descriptor }

internal fun completePatchMetadata(
    file: File, loader: ClassLoader, namespace: String, loaded: List<Any>,
    convert: (Any) -> JsonObject
): JsonArray = completePatchMetadata(file, loader, namespace, loaded, null, convert)

internal fun completePatchMetadata(
    file: File, loader: ClassLoader, namespace: String, loaded: List<Any>,
    requiredInstances: Map<String, Int>?, convert: (Any) -> JsonObject
): JsonArray {
    requireJvmPatchClasses(file)
    val patches = mutableListOf<JsonObject>()
    val labels = IdentityHashMap<Any, String>()
    val declarations = patchDeclarations(file)
    val singletons = mutableMapOf<String, Any>()
    val fields = IdentityHashMap<Any, Boolean>()
    val exports = declarations.patchExports(namespace, loader).map { export ->
        try {
            val owner = loader.loadClass(export.owner)
            val patch = if (export.method) owner.patchGetter(export.member, export.descriptor).invoke(null)
                else owner.patchField(export.member, export.descriptor).get(null)
            if (patch == null) throw IncompletePatchInventory("Patch export returned null")
            if (!export.method) fields[patch] = true
            if (export.singleton) singletons[export.owner] = patch
            val member = if (export.method && export.member.startsWith("get")) export.member.drop(3) else export.member
            labels.putIfAbsent(patch, member.replace(Regex("([a-z0-9])([A-Z])"), "$1 $2")
                .replaceFirstChar { it.uppercaseChar() })
            patch
        } catch (error: Exception) {
            throw IncompletePatchInventory("Could not inspect " + export.owner + "." + export.member).apply { initCause(error) }
        }
    }
    val rawConverted = IdentityHashMap<Any, JsonObject>()
    fun rawMetadata(patch: Any) = rawConverted.getOrPut(patch) { convert(patch) }
    val annotations = if (namespace == "app/revanced/patcher" && declarations.hasLegacyMarkers)
        legacyInstanceAnnotations(file, loaded, ::rawMetadata) else emptyMap()
    val missing = annotations.toMutableMap()
    fun publishedMetadata(raw: JsonObject, annotation: JsonObject?): JsonObject {
        if (annotation == null) return if (raw["use"] == JsonNull && namespace == "app/revanced/patcher")
            JsonObject(raw + ("use" to JsonPrimitive(true))) else raw
        // The runtime owns nonblank names and explicit flags. Both returned and
        // omitted singletons can rely on annotations for the remaining fields.
        return JsonObject(annotation + raw.filterValues { value ->
            when (value) {
                JsonNull -> false
                is JsonArray -> value.isNotEmpty()
                is JsonObject -> value.isNotEmpty()
                is JsonPrimitive -> value.content.isNotBlank()
            }
        })
    }
    val converted = IdentityHashMap<Any, JsonObject>()
    // Workers have separate class loaders. Compare binary names and published
    // names by occurrence. A static field cannot replace an independent object.
    val observedInstances by lazy {
        converted.entries.groupingBy { (patch, metadata) ->
            val key = JsonArray(listOf(JsonPrimitive(patch.javaClass.name), metadata["name"] ?: JsonNull,
                JsonPrimitive(fields.containsKey(patch))))
            sha256(key.toString().encodeToByteArray())
        }.eachCount()
    }
    fun omittedMetadata(patch: Any): JsonObject {
        val value = rawMetadata(patch)
        // An annotation cannot excuse a named export missing from the loader.
        if (!(value["name"] as? JsonPrimitive)?.contentOrNull.isNullOrBlank())
            throw IncompletePatchInventory("Public loader omitted a named patch export", observedInstances)
        return value
    }
    fun helperMetadata(patch: Any): JsonObject {
        val value = publishedMetadata(omittedMetadata(patch), null)
        return buildJsonObject {
            value.forEach { (key, field) -> put(key, field) }
            put("loader_excluded", true)
            labels[patch]?.let { put("display_name", it) }
        }
    }
    val unmatchedLoaded = mutableMapOf<Pair<Class<*>, JsonObject>, Int>()
    var matchedExport = false
    for (patch in loaded) {
        if (!converted.containsKey(patch)) {
            val raw = rawMetadata(patch)
            // Reserve exact export identities first. An omitted export with identical metadata
            // must not consume the occurrence belonging to a later, returned static field.
            if (labels.containsKey(patch)) matchedExport = true
            else {
                val key = patch.javaClass to raw
                unmatchedLoaded[key] = unmatchedLoaded.getOrDefault(key, 0) + 1
            }
            if (namespace == "app/morphe/patcher" &&
                (raw["name"] as? JsonPrimitive)?.contentOrNull.isNullOrBlank())
                throw IncompletePatchInventory("Morphe public loader returned a patch without a name")
            val metadata = publishedMetadata(raw, annotations[patch.javaClass.name])
            converted[patch] = metadata
            missing.remove(patch.javaClass.name)
            patches += metadata
        }
    }
    if (requiredInstances != null) {
        val observed = observedInstances
        if (observed.isEmpty() || requiredInstances.any { (key, count) -> observed.getOrDefault(key, 0) < count })
            throw IncompletePatchInventory("Fallback omitted previously loaded patch instances", observed)
    }
    // A missing annotated singleton is the patch itself, not a second helper.
    // Keep its runtime options and metadata, filling gaps from the annotation.
    val seenExports = IdentityHashMap<Any, Boolean>()
    for ((type, annotation) in missing) {
        val singleton = singletons[type]
        if (singleton == null) {
            patches += annotation
            continue
        }
        val raw = omittedMetadata(singleton)
        seenExports[singleton] = true
        patches += publishedMetadata(raw, annotation)
    }
    // A field has a stable identity, even if a getter aliases it. Only a
    // getter can recreate a patch of the same class with the same metadata.
    for (patch in exports) {
        if (converted.containsKey(patch) || seenExports.put(patch, true) != null) continue
        val key = patch.javaClass to rawMetadata(patch)
        val matches = unmatchedLoaded.getOrDefault(key, 0)
        if (!fields.containsKey(patch) && matches > 0) {
            unmatchedLoaded[key] = matches - 1
            matchedExport = true
        } else patches += helperMetadata(patch)
    }
    // An empty or unrelated loader result is not evidence for an annotated
    // bundle. Audit named exports first, before allowing a bytecode fallback.
    if (missing.isNotEmpty() && !matchedExport && loaded.none { it.javaClass.name.replace('.', '/') in declarations.parents })
        throw IncompletePatchInventory("Loader omitted annotated patch metadata")
    return JsonArray(patches)
}
