package me.jman.parser

import kotlinx.serialization.Serializable
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import java.io.File
import java.net.URI
import java.nio.file.Files
import java.security.MessageDigest
import java.util.HexFormat
import java.util.concurrent.TimeUnit
import java.util.jar.JarFile
import java.util.jar.Manifest
import java.util.zip.ZipFile
import kotlin.io.path.deleteRecursively

@Serializable
internal data class WorkerSettings(
    val timeout_seconds: Long = 90, val max_heap: String = "512m", val restart_attempts: Int = 1,
    val bundle_timeout_seconds: Long = 180
)
@Serializable
internal data class RuntimeExecutable(val url: String, val sha256: String)
@Serializable
internal data class RuntimeDefinition(
    val id: String, val family: String, val loader: String, val coordinate: String,
    val dependencies: List<String>, val range: String? = null, val fallback: Boolean = false,
    val executables: Map<String, RuntimeExecutable> = emptyMap(),
    val trust_publisher_for_inspection: Boolean = false
)
@Serializable
internal data class RuntimeConfiguration(
    val worker: WorkerSettings, val runtimes: List<RuntimeDefinition>,
    val extraction_policy_version: Int = 1,
    val bundle_support: List<BundleSupport> = emptyList()
)
@Serializable
internal data class InstalledRuntime(val classpath: String = "", val available: Boolean = false,
                                     val executable: String = "")
@Serializable
internal data class PendingInventory(
    val list_hash: String, val fallback_patch_count: Int? = null, val completeness_version: Int = 0
)
@Serializable
internal data class ExtractionRecord(
    val version: String, val download_url: String, val status: String,
    val file_hash: String? = null, val runtime: String? = null,
    val patch_list_hash: String? = null,
    val attempted_at: String? = null, val failure_fingerprint: String? = null,
    val provider_digest: String? = null,
    val terminal: Boolean = false, val bundle_type: String? = null,
    val runtime_config_hash: String? = null, val reseam_bundle: JsonObject? = null,
    val parser_revision: String? = null, val completeness_version: Int = 0,
    val runtime_attempts: List<RuntimeAttempt> = emptyList(),
    val fallback_patch_count: Int? = null,
    val force_pending: Boolean = false,
    // Binds a retry to the untouched list. Only patch_list_hash can attest a verified extraction.
    val retained_audit_list_hash: String? = null,
    val retained_audit_file_hash: String? = null,
    val retained_audit_unattributed: Boolean = false,
    // A completed deletion no longer owns a list. Other channels can still have older proof.
    val retired_inventories: Map<String, String?> = emptyMap(),
    val pending_inventory: PendingInventory? = null,
    val artifact_observed_at: String? = null
)
@Serializable
internal data class RuntimeResult(val patches: JsonArray?, val status: String,
                                  val hash: String? = null, val runtime: String? = null,
                                  val terminal: Boolean = false, val paused: Boolean = false,
                                  val reseamBundle: JsonObject? = null,
                                  val requiredEngine: String? = null,
                                  val attempts: List<RuntimeAttempt> = emptyList(),
                                  val cause: String? = null,
                                  val completenessVersion: Int = 0,
                                  @kotlinx.serialization.Transient val embeddedMetadata: List<EmbeddedPatchMetadata> = emptyList(),
                                  val fallbackPatchCount: Int? = null,
                                  @kotlinx.serialization.Transient val observedInstances: Map<String, Int>? = null)

private val runtimeJson = Json { ignoreUnknownKeys = true; prettyPrint = true }
private val runtimeResults = RuntimeResultCache()
private const val REQUIRE_PATCH_INSTANCES = "catalog.require_patch_instances"
private val runtimeLocks = Array(64) { java.util.concurrent.locks.ReentrantLock() }

/** A deliberately bounded range language: whitespace-separated semver comparators. */
internal data class PatcherVersion(val numbers: List<Int>, val prerelease: List<String>) :
    Comparable<PatcherVersion> {
    override fun compareTo(other: PatcherVersion): Int {
        numbers.zip(other.numbers).forEach { (left, right) ->
            if (left != right) return left.compareTo(right)
        }
        if (prerelease.isEmpty() || other.prerelease.isEmpty()) {
            return when {
                prerelease.isEmpty() && other.prerelease.isEmpty() -> 0
                prerelease.isEmpty() -> 1
                else -> -1
            }
        }
        prerelease.zip(other.prerelease).forEach { (left, right) ->
            if (left != right) {
                val l = left.toIntOrNull()
                val r = right.toIntOrNull()
                return when {
                    l != null && r != null -> l.compareTo(r)
                    l != null -> -1
                    r != null -> 1
                    else -> left.compareTo(right)
                }
            }
        }
        return prerelease.size.compareTo(other.prerelease.size)
    }
    companion object {
        private val versionPattern = Regex("^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z.-]+))?(?:\\+[0-9A-Za-z.-]+)?$")

        fun parse(value: String): PatcherVersion {
            val match = versionPattern.matchEntire(value) ?: error("Invalid patcher semantic version")
            val pre = match.groupValues[4].takeIf(String::isNotEmpty)?.split('.') ?: emptyList()
            require(pre.all { it.isNotEmpty() && !(it.all(Char::isDigit) && it.length > 1 && it[0] == '0') })
            return PatcherVersion((1..3).map { match.groupValues[it].toInt() }, pre)
        }
    }
}

private val rangeSeparator = Regex("\\s+")
private val rangeTerm = Regex("^(>=|<=|>|<|=)?(.+)$")
private val heapPattern = Regex("^[1-9][0-9]*[mMgG]$")

internal fun matchesPatcherRange(range: String, version: String): Boolean =
    range == "*" || matchesPatcherRange(range, PatcherVersion.parse(version))

private fun matchesPatcherRange(range: String, current: PatcherVersion): Boolean {
    if (range == "*") return true
    require(range.isNotBlank())
    return range.trim().split(rangeSeparator).all { term ->
        val match = rangeTerm.matchEntire(term) ?: error("Invalid range")
        val compared = current.compareTo(PatcherVersion.parse(match.groupValues[2]))
        when (match.groupValues[1]) {
            ">" -> compared > 0
            ">=" -> compared >= 0
            "<" -> compared < 0
            "<=" -> compared <= 0
            "", "=" -> compared == 0
            else -> error("Invalid range comparator")
        }
    }
}

internal fun selectRuntimes(config: RuntimeConfiguration, family: String, declared: String?):
    List<RuntimeDefinition> {
    require(config.runtimes.map { it.id }.distinct().size == config.runtimes.size)
    require(config.worker.timeout_seconds in 1..600)
    require(config.worker.bundle_timeout_seconds in 1..600)
    require(config.worker.restart_attempts in 0..3)
    require(heapPattern.matches(config.worker.max_heap))
    require(config.runtimes.all { it.loader in setOf("revanced-modern", "revanced-legacy",
                                                   "morphe", "revanced-v3", "legacy-bytecode", "reseam", "reseam-jvm") })
    // Family describes the bundle format, not the patcher's Maven major version.
    // After the declared runtime, retry newest to oldest within this format only.
    val ranked = config.runtimes.filter { it.family == family }.map { runtime ->
        runtime to runCatching { PatcherVersion.parse(runtime.coordinate.substringAfterLast(':')) }.getOrNull()
    }.sortedByDescending { it.second }
    val candidates = ranked.map { it.first }
    val declaration = declared ?: return candidates
    val version = runCatching { PatcherVersion.parse(declaration) }.getOrNull() ?: return candidates
    val exact = ranked.firstOrNull { it.second == version }?.first
    val preferred = exact ?: if (family == "Morphe:V1") {
        val matches = candidates.filter { it.range?.let { range -> matchesPatcherRange(range, version) } == true }
        require(matches.size <= 1) { "Overlapping runtime compatibility ranges" }
        matches.singleOrNull()
    } else null
    return if (preferred == null) candidates else
        listOf(preferred) + candidates.filter { it.id != preferred.id }
}

/** Use the inspector's SDK requirement to avoid launching unrelated historical engines first. */
internal fun prioritizeReseamEngine(candidates: List<RuntimeDefinition>, required: String?): List<RuntimeDefinition> {
    if (required == null) return candidates
    val wanted = if (required.isBlank()) null else {
        runCatching { PatcherVersion.parse(required) }.getOrNull() ?: return candidates
    }
    if (wanted == null || wanted < firstNativeReseamEngine) {
        candidates.firstOrNull { it.loader == "reseam-jvm" }?.let { preferred ->
            return listOf(preferred) + candidates.filter { it.id != preferred.id }
        }
    }
    val versions = candidates.filter { it.family == "Reseam" }.mapNotNull { runtime ->
        runCatching { PatcherVersion.parse(runtime.coordinate.substringAfterLast(':')) }
            .getOrNull()?.let { runtime to it }
    }
    val preferred = if (wanted == null) versions.minByOrNull { it.second }?.first else
        versions.firstOrNull { it.second == wanted }?.first ?: versions.filter { (_, version) ->
            version.numbers.take(2) == wanted.numbers.take(2) && version >= wanted
        }.maxByOrNull { it.second }?.first
    return if (preferred == null) candidates else
        listOf(preferred) + candidates.filter { it.id != preferred.id }
}

/** Start one clock before the download and carry it through publisher fallback. */
internal class ExtractionBudget {
    private val started = System.nanoTime()
    // Missing runtime configuration must not hide download or format diagnostics.
    val config = try {
        runtimeJson.decodeFromString<RuntimeConfiguration>(defaultRuntimeConfigFile().readText())
    } catch (_: Exception) { null }
    private val seconds = config?.worker?.bundle_timeout_seconds?.takeIf { it in 1..600 }
        ?: WorkerSettings().bundle_timeout_seconds
    val deadline = started + TimeUnit.SECONDS.toNanos(seconds)
}

private fun installedRuntimes(): Map<String, InstalledRuntime> =
    runtimeJson.decodeFromString(defaultRuntimeManifestFile().readText())
internal fun sha256(bytes: ByteArray): String =
    HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes))

internal fun sha256(file: File): String {
    val hash = MessageDigest.getInstance("SHA-256")
    file.inputStream().use { input ->
        val buffer = ByteArray(65536)
        while (true) {
            val count = input.read(buffer)
            if (count < 0) break
            hash.update(buffer, 0, count)
        }
    }
    return HexFormat.of().formatHex(hash.digest())
}

private val diagnosticsGuard = Any()

internal fun sanitizedWorkerLog(text: String, environment: Map<String, String> = System.getenv()): String {
    var safe = text
    environment.filter { (name, _) ->
        Regex("(?i)token|secret|password|credential|access.key").containsMatchIn(name)
    }.values.flatMap { value ->
        val entries = runCatching {
            (runtimeJson.parseToJsonElement(value) as? kotlinx.serialization.json.JsonObject)
                ?.values?.mapNotNull { (it as? kotlinx.serialization.json.JsonPrimitive)?.content }
                ?: emptyList()
        }.getOrDefault(emptyList())
        listOf(value) + entries
    }.filter { it.length >= 4 }.sortedByDescending(String::length)
        .forEach { safe = safe.replace(it, "[redacted]") }
    safe = safe.replace(Regex("(?i)(bearer\\s+|basic\\s+|token[=: ]+|password[=: ]+|secret[=: ]+)[^\\s]+"), "$1[redacted]")
    safe = safe.replace(Regex("https?://[^\\s]+")) { match ->
        runCatching { java.net.URI(match.value).let { uri ->
            java.net.URI(uri.scheme, null, uri.host, uri.port, uri.path, null, null).toString()
        } }.getOrDefault("[redacted URL]")
    }
    return safe.filter { it == '\n' || it == '\t' || it.code >= 32 }.replace("::", ": :")
}

private fun retainWorkerLog(log: File, hash: String, runtime: String) = synchronized(diagnosticsGuard) {
    runCatching {
        val directory = File(System.getProperty("catalog.diagnostics.directory", File(catalogProjectRoot(), "internal/cache/extraction-diagnostics").path))
        directory.mkdirs()
        val tail = java.io.RandomAccessFile(log, "r").use { file ->
            file.seek((file.length() - 65536).coerceAtLeast(0))
            ByteArray((file.length() - file.filePointer).toInt()).also { file.readFully(it) }.toString(Charsets.UTF_8)
        }
        val name = runtime.replace(Regex("[^a-zA-Z0-9_-]"), "_")
        val safe = sanitizedWorkerLog(if (log.length() > 65536) tail.substringAfter('\n', "") else tail)
            .toByteArray(Charsets.UTF_8)
        File(directory, "$hash-$name-${System.nanoTime()}.log").writeBytes(safe.copyOf(minOf(safe.size, 65536)))
        directory.listFiles()?.filter { it.isFile && it.extension == "log" }
            ?.sortedByDescending(File::lastModified)?.drop(100)?.forEach { it.delete() }
    }
    Unit
}

// Downloads and publication run in the parent. Inspection workers may run
// publisher code, so they must not inherit CI credentials or command files.
private val workerEnvironment = setOf(
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "JAVA_HOME", "CLASSPATH",
    "PYTHON", "PYTHONHOME", "PYTHONPATH", "PYTHONUTF8", "VIRTUAL_ENV",
    "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"
)

internal fun ProcessBuilder.restrictWorkerEnvironment(): ProcessBuilder = apply {
    environment().keys.removeIf { it.uppercase() !in workerEnvironment }
}

internal fun runtimeLoaderArguments(loader: String, classpath: String): List<String> {
    // Pass only one classpath. Repeating it can exceed the Windows command line limit.
    val property = when (loader) {
        "reseam-jvm" -> return listOf("-Dcatalog.runtime.config=${defaultRuntimeConfigFile().absoluteFile.normalize()}")
        "revanced-modern" -> "revanced.patcher22.classpath"
        "revanced-v3", "revanced-legacy" -> "revanced.patcher21.classpath"
        "morphe" -> "morphe.patcher.classpath"
        else -> return emptyList()
    }
    return listOf("-Djava.system.class.loader=${WorkerSystemClassLoader::class.java.name}", "-D$property=$classpath")
}

internal fun Process.waitForWorker(deadline: Long, output: File, log: File, hash: String): RuntimeResult? {
    while (true) {
        val remaining = deadline - System.nanoTime()
        if (remaining <= 0) return RuntimeResult(null, "runtime_timeout", hash)
        // Observe exit before sampling lengths so the last write is included.
        val exited = !isAlive
        if (output.length() > 32L * 1024 * 1024 || log.length() > 1024L * 1024)
            return RuntimeResult(null, "runtime_output_limit", hash)
        if (exited) return null
        waitFor(minOf(remaining, TimeUnit.MILLISECONDS.toNanos(200)), TimeUnit.NANOSECONDS)
    }
}

// Keep the exception handler out of the caller's finally block. Inlining it can
// leave cleanup unguarded on an early return from the worker wait.
internal fun cleanupWorkerFiles(cleanup: () -> Unit) {
    try {
        cleanup()
    } catch (error: Exception) {
        if (error !is java.io.IOException && error !is SecurityException) throw error
        Logger.warning("Could not remove temporary worker files: ${error.javaClass.simpleName}")
    }
}

private fun Process.stopWorker() {
    if (!isAlive) return
    runCatching { toHandle().descendants().forEach { it.destroyForcibly() } }
    destroyForcibly()
    try { waitFor(5, TimeUnit.SECONDS) }
    catch (_: InterruptedException) { Thread.currentThread().interrupt() }
}

private const val invalidMetadataResponse = """{"failure_kind":"invalid_patch_metadata"}"""

private fun workerRejection(output: File, hash: String, exit: Int): RuntimeResult {
    // An exit code alone can also come from a crashing patcher. Let the caller
    // handle missing or malformed responses like other transport failures.
    val response = output.readText()
    if (exit == 3) {
        require(response == invalidMetadataResponse)
        return RuntimeResult(null, "invalid_patch_metadata", hash, terminal = true)
    }
    val problem = runtimeJson.parseToJsonElement(response).jsonObject
    val allowed = setOf("runtime_java_incompatible", "runtime_incompatible_api",
        "runtime_missing_dependency", "incomplete_patch_inventory", "runtime_parsing_failure")
    val kind = problem["failure_kind"] as? kotlinx.serialization.json.JsonPrimitive
    val cause = problem["cause"] as? kotlinx.serialization.json.JsonPrimitive
    require(kind?.isString == true && kind.content in allowed && cause?.isString == true)
    val observed = problem["observed_instances"]?.let {
        require(kind.content == "incomplete_patch_inventory")
        runtimeJson.decodeFromString<Map<String, Int>>(it.toString()).also { counts ->
            require(counts.all { (key, count) -> sha256Pattern.matches(key) && count > 0 })
        }
    }
    return RuntimeResult(null, kind.content, hash, terminal = exit == 2, observedInstances = observed,
        cause = cause.content.takeIf { Regex("[A-Za-z0-9_$ .<\\-]{1,500}").matches(it) })
}

/** Independently implements upstream worker restart/deadline behavior.
 * Reference: https://github.com/brosssh/revanced-external-bundles/blob/3a59398d667c83cd7033f859f3cb59237da92b3f/src/main/kotlin/me/brosssh/bundles/workers/PatchWorkerClient.kt
 */
@OptIn(kotlin.io.path.ExperimentalPathApi::class)
internal fun extractWithRuntime(
    artifact: File, hash: String, runtime: RuntimeDefinition,
    installation: InstalledRuntime, settings: WorkerSettings, bundleDeadline: Long,
    preparedExports: File? = null,
    requiredInstances: Map<String, Int>? = null,
    temporaryFile: (String, String) -> File = { prefix, suffix -> File.createTempFile(prefix, suffix) }
): RuntimeResult {
    val deadline = minOf(bundleDeadline, System.nanoTime() + TimeUnit.SECONDS.toNanos(settings.timeout_seconds))
    var failure = "runtime_initialization_failure"
    for (attempt in 0..settings.restart_attempts) {
        if (System.nanoTime() >= deadline) return RuntimeResult(null, "runtime_timeout", hash)
        var output: File? = null
        var log: File? = null
        var workspace: File? = null
        var process: Process? = null
        var successful = false
        try {
            output = temporaryFile("catalog-result", ".json")
            log = temporaryFile("catalog-worker", ".log")
            workspace = File(output.parentFile, output.name + ".jars").also { check(it.mkdir()) }
            val java = File(workerJavaHome(), "bin/java").absolutePath
            // Some patchers use the system loader as parent; isolate one runtime per JVM.
            val builder = if (runtime.loader == "reseam") {
                require(installation.executable.isNotBlank())
                val arguments = mutableListOf(installation.executable, "bundle", "list", artifact.absolutePath, "--json")
                if (runtime.trust_publisher_for_inspection) {
                    reseamSigningKey(artifact)?.let { arguments += listOf("--trust", it) }
                }
                ProcessBuilder(arguments).redirectOutput(output).redirectError(log)
            } else {
                val command = mutableListOf(
                    java,
                    "-Xmx${settings.max_heap}",
                    "-Djava.io.tmpdir=${workspace.absolutePath}"
                )
                for (key in listOf("catalog.download.max_bytes", "catalog.download.timeout_seconds"))
                    System.getProperty(key)?.let { command += "-D$key=$it" }
                if (requiredInstances != null) {
                    val receipt = File(workspace, "instances.json")
                    receipt.writeText(Json.encodeToString(requiredInstances))
                    command += "-D$REQUIRE_PATCH_INSTANCES=${receipt.absolutePath}"
                }
                command += runtimeLoaderArguments(runtime.loader, installation.classpath)
                command += listOf(
                    "-cp", System.getProperty("java.class.path"),
                    "me.jman.parser.MainKt", "--runtime-worker", runtime.loader,
                    artifact.absolutePath, output.absolutePath
                )
                if (preparedExports != null) command += preparedExports.absolutePath
                ProcessBuilder(command).redirectErrorStream(true).redirectOutput(log)
            }
            process = builder.restrictWorkerEnvironment().start()
            process.waitForWorker(deadline, output, log, hash)?.let { return it }
            if (runtime.loader == "reseam" || runtime.loader == "reseam-jvm") {
                // Native startup failures can recover; the JVM adapter uses the
                // worker's explicit rejection exit codes handled below.
                if (process.exitValue() != 0 && runtime.loader == "reseam") continue
                if (process.exitValue() == 0) {
                    // A worker can exit before writing a complete response. Only
                    // reject metadata after receiving the inspection object.
                    val response = runtimeJson.parseToJsonElement(output.readText()).jsonObject
                    return try {
                        parseReseamInspection(response, hash, runtime.coordinate).also {
                            successful = it.status == "verified"
                        }
                    } catch (incomplete: IncompletePatchInventory) {
                        RuntimeResult(null, "incomplete_patch_inventory", hash, terminal = true,
                            cause = workerFailure(incomplete).second)
                    } catch (_: Exception) {
                        RuntimeResult(null, "invalid_patch_metadata", hash, terminal = true)
                    }
                }
            }
            when (val exit = process.exitValue()) {
                // Explicit responses mean the worker ran and rejected this bundle.
                2, 3, 5 -> return workerRejection(output, hash, exit)
                0 -> {
                    val patches = runtimeJson.decodeFromString<JsonArray>(output.readText())
                    if (!isUsablePatchArray(patches))
                        return RuntimeResult(null, "invalid_patch_metadata", hash, terminal = true)
                    successful = true
                    return RuntimeResult(patches, "verified", hash, runtime.coordinate,
                        completenessVersion = AUDITED_EXPORT_COMPLETENESS)
                }
                else -> failure = "runtime_initialization_failure"
            }
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
            return RuntimeResult(null, "runtime_initialization_failure", hash)
        } catch (_: Exception) {
            // Startup/transport failures can recover in a fresh JVM within the same deadline.
            failure = "runtime_initialization_failure"
        } finally {
            process?.stopWorker()
            if (!successful && log != null) retainWorkerLog(log, hash, runtime.id)
            if (workspace != null && output != null) cleanupWorkerFiles {
                if (workspace.exists() && !Files.isSymbolicLink(workspace.toPath()) &&
                    workspace.canonicalFile.parentFile == output.parentFile.canonicalFile)
                    workspace.toPath().deleteRecursively()
            }
            if (output != null) cleanupWorkerFiles { Files.deleteIfExists(output.toPath()) }
            if (log != null) cleanupWorkerFiles { Files.deleteIfExists(log.toPath()) }
        }
    }
    return RuntimeResult(null, failure, hash)
}

private fun RuntimeResult.satisfiesExportAudit(auditHash: String?): Boolean =
    auditHash == null || hash != auditHash || completenessVersion >= AUDITED_EXPORT_COMPLETENESS

internal fun extractWithRuntimes(
    uri: URI, legacy: Boolean, familyHint: String? = null, previous: ExtractionRecord? = null,
    force: Boolean = System.getenv("CATALOG_FORCE") == "true", providerDigest: String? = null,
    exportAuditHash: String? = null, batch: ExtractionBatch? = null, budget: ExtractionBudget = ExtractionBudget()
): RuntimeResult {
    val hint = canonicalBundleFamily(familyHint)
    val family = when (hint) {
        "ReVanced:v21", "ReVanced:v22", "Morphe:V1", "Reseam" -> hint
        null, "" -> when {
            legacy -> "ReVanced:v21"
            uri.path?.endsWith(".reseam", ignoreCase = true) == true -> "Reseam"
            uri.path?.endsWith(".mpp", ignoreCase = true) == true -> "Morphe:V1"
            uri.path?.endsWith(".rvp", ignoreCase = true) == true -> "ReVanced:v22"
            else -> return RuntimeResult(null, "unsupported_format")
        }
        else -> return RuntimeResult(null, "unsupported_format")
    }
    fun download() = extractArtifact(uri, family, previous, force, providerDigest, exportAuditHash, batch, budget)
    // Only a content digest lets another request reuse this URL's verified download.
    val checksum = providerSha256(providerDigest)
        ?: return download()
    val cacheKey = "$force:$family:$uri|$checksum"
    val downloads = batch?.downloads ?: runtimeResults
    return try {
        runtimeLocks[Math.floorMod(cacheKey.hashCode(), runtimeLocks.size)].withDeadline(budget.deadline) {
            val cached = downloads[cacheKey]?.let { prior ->
                // A forced inspection of another URL can supersede even a
                // current-version checkpoint. Failures need this release's archive.
                if (batch != null) {
                    val inspected = ExtractionCache.withArtifact(family, checksum, budget.deadline) {
                        batch.previous(family, checksum)
                    }
                    if (inspected != null) return@let inspected.takeIf { it.status == "verified" }
                }
                // Another URL may have audited these bytes since this download was cached.
                if (prior.completenessVersion >= AUDITED_EXPORT_COMPLETENESS) prior
                else ExtractionCache.get(family, checksum, force)
                    ?.takeIf { it.completenessVersion >= AUDITED_EXPORT_COMPLETENESS }
                    ?.also { downloads[cacheKey] = it } ?: prior
            }?.takeIf { it.satisfiesExportAudit(exportAuditHash) }
            cached ?: download().also { if (it.status == "verified") downloads[cacheKey] = it }
        }
    } catch (_: java.net.SocketTimeoutException) {
        RuntimeResult(null, "runtime_timeout")
    } catch (_: InterruptedException) {
        Thread.currentThread().interrupt()
        RuntimeResult(null, "runtime_initialization_failure")
    }
}

private fun extractArtifact(
    uri: URI, family: String, previous: ExtractionRecord?, force: Boolean, providerDigest: String?,
    exportAuditHash: String?, batch: ExtractionBatch?, budget: ExtractionBudget
): RuntimeResult {
    val deadline = budget.deadline
    val artifact = File.createTempFile("catalog-bundle", ".jar")
    return try {
        try {
            val url = uri.toURL()
            downloadToFile(url, artifact, gitHostHeaders(url), deadline)
        } catch (_: ProviderCooldown) {
            return RuntimeResult(null, "provider_cooldown", paused = true)
        } catch (error: Exception) {
            val status = when {
                error is java.net.SocketTimeoutException || error.message == "Bundle download deadline exceeded" -> "artifact_download_timeout"
                error.message == "Bundle exceeds download size limit" -> "artifact_size_limit"
                else -> "artifact_unavailable"
            }
            return RuntimeResult(null, status)
        }
        val hash = sha256(artifact)
        if (!matchesProviderDigest(providerDigest, hash, providerDigest))
            return RuntimeResult(null, "artifact_digest_mismatch")

        // Even a timeout waiting for another inspection leaves a digest-checked
        // archive available for local fallback. Never use an unverified download.
        val result = try {
            ExtractionCache.withArtifact(family, hash, deadline) {
                // A successful inspection supersedes older proofs. A failure must
                // not override this release's pause or its own verified inventory.
                val inspected = batch?.previous(family, hash)
                if (inspected?.status == "verified") return@withArtifact inspected
                // Still download and hash to detect replacements at unchanged URLs.
                if (!force && previous?.terminal == true && previous.status != "verified" &&
                    previous.file_hash.equals(hash, ignoreCase = true) && canonicalBundleFamily(previous.bundle_type) == family &&
                    previous.failure_fingerprint == runtimeFingerprint()) {
                    return@withArtifact RuntimeResult(null, previous.status, hash, terminal = true, paused = true)
                }
                ExtractionCache.get(family, hash, force)?.takeIf { it.satisfiesExportAudit(exportAuditHash) }
                    ?.let { return@withArtifact it }
                if (inspected != null) return@withArtifact inspected
                // Record recoverable inspection failures before the batch shares
                // the outcome. Interruption belongs to the caller, not the digest.
                fun inspect() = try {
                    extractDownloadedArtifact(artifact, hash, family, budget.config, deadline)
                } catch (interrupted: InterruptedException) {
                    throw interrupted
                } catch (_: java.net.SocketTimeoutException) {
                    RuntimeResult(null, "runtime_timeout", hash)
                } catch (_: Exception) {
                    RuntimeResult(null, "runtime_initialization_failure", hash)
                }
                val fresh = batch?.inspect(family, hash, ::inspect) ?: inspect()
                ExtractionCache.put(family, fresh)
                fresh
            }
        } catch (_: java.net.SocketTimeoutException) {
            RuntimeResult(null, "runtime_timeout", hash)
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
            return RuntimeResult(null, "runtime_initialization_failure", hash)
        } catch (_: Exception) {
            RuntimeResult(null, "runtime_initialization_failure", hash)
        }
        if (!result.paused && result.patches == null && family != "Reseam" && !Thread.currentThread().isInterrupted) {
            result.withEmbeddedMetadata(artifact)
        } else result
    } catch (_: Exception) {
        RuntimeResult(null, "runtime_initialization_failure")
    } finally {
        artifact.delete()
    }
}

// JarFile.manifest throws IOException for both storage failures and malformed headers.
// Read the routing hint separately so only errors parsing the bytes pause retries.
private fun declaredPatcherVersion(archive: ZipFile): String? {
    val entry = archive.entries().asSequence().lastOrNull {
        it.name.equals(JarFile.MANIFEST_NAME, ignoreCase = true)
    } ?: return null
    val maximum = Integer.getInteger("jdk.jar.maxSignatureFileSize")
        ?.takeIf { it in 0..Int.MAX_VALUE - 8 } ?: 16_000_000
    require(entry.size in 0..maximum.toLong()) { "Manifest exceeds inspection budget" }
    val bytes = archive.getInputStream(entry).use { it.readNBytes(entry.size.toInt() + 1) }
    require(bytes.size.toLong() == entry.size) { "Invalid manifest size" }
    val manifest = try { Manifest(bytes.inputStream()) } catch (_: java.io.IOException) {
        throw java.util.zip.ZipException("Invalid JAR manifest")
    }
    return manifest.mainAttributes.getValue("Patcher-Version")?.trim()?.takeIf(String::isNotEmpty)
}

// JarFile may parse the manifest while verifying a signed JSON entry. Only a
// confirmed manifest rejection explains that IOException without a retry.
internal fun hasInvalidSignedManifest(artifact: File): Boolean = try {
    ZipFile(artifact).use { archive ->
        if (archive.entries().asSequence().none {
                isJarSignature(it.name) && '/' !in it.name.substringAfter('/')
            }) return@use false
        try {
            declaredPatcherVersion(archive)
            false
        } catch (error: Exception) { !error.retryableArchiveRead() }
    }
} catch (_: Exception) { false }

internal fun extractDownloadedArtifact(artifact: File, hash: String, family: String,
                                       config: RuntimeConfiguration?, deadline: Long): RuntimeResult {
    val declared = if (family == "Reseam") null else try {
        ZipFile(artifact).use(::declaredPatcherVersion)
    } catch (error: Exception) {
        return RuntimeResult(null, "runtime_parsing_failure", hash,
            terminal = !error.retryableArchiveRead())
    }
    if (family != "Reseam") {
        try { requireJvmPatchClasses(artifact) }
        catch (_: IncompletePatchInventory) {
            // Root DEX patches can be inspected inside the isolated runtime worker.
            // Extension-only and metadata-only archives still cannot prove an inventory.
            val hasDex = try { hasRootPatchDex(artifact) } catch (error: java.io.IOException) {
                val (status, cause) = workerFailure(error)
                return RuntimeResult(null, status, hash, terminal = !error.retryableArchiveRead(),
                    attempts = listOf(RuntimeAttempt("artifact", status, cause)))
            }
            if (!hasDex) {
                return RuntimeResult(null, "incomplete_patch_inventory", hash, terminal = true,
                    attempts = listOf(RuntimeAttempt("artifact", "incomplete_patch_inventory", "No JVM patch classes")))
            }
        }
    }
    if (config == null) return RuntimeResult(null, "runtime_initialization_failure", hash)
    val candidates = try {
        selectRuntimes(config, family, declared)
    } catch (_: Exception) {
        return RuntimeResult(null, "runtime_configuration_failure", hash, terminal = true)
    }
    if (candidates.isEmpty()) return RuntimeResult(null, "missing_compatible_runtime", hash, terminal = true)
    val support = try {
        supportArtifacts(config, hash, deadline) { url, file ->
            downloadToFile(url, file, gitHostHeaders(url), deadline)
        }
    } catch (_: ProviderCooldown) {
        return RuntimeResult(null, "provider_cooldown", hash, paused = true)
    } catch (interrupted: InterruptedException) {
        throw interrupted
    } catch (_: IllegalArgumentException) {
        return RuntimeResult(null, "runtime_configuration_failure", hash, terminal = true)
    } catch (_: Exception) {
        val status = if (System.nanoTime() >= deadline) "runtime_timeout" else "runtime_support_unavailable"
        return RuntimeResult(null, status, hash, attempts = listOf(RuntimeAttempt("bundle-support", status)))
    }
    val installed = installedRuntimes().mapValues { (_, installation) ->
        // Support files can extend a runtime, but cannot replace a missing one.
        if (support.isEmpty() || installation.classpath.split(File.pathSeparator).all(String::isBlank)) installation
        else installation.copy(classpath = (listOf(installation.classpath) + support.map { it.absolutePath })
            .joinToString(File.pathSeparator))
    }
    fun inspect(input: File, exports: File?, accepted: Set<String>?) =
        tryRuntimes(input, hash, family, candidates, installed, config.worker, deadline, exports, accepted)
    val available = candidates.filter { installed[it.id]?.available == true }
    if (family == "Reseam" || available.isEmpty()) return inspect(artifact, null, null)
    val dex = hasRootDexEntry(artifact)
    // A single JVM installation audits its own exports. With several, an older
    // patcher might silently skip a subtype supplied only by a newer one.
    if (!dex && available.size == candidates.size &&
        available.distinctBy { it.loader to installed.getValue(it.id).classpath }.size == 1)
        return inspect(artifact, null, null)
    // Preserve unavailable classpaths for resolveTypes. If another patcher
    // accounts for every external type, normal compatibility fallback still works.
    val classpaths = candidates.filter { it.loader != "legacy-bytecode" }
        .groupBy({ it.loader }, { installed[it.id]?.takeIf { it.available }?.classpath.orEmpty() })
    return withPreparedExports(artifact, hash, family, dex, candidates.map { it.loader }.toSet(), classpaths,
        config.worker, deadline, ::inspect)
}

/** Audit once across installations. Only DEX inputs need an inspection copy. */
@OptIn(kotlin.io.path.ExperimentalPathApi::class)
private fun withPreparedExports(artifact: File, hash: String, family: String, dex: Boolean, loaders: Set<String>,
                                classpaths: Map<String, List<String>>, settings: WorkerSettings,
                                bundleDeadline: Long, inspect: (File, File, Set<String>) -> RuntimeResult): RuntimeResult {
    val step = if (dex) "dex-conversion" else "jvm-exports"
    fun failed(result: RuntimeResult) = result.copy(
        attempts = listOf(RuntimeAttempt(step, result.status, result.cause)))
    val workspace = try {
        Files.createTempDirectory("catalog-exports-")
    } catch (error: Exception) {
        return failed(RuntimeResult(null, "runtime_initialization_failure", hash, cause = error.javaClass.simpleName))
    }
    val output = workspace.resolve("result.json").toFile()
    val log = workspace.resolve("worker.log").toFile()
    val prepared = if (dex) workspace.resolve("inspection.jar").toFile() else artifact
    val deadline = minOf(bundleDeadline, System.nanoTime() + TimeUnit.SECONDS.toNanos(settings.timeout_seconds))
    try {
        if (deadline <= System.nanoTime()) return failed(RuntimeResult(null, "runtime_timeout", hash))
        val failure = try {
            // Keep the classpaths separate and off the Windows command line.
            val paths = workspace.resolve("classpaths.json").toFile()
            paths.writeText(runtimeJson.encodeToString(classpaths))
            val process = ProcessBuilder(
                File(workerJavaHome(), "bin/java").absolutePath, "-Xmx${settings.max_heap}", "-Djava.io.tmpdir=$workspace",
                "-cp", System.getProperty("java.class.path"), "me.jman.parser.MainKt",
                if (dex) "--prepare-dex" else "--prepare-jvm",
                family, artifact.absolutePath, output.absolutePath, loaders.joinToString(","), paths.absolutePath
            ).restrictWorkerEnvironment().redirectErrorStream(true).redirectOutput(log).start()
            try {
                process.waitForWorker(deadline, output, log, hash) ?: when (val exit = process.exitValue()) {
                    0 -> if (prepared.isFile) null else RuntimeResult(null, "runtime_initialization_failure", hash)
                    2, 5 -> workerRejection(output, hash, exit)
                    4 -> RuntimeResult(null, "runtime_initialization_failure", hash, cause = "OutOfMemoryError")
                    else -> RuntimeResult(null, "runtime_initialization_failure", hash)
                }
            } finally { process.stopWorker() }
        } catch (error: Exception) {
            if (error is InterruptedException) throw error
            RuntimeResult(null, "runtime_initialization_failure", hash, cause = error.javaClass.simpleName)
        }
        if (failure != null) {
            retainWorkerLog(log, hash, step)
            return failed(failure)
        }
        val accepted = try {
            val exports = runtimeJson.decodeFromString<DexExports>(output.readText())
            require(exports.requireExport == dex)
            loaders.filterTo(mutableSetOf()) { exports.canInspect(it) }.also { require(it.isNotEmpty()) }
        } catch (error: Exception) {
            return failed(RuntimeResult(null, "runtime_initialization_failure", hash, cause = error.javaClass.simpleName))
        }
        return inspect(prepared, output, accepted)
    } finally {
        cleanupWorkerFiles { workspace.deleteRecursively() }
    }
}

internal fun Exception.retryableArchiveRead(): Boolean =
    this is SecurityException || inspectionFailureExit(this, readingArchive = true) == 5

// Both workers can fail to read a local inspection file. Decoding corrupt input
// also throws IOException subclasses, but retrying the same bytes cannot fix it.
private fun inspectionFailureExit(error: Throwable, readingArchive: Boolean = false, artifact: File? = null): Int {
    if (error is DexTranslationFailure) return 5
    val io = generateSequence<Throwable>(error) { it.cause }.take(10)
        .filterIsInstance<java.io.IOException>().lastOrNull()
    return when (io) {
        null, is java.util.zip.ZipException, is java.io.UTFDataFormatException,
        is java.nio.charset.CharacterCodingException -> 2
        // A truncated deflate stream is deterministic. A patcher's own I/O may not be.
        is java.io.EOFException -> if (readingArchive || artifact != null && hasCorruptPatchClass(artifact)) 2 else 5
        else -> 5
    }
}

private fun exportNamespace(loader: String): String? = when (loader) {
    "morphe" -> "app/morphe/patcher"
    "revanced-modern" -> "app/revanced/patcher"
    else -> null
}

private fun DexExports.canInspect(loader: String) =
    accepts(exportNamespace(loader), defer = loader != "legacy-bytecode")

internal fun prepareExportsWorker(args: Array<String>) {
    val output = File(args[3])
    val loaders = args.getOrNull(4)?.split(',') ?: when (args[1]) {
        "Morphe:V1" -> listOf("morphe")
        "ReVanced:v22" -> listOf("revanced-modern", "revanced-legacy")
        "ReVanced:v21" -> listOf("revanced-v3", "legacy-bytecode")
        else -> error("Unsupported bundle family")
    }
    try {
        val artifact = File(args[2])
        val prepared = if (args[0] == "--prepare-jvm") jvmExports(artifact)
            else prepareDexArtifact(artifact, output.parentFile, loaders.any { exportNamespace(it) == null })
        val exports = if (args.size < 6) prepared else {
            val paths = try {
                runtimeJson.decodeFromString<Map<String, List<String>>>(File(args[5]).readText())
            } catch (error: Exception) {
                throw RuntimeStartupFailure("Cannot read runtime classpaths", error)
            }
            prepared.resolveTypes(paths)
        }
        if (loaders.none { exports.canInspect(it) })
            throw IncompletePatchInventory("Missing or conflicting JVM/DEX patch exports")
        output.writeText(runtimeJson.encodeToString(exports))
    } catch (error: RuntimeStartupFailure) {
        reportWorkerFailure(output, error)
        kotlin.system.exitProcess(5)
    } catch (error: OutOfMemoryError) {
        error.printStackTrace()
        kotlin.system.exitProcess(4)
    } catch (error: Exception) {
        reportWorkerFailure(output, error)
        kotlin.system.exitProcess(inspectionFailureExit(error, readingArchive = true))
    } catch (error: LinkageError) {
        reportWorkerFailure(output, error)
        kotlin.system.exitProcess(5)
    }
}

private fun tryRuntimes(artifact: File, hash: String, family: String, candidates: List<RuntimeDefinition>,
                        installed: Map<String, InstalledRuntime>, settings: WorkerSettings,
                        deadline: Long, preparedExports: File?, acceptedLoaders: Set<String>?): RuntimeResult {
    var failure = "runtime_initialization_failure"
    // Each fallback must account for the instances observed on earlier attempts.
    var requiredInstances: MutableMap<String, Int>? = null
    var allRejected = true
    val attempts = mutableListOf<RuntimeAttempt>()
    var remaining = if (family == "Reseam" && isLegacyJvmReseamContainer(artifact))
        prioritizeReseamEngine(candidates, "") else candidates
    while (remaining.isNotEmpty()) {
        if (System.nanoTime() >= deadline) return RuntimeResult(null, "runtime_timeout", hash, attempts = attempts)
        val runtime = remaining.first()
        remaining = remaining.drop(1)
        val installation = installed[runtime.id]
        if (installation?.available != true) {
            allRejected = false
            attempts += RuntimeAttempt(runtime.coordinate, "runtime_unavailable")
            continue
        }
        if ((acceptedLoaders != null && runtime.loader !in acceptedLoaders) ||
            (requiredInstances != null && runtime.loader == "legacy-bytecode")) {
            failure = "incomplete_patch_inventory"
            attempts += RuntimeAttempt(runtime.coordinate, failure, "IncompletePatchInventory")
            continue
        }
        val result = extractWithRuntime(artifact, hash, runtime, installation, settings, deadline,
            preparedExports, requiredInstances)
        result.observedInstances?.let { observed ->
            // Repeated sightings of the same patches are not extra occurrences.
            val counts = requiredInstances ?: mutableMapOf<String, Int>().also { requiredInstances = it }
            for ((key, count) in observed) counts[key] = maxOf(count, counts.getOrDefault(key, 0))
        }
        attempts += RuntimeAttempt(runtime.coordinate, result.status, result.cause)
        if (result.status == "verified") return result.copy(attempts = attempts)
        if (Thread.currentThread().isInterrupted) return result
        if (family == "Reseam") remaining = prioritizeReseamEngine(remaining, result.requiredEngine)
        allRejected = allRejected && result.terminal
        failure = result.status
    }
    return RuntimeResult(null, failure, hash, terminal = allRejected, attempts = attempts)
}

internal fun recordExtraction(
    output: File, version: String, uri: URI, result: RuntimeResult,
    providerDigest: String? = null, family: String? = null, publishedList: ByteArray? = null,
    retained: InventoryBinding? = null, retirements: Map<String, String?> = emptyMap(),
    publishing: PendingInventory? = null
): ExtractionRecord {
    val listHash = if (result.status == "verified") sha256(requireNotNull(publishedList)) else null
    val record = ExtractionRecord(version, uri.toString(), result.status, result.hash,
                                  result.runtime, listHash,
                                  java.time.Instant.now().toString(),
                                  if (result.status == "verified") null else runtimeFingerprint(), providerDigest,
                                  result.terminal, family, runtimeConfigHash(), result.reseamBundle,
                                  parserRevision(), result.completenessVersion, result.attempts.take(40), result.fallbackPatchCount,
                                  retained_audit_list_hash = retained?.listHash,
                                  retained_audit_file_hash = retained?.fileHash,
                                  retained_audit_unattributed = retained?.unattributed == true,
                                  retired_inventories = retirements, pending_inventory = publishing)
    atomicWriteText(output, runtimeJson.encodeToString(record) + "\n")
    return record
}

internal class RuntimeStartupFailure(message: String, cause: Throwable? = null) : IllegalStateException(message, cause)

internal fun runtimeWorker(args: Array<String>) {
    val patches = try {
        if (args[1] == "reseam-jvm") {
            File(args[3]).writeText(inspectLegacyReseam(File(args[2]), File(args[3] + ".jars")).toString())
            return
        }
        val namespace = exportNamespace(args[1])
        val requiredInstances = System.getProperty(REQUIRE_PATCH_INSTANCES)?.let { path ->
            try {
                val receipt = File(path)
                require(receipt.length() in 1L..32L * 1024 * 1024)
                runtimeJson.decodeFromString<Map<String, Int>>(receipt.readText())
            } catch (error: Exception) {
                throw RuntimeStartupFailure("Cannot read runtime instance audit", error)
            }
        }
        // The parent passes the preparation worker's receipt explicitly. Never
        // trust a similarly named file next to a publisher's JVM archive.
        var exports = args.getOrNull(4)?.let { path ->
            try {
                val receipt = File(path)
                require(receipt.length() in 1L..32L * 1024 * 1024)
                runtimeJson.decodeFromString<DexExports>(receipt.readText())
            } catch (error: Exception) {
                throw RuntimeStartupFailure("Cannot read patch export audit", error)
            }
        }
        val artifact = jvmInspectionArtifact(File(args[2]), File(args[3] + ".jars"), namespace) { exports = it }
        fun checkExports(loader: ClassLoader?) {
            if (exports?.accepts(namespace, loader) == false)
                throw IncompletePatchInventory("Missing or conflicting JVM/DEX patch exports")
        }
        val uri = artifact.toURI()
        when (args[1]) {
            "legacy-bytecode" -> {
                checkExports(null)
                parseLegacyPatchBundle(artifact, requiredTypes = exports?.requiredTypes?.values?.flatten()?.toSet().orEmpty())
            }
            "revanced-v3" -> generateV3PatchList(artifact, ::checkExports, requiredInstances)
            "revanced-modern" -> runtimeJson.decodeFromString<JsonArray>(generatePatchesFromUrl(uri, requiredInstances, ::checkExports))
            "revanced-legacy" -> runtimeJson.decodeFromString<JsonArray>(generatePatchesFromUrlWithLegacyPatcher(uri, requiredInstances, ::checkExports))
            "morphe" -> generateMorphePatchList(uri, requiredInstances, ::checkExports) ?: error("Morphe runtime rejected bundle")
            else -> error("Unsupported worker loader")
        }
    } catch (error: RuntimeStartupFailure) {
        // No inspection result: let the parent restart within the existing deadline.
        System.err.println(error.message)
        kotlin.system.exitProcess(1)
    } catch (error: Exception) {
        reportWorkerFailure(File(args[3]), error)
        kotlin.system.exitProcess(inspectionFailureExit(error, artifact = File(args[2])))
    } catch (error: LinkageError) {
        // Static initialization can wrap a temporary I/O failure in a linkage error.
        reportWorkerFailure(File(args[3]), error)
        kotlin.system.exitProcess(inspectionFailureExit(error, artifact = File(args[2])))
    }
    if (!isUsablePatchArray(patches)) {
        File(args[3]).writeText(invalidMetadataResponse)
        kotlin.system.exitProcess(3)
    }
    File(args[3]).writeText(patches.toString())
}

private val sha256Pattern = Regex("[a-f0-9]{64}")

internal fun providerSha256(value: String?): String? =
    value?.trim()?.lowercase()?.removePrefix("sha256:")?.takeIf(sha256Pattern::matches)

/** Provider SHA-256 hashes invalidate proof when an artifact changes at its URL. */
internal fun matchesProviderDigest(expected: String?, actual: String?, recorded: String? = null): Boolean {
    if (expected.isNullOrBlank()) return true
    val checksum = providerSha256(expected) ?: return expected == recorded
    return checksum.equals(actual, ignoreCase = true)
}
