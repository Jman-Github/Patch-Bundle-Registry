package me.jman.parser

import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.lang.reflect.InvocationTargetException
import java.lang.reflect.Method
import java.lang.reflect.Modifier
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.net.URLClassLoader
import java.util.concurrent.TimeUnit
import java.util.jar.JarFile
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject

private const val PATCHER22_CLASSPATH_PROPERTY = "revanced.patcher22.classpath"
private const val LEGACY_PATCHER_CLASSPATH_PROPERTY = "revanced.patcher21.classpath"
private const val BUNDLE_SIZE_ERROR = "Bundle exceeds download size limit"

inline fun <T> List<T>.forEachGroupLogged(groupName: (T) -> String, action: (T) -> Unit) {
    for (item in this) {
        val parallel = Thread.currentThread().name.startsWith("catalog-extractor-")
        println(if (parallel) groupName(item) else "::group::${groupName(item)}")
        try {
            action(item)
        } finally {
            if (!parallel) println("::endgroup::")
        }
    }
}

// A login page can start with a comment or a form. Neither JSON nor an archive starts with markup.
internal fun emptyOrMarkup(text: String): Boolean =
    text.firstOrNull { !it.isWhitespace() && it != '\uFEFF' }.let { it == null || it == '<' }

// A proxy can return a text error with HTTP 200. Trust archive bytes over a mislabeled response.
private fun nonBundleResponse(type: String, prefix: ByteArray): Boolean {
    if (prefix.size >= 2 && prefix[0] == 'P'.code.toByte() && prefix[1] == 'K'.code.toByte()) return false
    val mediaType = type.substringBefore(';').trim().lowercase()
    if (mediaType.startsWith("text/") || mediaType == "application/json" ||
        mediaType.endsWith("+json") || mediaType.endsWith("+xml") || mediaType == "application/xml") return true
    val text = prefix.decodeToString().trimStart { it.isWhitespace() || it == '\uFEFF' }
    return text.isEmpty() || text.first() in "<[{"
}

fun downloadToFile(url: URL, outputFile: File) = downloadToFile(url, outputFile, gitHostHeaders(url))

internal fun downloadToFile(url: URL, outputFile: File, originCredentials: Map<String, String>,
                            bundleDeadline: Long = Long.MAX_VALUE) {
    val maximum = System.getProperty("catalog.download.max_bytes", "268435456").toLong()
    val seconds = System.getProperty("catalog.download.timeout_seconds", "120").toLong()
    require(maximum in 1..1_073_741_824L && seconds in 1..600)
    val deadline = minOf(bundleDeadline, System.nanoTime() + TimeUnit.SECONDS.toNanos(seconds))
    require(url.userInfo == null) { "Bundle download URL must not contain credentials" }
    try {
        if (url.protocol == "http" || url.protocol == "https") {
            val response = outputFile.outputStream().use { output ->
                downloadHttp(url, output, originCredentials, deadline, maximum, BUNDLE_SIZE_ERROR)
            }
            when (val code = response.statusCode()) {
                HttpURLConnection.HTTP_OK -> {
                    val type = response.headers().firstValue("Content-Type").orElse("")
                    val prefix = outputFile.inputStream().use { it.readNBytes(1024) }
                    if (nonBundleResponse(type, prefix))
                        throw IOException("Expected a bundle download")
                }
                404, 410 -> throw FileNotFoundException("HTTP $code")
                else -> throw IOException("HTTP $code")
            }
            return
        }
        require(url.protocol == "file" && url.host.isNullOrEmpty()) { "Unsupported bundle URL" }
        val connection = url.openConnection()
        require(connection.contentLengthLong <= maximum) { BUNDLE_SIZE_ERROR }
        connection.getInputStream().use { input ->
            outputFile.outputStream().use { output ->
                val buffer = ByteArray(64 * 1024)
                var size = 0L
                while (true) {
                    val count = input.read(buffer)
                    require(deadline - System.nanoTime() > 0) { "Bundle download deadline exceeded" }
                    if (count < 0) break
                    size += count
                    require(size <= maximum) { BUNDLE_SIZE_ERROR }
                    output.write(buffer, 0, count)
                }
            }
        }
    } catch (error: Exception) {
        outputFile.delete()
        throw error
    }
}

// Some patchers create a URLClassLoader with the system loader as its implicit parent.
// Share the selected runtime with those loaders, but never expose the inspected bundle.
internal class WorkerSystemClassLoader(parent: ClassLoader) : ClassLoader(parent) {
    @Volatile var delegate: ClassLoader = parent
    override fun loadClass(name: String, resolve: Boolean): Class<*> = delegate.loadClass(name)
    override fun getResource(name: String): URL? = delegate.getResource(name)
    override fun getResources(name: String): java.util.Enumeration<URL> = delegate.getResources(name)
}

internal inline fun <T> withRuntimeLoader(
    classpath: List<File>, bundle: File, allowLegacyShims: Boolean, block: (ClassLoader) -> T
): T {
    val system = ClassLoader.getSystemClassLoader()
    val worker = system as? WorkerSystemClassLoader
    val urls = classpath.map { it.toURI().toURL() }.toTypedArray()
    return ChildFirstRuntimeClassLoader(urls, allowLegacyShims, worker?.parent ?: system).use { runtime ->
        URLClassLoader(arrayOf(bundle.toURI().toURL()), runtime).use { bundleLoader ->
            val thread = Thread.currentThread()
            val previous = thread.contextClassLoader
            worker?.delegate = runtime
            try {
                // Only the adapted patcher constructors use this as their explicit parent.
                thread.contextClassLoader = bundleLoader
                block(bundleLoader)
            } finally {
                if (worker != null) worker.delegate = worker.parent
                thread.contextClassLoader = previous
                runtime.checkClassReads()
            }
        }
    }
}

internal class ChildFirstRuntimeClassLoader(
    urls: Array<URL>,
    private val allowLegacyShims: Boolean,
    parent: ClassLoader
) : URLClassLoader(urls, parent) {
    init {
        setDefaultAssertionStatus(false)
    }

    private fun isBlockedFromParent(name: String): Boolean {
        if (name.startsWith("me.jman.parser.")) return true
        return !allowLegacyShims && (
            name.startsWith("app.revanced.") ||
                name.startsWith("app.morphe.") ||
                name.startsWith("com.android.tools.smali.")
            )
    }

    private fun isBlockedResourceFromParent(name: String): Boolean {
        if (name.startsWith("me/jman/parser/")) return true
        return !allowLegacyShims && (
            name.startsWith("app/revanced/") ||
                name.startsWith("app/morphe/") ||
                name.startsWith("com/android/tools/smali/")
            )
    }

    private fun legacyOverride(resource: String): URL? {
        if (!allowLegacyShims || !resource.endsWith(".class")) return null
        val patcher = "app/revanced/patcher/"
        if (!resource.startsWith(patcher)) return null
        // The DSL and its nested classes must share the runtime's Opcode and Fingerprint types.
        return when (resource.removePrefix(patcher).removeSuffix(".class").substringBefore('$')) {
            "FingerprintKt", "FingerprintBuilder", "InstructionFilter", "InstructionFilterKt",
            "InstructionLocation", "StringComparisonType", "StringFilter", "LiteralFilter",
            "MethodCallFilter", "FieldAccessFilter", "OpcodeFilter", "CheckCastFilter",
            "NewInstanceFilter", "AnyInstruction" -> parent.getResource(resource)
            else -> null
        }
    }

    // Discovery can catch a class-loading exception and try another facade.
    // Remember failures reading or defining installed classes. The publisher's
    // own classes are defined by the separate bundle loader.
    @Volatile private var readFailure: RuntimeStartupFailure? = null

    fun checkClassReads() {
        readFailure?.let { throw it }
    }

    private fun failedClassRead(error: Throwable): Nothing {
        throw RuntimeStartupFailure("Could not load patcher runtime class", error).also { readFailure = it }
    }

    override fun findClass(name: String): Class<*> = try {
        findRuntimeClass(name)
    } catch (error: ClassNotFoundException) {
        // A missing optional facade is normal. URLClassLoader wraps actual
        // read failures in the same exception, with an I/O cause.
        if (error.cause !is IOException) throw error
        failedClassRead(error)
    } catch (error: Exception) {
        // The compatibility adapters parse class bytes with ASM before defineClass.
        failedClassRead(error)
    } catch (error: LinkageError) {
        // Defining installed bytes can also fail on a wrong binary name or
        // missing superclass. A linkage error inside a patcher call is separate.
        failedClassRead(error)
    }

    private fun findRuntimeClass(name: String): Class<*> {
        patcherJarLoaderBytes(name)?.let { return defineClass(name, it, 0, it.size) }
        if (allowLegacyShims) {
            legacyMethodReferenceBytes(name)?.let { return defineClass(name, it, 0, it.size) }
        }
        // Define the compatibility facade here, not in the parser's loader, so its
        // signatures refer to the same patcher and smali types as the runtime.
        val shim = legacyOverride(name.replace('.', '/') + ".class") ?: return super.findClass(name)
        val bytes = shim.openStream().use { it.readBytes() }
        return defineClass(name, bytes, 0, bytes.size)
    }

    override fun loadClass(name: String, resolve: Boolean): Class<*> = synchronized(getClassLoadingLock(name)) {
        findLoadedClass(name)?.let {
            if (resolve) resolveClass(it)
            return it
        }
        // The parser passes callbacks into loadPatches. Share their interfaces,
        // but let Kotlin's Reflection class see its own runtime's kotlin-reflect.
        if (name.startsWith("java.") || name.startsWith("javax.") ||
            name.startsWith("jdk.") || name.startsWith("sun.") ||
            name.startsWith("org.w3c.") || name.startsWith("org.xml.") ||
            name == "kotlin.Function" || name.startsWith("kotlin.jvm.functions.")) {
            return super.loadClass(name, resolve)
        }
        try {
            val loaded = findClass(name)
            if (resolve) resolveClass(loaded)
            return loaded
        } catch (_: ClassNotFoundException) {
            if (isBlockedFromParent(name)) throw ClassNotFoundException(name)
            return super.loadClass(name, resolve)
        }
    }

    override fun getResource(name: String): URL? =
        legacyOverride(name) ?: findResource(name) ?: if (isBlockedResourceFromParent(name)) null else super.getResource(name)

    override fun getResources(name: String): java.util.Enumeration<URL> {
        val child = findResources(name).toList()
        if (isBlockedResourceFromParent(name)) return java.util.Collections.enumeration(child)
        val parent = super.getResources(name).toList()
        return java.util.Collections.enumeration((listOfNotNull(legacyOverride(name)) + child + parent).distinct())
    }
}

fun generatePatchesFromUrl(uri: URI): String = generatePatchesFromUrl(uri) {}

internal fun generatePatchesFromUrl(uri: URI, requiredInstances: Map<String, Int>? = null,
                                    checkExports: (ClassLoader) -> Unit): String {
    val classpathFiles = runtimeClasspathFiles(
        PATCHER22_CLASSPATH_PROPERTY,
        "Modern patcher 22 classpath"
    )
    val patchesFile = File.createTempFile("patches-modern", ".jar")
    try {
        downloadToFile(uri.toURL(), patchesFile)

        withRuntimeLoader(classpathFiles, patchesFile, allowLegacyShims = false) { classLoader ->
            checkExports(classLoader)
            val patches = loadModernPatchesFromJar(patchesFile, classLoader, classpathFiles)
            return completePatchMetadata(patchesFile, classLoader, "app/revanced/patcher", patches,
                requiredInstances, ::convertRevancedPatch).toString()
        }
    } finally {
        patchesFile.delete()
    }
}

fun generatePatchesFromUrlWithLegacyPatcher(uri: URI): String = generatePatchesFromUrlWithLegacyPatcher(uri) {}

internal fun generatePatchesFromUrlWithLegacyPatcher(uri: URI, requiredInstances: Map<String, Int>? = null,
                                                     checkExports: (ClassLoader) -> Unit): String {
    val classpathFiles = runtimeClasspathFiles(
        LEGACY_PATCHER_CLASSPATH_PROPERTY,
        "Legacy patcher classpath"
    )
    val patchesFile = File.createTempFile("patches-legacy", ".jar")
    try {
        downloadToFile(uri.toURL(), patchesFile)

        withRuntimeLoader(classpathFiles, patchesFile, allowLegacyShims = true) { classLoader ->
            checkExports(classLoader)
            val patches = loadModernPatchesFromJar(patchesFile, classLoader, classpathFiles)
            return completePatchMetadata(patchesFile, classLoader, "app/revanced/patcher", patches,
                requiredInstances, ::convertRevancedPatch).toString()
        }
    } finally {
        patchesFile.delete()
    }
}

// Only an absent facade warrants discovery of another API. Defer initialization
// until invocation so the worker sees the cause if startup fails.
private fun ClassLoader.optionalFacade(name: String): Class<*>? = try {
    loadClass(name)
} catch (_: ClassNotFoundException) {
    null
}

internal fun generateV3PatchList(file: File, checkExports: (ClassLoader) -> Unit = {},
                                requiredInstances: Map<String, Int>? = null): JsonArray {
    val classpath = runtimeClasspathFiles(LEGACY_PATCHER_CLASSPATH_PROPERTY, "V3 patcher classpath")
    return withRuntimeLoader(classpath, file, allowLegacyShims = true) { loader ->
        checkExports(loader)
        val direct = loader.optionalFacade("app.revanced.patcher.PatchBundleLoader\$Jar")
        val loaded = if (direct != null) {
            direct.getConstructor(Array<File>::class.java).newInstance(arrayOf(file))
        } else {
            val type = loader.loadClass("app.revanced.patcher.util.patch.PatchBundle\$Jar")
            val archive = type.getConstructor(String::class.java).newInstance(file.absolutePath)
            type.getMethod("loadPatches").invoke(archive)
        }
        val patches = loadedPatchObjects(loaded)
        if (patches.any { it is Class<*> }) {
            if (requiredInstances != null)
                throw IncompletePatchInventory("V3 fallback must account for named patch instances")
            if (patches.any { it !is Class<*> })
                throw IncompletePatchInventory("V3 loader returned both patch classes and instances", emptyMap())
            parseLegacyPatchBundle(file, patches.filterIsInstance<Class<*>>().map { it.name }.toSet(), loader)
        } else completePatchMetadata(file, loader, "app/revanced/patcher", patches, requiredInstances, ::convertRevancedPatch)
    }
}

internal fun runtimeClasspathFiles(propertyName: String, displayName: String): List<File> {
    val classpathProperty = System.getProperty(propertyName)
        ?.takeIf { it.isNotBlank() }
        ?: throw RuntimeStartupFailure("$displayName is not configured.")
    return checkedRuntimeClasspath(classpathProperty, displayName)
}

internal fun checkedRuntimeClasspath(classpath: String, displayName: String): List<File> {
    val classpathFiles = classpath
        .split(File.pathSeparator)
        .map { it.trim() }
        .filter { it.isNotEmpty() }
        .map(::File)

    // Never run an audit with only the surviving part of an installation.
    if (classpathFiles.isEmpty()) throw RuntimeStartupFailure("$displayName is empty.")
    for (entry in classpathFiles) {
        if (!entry.canRead() || !(entry.isFile || entry.isDirectory))
            throw RuntimeStartupFailure("$displayName is incomplete.")
        // A readable, truncated dependency can be silently skipped by URLClassLoader.
        if (entry.isFile) openRuntimeJar(entry).close()
    }

    return classpathFiles
}

// Keep installation errors separate from errors opening the publisher's archive.
private fun openRuntimeJar(file: File): JarFile = try {
    JarFile(file)
} catch (error: IOException) {
    throw RuntimeStartupFailure("Could not open patcher classpath JAR", error)
}

private fun loadModernPatchesFromJar(
    patchesFile: File,
    modernClassLoader: ClassLoader,
    classpathFiles: List<File>
): List<Any> {
    // Newer patcher facades accept enumerated class names instead of a file callback.
    val facade = modernClassLoader.optionalFacade("app.revanced.patcher.patch.PatchKt")
    val legacyFacade = facade?.methods?.firstOrNull {
        it.name == "loadPatchesFromJar" &&
            it.parameterTypes.contentEquals(arrayOf(Set::class.java))
    }
    if (legacyFacade != null) {
        return loadedPatchObjects(legacyFacade.invoke(null, setOf(patchesFile)))
    }
    val enumeratedLoader = facade?.methods?.firstOrNull {
        it.name == "getPatches" && it.parameterCount == 2 &&
            List::class.java.isAssignableFrom(it.parameterTypes[0]) &&
            ClassLoader::class.java.isAssignableFrom(it.parameterTypes[1])
    }
    if (enumeratedLoader != null) {
        val loaded = enumeratedLoader.invoke(null, readJarClassNames(patchesFile), modernClassLoader)
        return loadedPatchObjects(loaded)
    }
    val loadMethods = findStaticMethodsInPackage(
        classLoader = modernClassLoader,
        classpathFiles = classpathFiles,
        packagePathPrefix = "app/revanced/patcher/patch/",
        methodName = "loadPatches"
    ) { method ->
        method.isModernLoadPatchesWithClassLoader() || method.isModernLoadPatchesDefault()
    }
    val loadMethod = loadMethods.firstOrNull(Method::isModernLoadPatchesWithClassLoader)
        ?: loadMethods.firstOrNull(Method::isModernLoadPatchesDefault)
        ?: throw NoSuchMethodException("loadPatches was not found in app/revanced/patcher/patch/.")

    val patches = try {
        invokeModernLoadPatches(loadMethod, patchesFile, modernClassLoader)
    } catch (e: InvocationTargetException) {
        val target = e.targetException ?: e
        throw IllegalStateException("Modern patcher failed to load ${patchesFile.name}", target)
    } ?: throw IllegalStateException("Modern patcher returned no patches for ${patchesFile.name}.")

    return loadedPatchObjects(patches)
}

private fun Method.isModernLoadPatchesDefault(): Boolean =
    parameterCount == 2 &&
        isFileOrFileArray(parameterTypes[0])

private fun Method.isModernLoadPatchesWithClassLoader(): Boolean =
    parameterCount == 4 &&
        isFileOrFileArray(parameterTypes[0]) &&
        ClassLoader::class.java.isAssignableFrom(parameterTypes[2])

private fun isFileOrFileArray(type: Class<*>): Boolean =
    type == File::class.java ||
        (type.isArray && type.componentType == File::class.java)

private fun invokeModernLoadPatches(
    loadMethod: Method,
    patchesFile: File,
    modernClassLoader: ClassLoader
): Any? {
    val patchesFileArgument: Any = if (loadMethod.parameterTypes[0].isArray) {
        arrayOf(patchesFile)
    } else {
        patchesFile
    }
    val onFailedToLoad = { file: File, throwable: Throwable? ->
        throw IllegalStateException("Failed to load patches from ${file.name}", throwable)
    }

    if (loadMethod.isModernLoadPatchesWithClassLoader()) {
        val getBinaryClassNames = { file: File -> readJarClassNames(file) }
        URLClassLoader(arrayOf(patchesFile.toURI().toURL()), modernClassLoader).use { bundleClassLoader ->
            return loadMethod.invoke(
                null,
                patchesFileArgument,
                getBinaryClassNames,
                bundleClassLoader,
                onFailedToLoad
            )
        }
    }

    return loadMethod.invoke(null, patchesFileArgument, onFailedToLoad)
}

private fun readJarClassNames(file: File): List<String> =
    JarFile(file).use { jar ->
        jar.entries().toList()
            .filter { entry ->
                entry.name.endsWith(".class") && !entry.name.startsWith("META-INF/")
            }
            .map { entry -> entry.name.substringBeforeLast('.').replace('/', '.') }
    }

private fun findStaticMethodsInPackage(
    classLoader: ClassLoader,
    classpathFiles: List<File>,
    packagePathPrefix: String,
    methodName: String,
    predicate: (Method) -> Boolean
): List<Method> =
    loadClassesFromPackage(classLoader, classpathFiles, packagePathPrefix)
        .asSequence()
        .flatMap { it.methods.asSequence() }
        .filter { method ->
            method.name == methodName &&
                Modifier.isStatic(method.modifiers) &&
                predicate(method)
        }
        .toList()

internal fun loadClassesFromPackage(
    classLoader: ClassLoader,
    classpathFiles: List<File>,
    packagePathPrefix: String
): List<Class<*>> {
    return classpathFiles.flatMap { jarFile ->
        if (jarFile.isDirectory || !jarFile.extension.equals("jar", ignoreCase = true)) {
            return@flatMap emptyList()
        }

        openRuntimeJar(jarFile).use { jar ->
            jar.entries().toList()
                .filter { entry ->
                    entry.name.startsWith(packagePathPrefix) &&
                        entry.name.endsWith(".class") &&
                        !entry.name.startsWith("META-INF/")
                }
                .mapNotNull { entry ->
                    val className = entry.name.substringBeforeLast('.').replace('/', '.')
                    try {
                        classLoader.loadClass(className)
                    } catch (_: Throwable) {
                        null
                    }
                }
        }
    }
}

internal fun convertRevancedPatch(patch: Any): JsonObject {
    val compatiblePackages = convertRevancedCompatiblePackages(readReflectiveMemberValue(patch, "compatiblePackages"))
    val dependencies = JsonArray(
        asReflectiveList(readReflectiveMemberValue(patch, "dependencies"))
            .mapNotNull(::retainNamedPatch)
            .map { JsonPrimitive(patchLabel(it)) }
    )
    val optionsValue = readReflectiveMemberValue(patch, "options")
    val options = JsonArray(
        when (optionsValue) {
            is Map<*, *> -> optionsValue.values
            else -> asReflectiveList(optionsValue)
        }.mapNotNull(::convertRevancedOption)
    )

    return buildJsonObject {
        put("name", readReflectiveString(patch, "name")?.let(::JsonPrimitive) ?: JsonNull)
        put("description", toJsonElement(readReflectiveMemberValue(patch, "description")))
        // Apply the default only after checking for a legacy annotation.
        put("use", readReflectiveBoolean(patch, "use")?.let(::JsonPrimitive) ?: JsonNull)
        put("dependencies", dependencies)
        put("compatiblePackages", compatiblePackages)
        put("options", options)
    }
}

private fun convertRevancedOption(option: Any?): JsonObject? {
    option ?: return null

    val rawName = readReflectiveString(option, "name").orEmpty()
    val key = readReflectiveString(option, "key").orEmpty()
    val title = readReflectiveString(option, "title").orEmpty()
    val name = rawName.ifBlank { key.ifBlank { title } }
    val values = readReflectiveMemberValue(option, "values") as? Map<*, *> ?: emptyMap<String, Any?>()

    return buildJsonObject {
        put("name", JsonPrimitive(name))
        if (key.isNotBlank()) put("key", JsonPrimitive(key))
        if (title.isNotBlank()) put("title", JsonPrimitive(title))
        put("description", toJsonElement(readReflectiveMemberValue(option, "description")))
        put("required", JsonPrimitive(readReflectiveBoolean(option, "required") ?: false))
        put("type", JsonPrimitive(readReflectiveString(option, "type", "valueType") ?: "kotlin.Any"))
        put("default", toJsonElement(readReflectiveMemberValue(option, "default")))
        put("values", if (values.isEmpty()) JsonNull else mapToJsonObject(values))
    }
}

// Independently implements package-set semantics; see docs/source-attribution.md.
internal fun compatibilityJson(entries: List<Pair<String, JsonElement>>): JsonElement {
    if (entries.isEmpty()) return JsonNull
    val grouped = entries.groupBy({ it.first }, { it.second })
    val normalized = grouped.flatMap { (name, restrictions) ->
        val values = mutableListOf<Pair<String, JsonElement>>()
        if (JsonNull in restrictions) values += name to JsonNull
        val restricted = restrictions.filterIsInstance<JsonArray>()
        if (restricted.isNotEmpty()) {
            values += name to JsonArray(restricted.flatMap { it }.distinct())
        }
        values
    }
    // The map form cannot express unrestricted AND version-specific links.
    return if (normalized.map { it.first }.distinct().size == normalized.size) {
        JsonObject(normalized.toMap())
    } else {
        JsonArray(normalized.map { (name, versions) ->
            buildJsonObject { put("name", JsonPrimitive(name)); put("versions", versions) }
        })
    }
}

private fun convertRevancedCompatiblePackages(value: Any?): JsonElement {
    return when (value) {
        is Map<*, *> -> mapCompatiblePackages(value)
        is Iterable<*> -> iterableCompatiblePackages(value)
        else -> JsonNull
    }
}

private fun mapCompatiblePackages(compatiblePackages: Map<*, *>): JsonElement {
    if (compatiblePackages.isEmpty()) return JsonNull

    return buildJsonObject {
        for ((rawPackageName, rawVersions) in compatiblePackages) {
            val packageName = rawPackageName?.toString()?.takeIf(String::isNotBlank) ?: continue
            put(packageName, toCompatibleVersions(rawVersions))
        }
    }
}

private fun iterableCompatiblePackages(compatiblePackages: Iterable<*>): JsonElement {
    val entries = compatiblePackages.mapNotNull { entry ->
        entry ?: return@mapNotNull null
        val pair = entry.javaClass.name == "kotlin.Pair"
        val packageName = readReflectiveString(entry, if (pair) "first" else "name")
            ?.takeIf(String::isNotBlank) ?: error("Invalid compatible package name")
        packageName to readReflectiveMemberValue(entry, if (pair) "second" else "versions")
    }
    if (entries.isEmpty()) return JsonNull

    return compatibilityJson(entries.map { (name, versions) -> name to toCompatibleVersions(versions) })
}

private fun toCompatibleVersions(rawVersions: Any?): JsonElement {
    if (rawVersions == null) return JsonNull

    val versions = when (rawVersions) {
        is Iterable<*> -> rawVersions
        is Array<*> -> rawVersions.asIterable()
        else -> listOf(rawVersions)
    }.mapNotNull { version -> version?.toString()?.takeIf(String::isNotBlank) }

    return JsonArray(versions.map(::JsonPrimitive))
}

private fun patchLabel(patch: Any): String {
    return readReflectiveString(patch, "name")?.takeIf { it.isNotBlank() }
        ?: patch.javaClass.simpleName.takeIf { it.isNotBlank() }
        ?: patch.javaClass.name
}

private fun retainNamedPatch(candidate: Any?): Any? {
    candidate ?: return null
    return candidate.takeIf { !readReflectiveString(it, "name").isNullOrBlank() }
}

private fun toJsonElement(value: Any?): JsonElement {
    return when (value) {
        null -> JsonNull
        is String -> JsonPrimitive(value)
        is Number -> JsonPrimitive(value)
        is Boolean -> JsonPrimitive(value)
        is Iterable<*> -> JsonArray(value.map(::toJsonElement))
        is Array<*> -> JsonArray(value.map(::toJsonElement))
        is IntArray -> JsonArray(value.map(::JsonPrimitive))
        is LongArray -> JsonArray(value.map(::JsonPrimitive))
        is FloatArray -> JsonArray(value.map(::JsonPrimitive))
        is DoubleArray -> JsonArray(value.map(::JsonPrimitive))
        is BooleanArray -> JsonArray(value.map(::JsonPrimitive))
        is ShortArray -> JsonArray(value.map(::JsonPrimitive))
        is ByteArray -> JsonArray(value.map(::JsonPrimitive))
        is CharArray -> JsonArray(value.map { JsonPrimitive(it.toString()) })
        is Map<*, *> -> mapToJsonObject(value)
        else -> JsonPrimitive(value.toString())
    }
}

private fun mapToJsonObject(values: Map<*, *>): JsonObject {
    val mapped = values.entries.mapNotNull { (rawKey, rawValue) ->
        val key = rawKey?.toString()?.takeIf(String::isNotBlank) ?: return@mapNotNull null
        key to toJsonElement(rawValue)
    }.toMap()
    return JsonObject(mapped)
}

private fun loadedPatchObjects(value: Any?): List<Any> {
    require(value is Iterable<*> || value is Array<*>) { "Patcher returned no patch collection" }
    return asReflectiveList(value)
}

private fun asReflectiveList(value: Any?): List<Any> {
    return when (value) {
        is Iterable<*> -> value.filterNotNull()
        is Array<*> -> value.filterNotNull()
        null -> emptyList()
        else -> emptyList()
    }
}

private fun readReflectiveString(target: Any, vararg names: String): String? {
    return readReflectiveMemberValue(target, *names)?.toString()
}

private fun readReflectiveBoolean(target: Any, vararg names: String): Boolean? {
    return when (val value = readReflectiveMemberValue(target, *names)) {
        is Boolean -> value
        is String -> value.toBooleanStrictOrNull()
        else -> null
    }
}

private fun readReflectiveMemberValue(target: Any, vararg names: String): Any? {
    for (name in names) {
        findReflectiveAccessor(target.javaClass, name)?.let { accessor ->
            accessor.isAccessible = true
            return accessor.invoke(target)
        }

        target.javaClass.fields.firstOrNull { it.name == name }?.let { field ->
            field.isAccessible = true
            return field.get(target)
        }
    }

    return null
}

private fun findReflectiveAccessor(type: Class<*>, name: String): Method? {
    val capitalized = name.replaceFirstChar { it.uppercaseChar() }
    val candidates = listOf(name, "get$capitalized", "is$capitalized")

    return type.methods.firstOrNull { method ->
        method.parameterCount == 0 && method.name in candidates
    }
}
