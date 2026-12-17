package me.jman.parser

import java.io.File
import java.security.MessageDigest
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.*

@Serializable
internal data class RuntimeAttempt(val runtime: String, val status: String, val cause: String? = null)

internal fun catalogProjectRoot(): File = when {
    File("src/main/kotlin/me/jman/parser").isDirectory -> File("..").absoluteFile
    File("bundle-parser/src/main/kotlin/me/jman/parser").isDirectory -> File(".").absoluteFile
    else -> System.getProperty("catalog.runtime.config")?.let { File(it).absoluteFile.parentFile.parentFile } ?: File(".")
}
private val activeParserRevision by lazy { parserRevision(catalogProjectRoot()) }
internal fun parserRevision(): String = activeParserRevision

internal fun parserRevision(root: File): String {
    val directory = File(root, "bundle-parser/src/main")
    val sources = directory.walkTopDown().filter { it.isFile && it.extension in setOf("kt", "java") }
        .sortedBy { it.relativeTo(root).invariantSeparatorsPath }
    val script = File(root, "scripts/reseam_legacy.py")
    val digest = MessageDigest.getInstance("SHA-256")
    for (source in sources + sequenceOf(script).filter(File::isFile)) {
        digest.update(source.relativeTo(root).invariantSeparatorsPath.toByteArray(Charsets.UTF_8))
        digest.update(0.toByte())
        digest.update(source.readText(Charsets.UTF_8).replace("\r\n", "\n").toByteArray(Charsets.UTF_8))
    }
    return digest.digest().joinToString("") { "%02x".format(it) }
}

internal fun workerJavaHome(): String =
    System.getProperty("catalog.worker.java_home")?.takeIf(String::isNotBlank)
        ?: System.getenv("CATALOG_WORKER_JAVA_HOME")?.takeIf(String::isNotBlank)
        ?: System.getenv("JAVA_HOME_21_X64")?.takeIf(String::isNotBlank)
        ?: System.getProperty("java.home")

internal fun normalizedWorkerJavaHome(): String {
    val home = workerJavaHome()
    val directory = File(home)
    return if (directory.exists()) runCatching { directory.canonicalPath }.getOrDefault(home) else home
}

internal fun defaultRuntimeConfigFile(): File =
    System.getProperty("catalog.runtime.config")?.let(::File)
        ?: File(catalogProjectRoot(), "config/patcher-runtimes.json")

internal fun defaultRuntimeManifestFile(): File =
    System.getProperty("catalog.runtime.manifest")?.let(::File)
        ?: File("build", "runtime-classpaths.json").takeIf(File::isFile)
        ?: File(catalogProjectRoot(), "bundle-parser/build/runtime-classpaths.json")

internal fun workerFailure(error: Throwable): Pair<String, String> {
    val chain = generateSequence(error) { it.cause }.take(10).toList()
    val status = when {
        chain.any { it is UnsupportedClassVersionError } -> "runtime_java_incompatible"
        chain.any { it is NoSuchMethodError || it is NoSuchFieldError || it is AbstractMethodError } -> "runtime_incompatible_api"
        chain.any { it is ClassNotFoundException || it is NoClassDefFoundError } -> "runtime_missing_dependency"
        chain.any { it is IncompletePatchInventory } -> "incomplete_patch_inventory"
        else -> "runtime_parsing_failure"
    }
    val missing = chain.filter { it is ClassNotFoundException || it is NoClassDefFoundError }
        .mapNotNull { it.message }.map(::sanitizedWorkerLog).firstOrNull {
            Regex("[A-Za-z_$][A-Za-z0-9_$./]*").matches(it)
        }?.replace('/', '.')
    val cause = chain.joinToString(" <- ") { it.javaClass.simpleName }
    return status to (cause + (missing?.let { " " + it } ?: "")).take(500)
}

internal class IncompletePatchInventory(message: String, val observedInstances: Map<String, Int>? = null) :
    IllegalStateException(message)

internal fun reportWorkerFailure(output: File, error: Throwable) {
    val (status, cause) = workerFailure(error)
    output.writeText(buildJsonObject {
        put("failure_kind", status)
        put("cause", cause)
        generateSequence(error) { it.cause }.take(10).filterIsInstance<IncompletePatchInventory>()
            .firstNotNullOfOrNull { it.observedInstances }?.let { counts ->
                put("observed_instances", JsonObject(counts.mapValues { JsonPrimitive(it.value) }))
            }
    }.toString())
    System.err.println("Patcher rejected bundle: " + sanitizedWorkerLog(
        generateSequence(error) { it.cause }.take(8)
            .joinToString(" <- ") { it.javaClass.simpleName + ": " + it.message.orEmpty() }
    ).take(2000))
}
