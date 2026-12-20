package me.jman.parser

import com.sun.net.httpserver.HttpServer
import java.io.File
import java.net.InetSocketAddress
import java.net.URI
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger
import java.util.jar.JarEntry
import java.util.jar.JarOutputStream
import kotlin.io.path.createTempDirectory
import kotlin.test.*
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.*

class ExtractionCacheTest {
    private fun isolated(action: (File) -> Unit) {
        val root = createTempDirectory("extraction-cache-").toFile()
        val previous = System.getProperty("catalog.runtime.config")
        val previousManifest = System.getProperty("catalog.runtime.manifest")
        try {
            val config = File(root, "config.json")
            config.writeText("""{"worker":{},"runtimes":[]}""")
            System.setProperty("catalog.runtime.config", config.path)
            val manifest = File(root, "installed.json").apply { writeText("{}") }
            System.setProperty("catalog.runtime.manifest", manifest.path)
            ExtractionCache.clear()
            action(root)
        } finally {
            ExtractionCache.clear()
            if (previous == null) System.clearProperty("catalog.runtime.config")
            else System.setProperty("catalog.runtime.config", previous)
            if (previousManifest == null) System.clearProperty("catalog.runtime.manifest")
            else System.setProperty("catalog.runtime.manifest", previousManifest)
            root.deleteRecursively()
        }
    }

    private val patches = Json.parseToJsonElement("""[{"name":"Cached patch","description":"Old"}]""").jsonArray

    @Test fun verifiedCheckpointAvoidsWorkersOnlyForMatchingDownloadedBytes() = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("matching artifact") }
        val list = File(root, "patches.json")
        val content = LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)
        list.writeText(Json.encodeToString(content))
        val record = ExtractionRecord("v1", artifact.toURI().toString(), "verified",
            file_hash = sha256(artifact).uppercase(), runtime = "test:patcher:1",
            patch_list_hash = sha256(list), bundle_type = "ReVanced:v22",
            runtime_config_hash = runtimeConfigHash())
        ExtractionCache.readAndSeed("ReVanced:v22", record, list.readBytes())
        val hit = extractWithRuntimes(artifact.toURI(), false)
        assertEquals("verified", hit.status)
        assertEquals(patches, hit.patches)
        assertEquals(sha256(artifact), hit.hash)
        // Different URL and bytes represent a replaced upstream artifact on a later run.
        val changed = File(root, "changed.rvp").apply { writeText("replacement") }
        assertNotEquals("verified", extractWithRuntimes(changed.toURI(), false).status)
        assertNull(ExtractionCache.get("Morphe:V1", record.file_hash!!))
        assertNull(ExtractionCache.get("ReVanced:v22", record.file_hash, force = true))
    }

    @Test fun legacyOptionMetadataDoesNotSeedVerifiedResults() = isolated {
        for ((family, option) in listOf(
            "Morphe:V1" to """{"type":"kotlin.collections.List<kotlin.String>","default":"[a, b]"}""",
            "ReVanced:v21" to """{"name":""}""",
            "ReVanced:v22" to """{"name":"  ","key":"theme"}""",
        )) {
            val old = Json.parseToJsonElement("""[{"name":"Patch","options":[$option]}]""").jsonArray
            val bytes = Json.encodeToString(LocalPatchesFile("v1", old, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
            val hash = "a".repeat(64)
            val record = ExtractionRecord("v1", "https://example.test/bundle", "verified",
                file_hash = hash, runtime = "test:patcher:1", patch_list_hash = sha256(bytes),
                bundle_type = family, completeness_version = 4)
            assertNotNull(ExtractionCache.readAndSeed(family, record, bytes))
            assertNull(ExtractionCache.get(family, hash, force = false))
            assertTrue(hasCurrentPatchCompleteness(family, old, 5, record.runtime))
            ExtractionCache.readAndSeed(family, record.copy(completeness_version = AUDITED_EXPORT_COMPLETENESS), bytes)
            assertEquals(old, ExtractionCache.get(family, hash, force = false)?.patches)
        }
    }

    @Test fun legacyReseamDefaultsControlBothCacheSeedingAndHistoricalWork() = isolated { root ->
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        val url = "https://example.test/demo.reseam"
        val hash = "a".repeat(64)
        File(folder, "demo-stable-patches-bundle.json").writeText("""{"version":"v1","download_url":"$url"}""")
        fun checkProof(kind: String, default: String, current: Boolean, version: Int = 1,
                       runtime: String = "builtin:reseam-jvm-inspector:1") {
            ExtractionCache.clear()
            val option = """{"key":"setting","type":"$kind","default":$default}"""
            val inventory = Json.parseToJsonElement("""[{"name":"Patch","options":[$option]}]""").jsonArray
            val bytes = Json.encodeToString(LocalPatchesFile("v1", inventory, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
            val record = ExtractionRecord("v1", url, "verified", file_hash = hash, runtime = runtime,
                patch_list_hash = sha256(bytes), bundle_type = "Reseam", completeness_version = version)
            File(folder, "demo-stable-patches-list.json").writeBytes(bytes)
            File(folder, "demo-stable-extraction.json").writeText(Json.encodeToString(record))
            assertEquals(inventory, ExtractionCache.readAndSeed("Reseam", record, bytes)?.patches)
            assertEquals(current, ExtractionCache.get("Reseam", hash, force = false) != null, option)
            assertEquals(if (current) emptyList() else listOf(folder), historicalCandidates(root, 1, "runtime"), option)
        }
        checkProof("bool", "\"\"", false)
        checkProof("boolean", "false", true)
        checkProof("int", "false", false)
        checkProof("int", "0", true)
        checkProof("float", "0", false)
        checkProof("float", "0.5", true)
        checkProof("string_list", "0.5", false)
        checkProof("string_list", "[]", true)
        checkProof("string", "\"\"", true)
        checkProof("string", "false", false)
        checkProof("path", "[]", false)
        checkProof("bool", "0", false)
        checkProof("boolean", "0.0", false)
        checkProof("bool", "[]", false)
        checkProof("int", "0.5", false)
        checkProof("long", "[]", false)
        checkProof("float", "[]", false)
        checkProof("bool", "null", true)
        checkProof("bool", "\"\"", true, version = 5)
        checkProof("bool", "\"\"", true, runtime = "app.reseam:reseam:1.4.1")
    }

    @Test fun namedExportsAreRecheckedOnceWithoutDiscardingTheirStoredList() = isolated { root ->
        val inventory = Json.parseToJsonElement("""[{"name":"Named export","options":[]}]""").jsonArray
        val bytes = Json.encodeToString(LocalPatchesFile("v1", inventory, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
        val hash = "a".repeat(64)
        for ((family, suffix) in listOf("Morphe:V1" to "mpp", "ReVanced:v22" to "rvp", "ReVanced:v21" to "jar")) {
            val folder = File(root, "demo-patch-bundles").apply { mkdirs() }
            val url = "https://example.test/demo.$suffix"
            File(folder, "demo-stable-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"$url","bundle_type":"$family"}""")
            File(folder, "demo-stable-patches-list.json").writeBytes(bytes)
            for (version in listOf(4, 5, 6)) {
                ExtractionCache.clear()
                val record = ExtractionRecord("v1", url, "verified", file_hash = hash, runtime = "test:runtime:1",
                    patch_list_hash = sha256(bytes), bundle_type = family, completeness_version = version)
                File(folder, "demo-stable-extraction.json").writeText(Json.encodeToString(record))
                assertEquals(inventory, ExtractionCache.readAndSeed(family, record, bytes)?.patches)
                assertEquals(version == 6, ExtractionCache.get(family, hash, force = false) != null, family)
                assertEquals(if (version < 6) listOf(folder) else emptyList(), historicalCandidates(root, 1, "test"), family)
            }
        }
    }

    @Test fun failedAuditKeepsNamedInventoryInsteadOfEmptyEmbeddedMetadata() = failedAudit("[]")

    @Test fun failedAuditKeepsNamedInventoryInsteadOfShorterTaggedMetadata() = failedAudit(null)

    private fun failedAudit(embedded: String?) = isolated { root ->
        File(root, "config.json").writeText(
            """{"worker":{},"runtimes":[{"id":"missing","family":"ReVanced:v22","loader":"revanced-modern",
                "coordinate":"test:patcher:1","dependencies":[]}]}""")
        val artifact = File(root, "bundle.rvp")
        JarOutputStream(artifact.outputStream()).use { jar ->
            jar.putNextEntry(JarEntry("fixture/BundleMarker.class"))
            jar.write(fixtureJvmClass())
            if (embedded != null) {
                jar.putNextEntry(JarEntry("patches.json"))
                jar.write(embedded.toByteArray())
            }
        }
        val hash = sha256(artifact)
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        val url = artifact.toURI().toString()
        File(folder, "demo-stable-patches-bundle.json").writeText("""{"version":"v1","download_url":"$url"}""")
        val list = File(folder, "demo-stable-patches-list.json")
        val proof = File(folder, "demo-stable-extraction.json")
        val bytes = """{ "version":"v1", "metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION,
            "patches":[{"name":"First","options":[]},{"name":"Second"}] }""".toByteArray()
        list.writeBytes(bytes)
        proof.writeText(Json.encodeToString(ExtractionRecord("v1", url, "verified", hash.uppercase(),
            "test:patcher:1", sha256(bytes), bundle_type = "ReVanced:v22", completeness_version = 4)))
        var requests = 0
        val tagged = Json.parseToJsonElement("""[{"name":"Partial"}]""").jsonArray
        fun refresh(): ExtractionRecord {
            val inputs = historicalWork(root, 1, runtimeFingerprint()).historical.getValue(folder)
            processBundle(folder, selectedInputs = inputs, fallback = { _, _ -> requests++; tagged })
            return assertNotNull(readExtractionRecord(proof))
        }
        repeat(2) {
            val failed = refresh()
            assertContentEquals(bytes, list.readBytes())
            assertEquals("runtime_initialization_failure", failed.status)
            assertEquals("runtime_unavailable", failed.runtime_attempts.single().status)
            assertFalse(failed.terminal)
            assertEquals(hash, failed.file_hash)
            assertNull(failed.patch_list_hash)
            assertNull(failed.fallback_patch_count)
            assertEquals(0, failed.completeness_version)
            assertNull(ExtractionCache.get("ReVanced:v22", hash, force = false))
            assertEquals(0, requests)
        }
        // Even a missing manifest fails after the artifact has been hashed.
        assertTrue(File(root, "installed.json").delete())
        val missing = refresh()
        assertEquals(hash, missing.file_hash)
        assertContentEquals(bytes, list.readBytes())
        assertEquals(0, requests)

        artifact.writeText("different binary at the same URL")
        val replacement = refresh()
        assertEquals(sha256(artifact), replacement.file_hash)
        assertEquals(1, replacement.fallback_patch_count)
        assertEquals(tagged, decodePatchList(list.readBytes())?.patches)
    }

    @Test fun failedAuditOnlyProtectsAnIntactListBoundToTheSameArtifact() = isolated { root ->
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        val url = "https://example.test/demo.rvp"
        File(folder, "demo-stable-patches-bundle.json").writeText("""{"version":"v1","download_url":"$url"}""")
        val list = File(folder, "demo-stable-patches-list.json")
        val proof = File(folder, "demo-stable-extraction.json")
        val bytes = Json.encodeToString(LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
        val hash = "a".repeat(64)
        val record = ExtractionRecord("v1", url, "verified", hash, "test:runtime:1", sha256(bytes),
            bundle_type = "ReVanced:v22", completeness_version = 4)
        val empty = JsonArray(emptyList())
        for (other in listOf(record.copy(file_hash = "b".repeat(64)), record.copy(patch_list_hash = "bad"),
                record.copy(status = "unverified"), record.copy(runtime = null), record.copy(version = "v2"),
                record.copy(bundle_type = "Morphe:V1"), record.copy(bundle_type = " "),
                record.copy(download_url = "$url?other"),
                record.copy(provider_digest = "sha256:${"b".repeat(64)}"))) {
            proof.writeText(Json.encodeToString(other))
            list.writeBytes(bytes)
            processBundle(folder, extract = { _, _ -> RuntimeResult(null, "runtime_initialization_failure", hash) },
                fallback = { _, _ -> empty })
            assertEquals(empty, decodePatchList(list.readBytes())?.patches, other.toString())
            assertEquals(0, readExtractionRecord(proof)?.fallback_patch_count)
        }
        proof.writeText(Json.encodeToString(record))
        list.writeBytes(bytes)
        processBundle(folder, extract = { _, _ ->
            RuntimeResult(null, "missing_compatible_runtime", hash, terminal = true)
        }, fallback = { _, _ -> empty })
        assertContentEquals(bytes, list.readBytes())
        assertFalse(assertNotNull(readExtractionRecord(proof)).terminal)
        processBundle(folder, extract = { _, _ ->
            RuntimeResult(null, "runtime_initialization_failure", "b".repeat(64))
        }, fallback = { _, _ -> null })
        assertFalse(list.exists(), "An old list would be published against the replacement binary")
        assertNull(readExtractionRecord(proof)?.patch_list_hash)

        proof.writeText(Json.encodeToString(record))
        list.writeBytes(bytes)
        processBundle(folder, extract = { _, _ ->
            RuntimeResult(empty, "verified", hash, "test:runtime:1", completenessVersion = AUDITED_EXPORT_COMPLETENESS)
        })
        assertEquals(empty, decodePatchList(list.readBytes())?.patches)
        assertEquals(sha256(list), readExtractionRecord(proof)?.patch_list_hash)
        assertTrue(historicalCandidates(root, 1, runtimeFingerprint()).isEmpty())
    }

    private class StoredInventory(
        root: File, version: Int = 4, options: String = "[]", digest: String? = null,
        url: String = "https://example.test/demo.rvp", val original: String = "a".repeat(64),
    ) {
        val replacement = "b".repeat(64)
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        val input = File(folder, "demo-stable-patches-bundle.json")
        val list = File(folder, "demo-stable-patches-list.json")
        val proof = File(folder, "demo-stable-extraction.json")
        val bytes = """{"version":"v1","metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION,
            "patches":[{"name":"First","options":$options},{"name":"Second"}]}""".encodeToByteArray()
        val shorter = Json.parseToJsonElement("""[{"name":"First"}]""").jsonArray
        val failedInspection = RuntimeResult(null, "runtime_parsing_failure", replacement, terminal = true)

        init {
            input.writeText("""{"version":"v1","download_url":"$url","provider_digest":${JsonPrimitive(digest)}}""")
            list.writeBytes(bytes)
            proof.writeText(Json.encodeToString(ExtractionRecord("v1", url, "verified", original.uppercase(),
                "app.revanced:revanced-patcher:21.1.0-dev.5", sha256(bytes), provider_digest = digest,
                bundle_type = "ReVanced:v22", completeness_version = version)))
        }

        fun refresh(result: RuntimeResult, fallback: () -> JsonArray? = { null }): ExtractionRecord {
            ExtractionCache.clear()
            processBundle(folder, extract = { _, _ -> result }, fallback = { _, _ -> fallback() })
            return assertNotNull(readExtractionRecord(proof))
        }

        fun interruptRetirement(result: RuntimeResult): ExtractionRecord {
            val saved = File(folder, "saved-list")
            processBundle(folder, extract = { _, _ ->
                // A directory fails revalidation on every platform, even as root.
                assertTrue(list.renameTo(saved))
                assertTrue(list.mkdir())
                result
            }, fallback = { _, _ -> null })
            assertTrue(list.delete())
            assertTrue(saved.renameTo(list))
            return assertNotNull(readExtractionRecord(proof))
        }

        fun assertRetained(record: ExtractionRecord) {
            assertContentEquals(bytes, list.readBytes())
            assertEquals(sha256(bytes), record.retained_audit_list_hash)
            assertEquals(original, record.retained_audit_file_hash)
            assertNull(record.patch_list_hash)
            assertNull(record.fallback_patch_count)
            assertFalse(record.terminal)
        }
    }

    @Test fun legacyMixedMorpheAllowsEmbeddedRecovery() = legacyMixedMorphe(true)

    @Test fun legacyMixedMorpheAllowsTaggedRecovery() = legacyMixedMorphe(false)

    private fun legacyMixedMorphe(embedded: Boolean) = isolated { root ->
        val url = "https://example.test/demo.mpp"
        with(StoredInventory(root, url = url)) {
            input.writeText("""{"version":"v1","download_url":"$url","bundle_type":"Morphe:V1"}""")
            val mixed = Json.parseToJsonElement("""[{"name":"First"},{"name":null}]""").jsonArray
            list.writeText(Json.encodeToString(LocalPatchesFile("v1", mixed, PATCH_METADATA_SCHEMA_VERSION)))
            proof.writeText(Json.encodeToString(ExtractionRecord("v1", url, "verified", original,
                "app.morphe:morphe-patcher:2.8.2", sha256(list), bundle_type = "Morphe:V1", completeness_version = 3)))
            val failure = failedInspection.copy(hash = original)
            val retry = refresh(failure)
            assertEquals(sha256(list), retry.retained_audit_list_hash)
            assertEquals(original, retry.retained_audit_file_hash)
            assertFalse(retry.terminal)
            val result = if (embedded) refresh(failure.copy(
                embeddedMetadata = listOf(EmbeddedPatchMetadata("v1", shorter)))) else refresh(failure) { shorter }
            assertEquals(shorter, decodePatchList(list.readBytes())?.patches)
            assertEquals(1, result.fallback_patch_count)
            assertNull(result.patch_list_hash)
            assertEquals(if (embedded) original else null, result.retained_audit_file_hash)
        }
    }

    @Test fun namedExportAuditRejectsOlderHashProofsOnRetry() = mixedProofAudit(0, withDigest = false)

    @Test fun namedExportAuditRejectsOlderUriProofsOnRetry() = mixedProofAudit(3, withDigest = true)

    private fun mixedProofAudit(oldVersion: Int, withDigest: Boolean) = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("not a patch archive") }
        val hash = sha256(artifact)
        val digest = if (withDigest) "SHA256:${hash.uppercase()}" else null
        val family = "ReVanced:v22"
        with(StoredInventory(root, url = artifact.toURI().toString(), digest = digest, original = hash)) {
            val old = if (oldVersion == 0) shorter else JsonArray(emptyList())
            val oldBytes = Json.encodeToString(LocalPatchesFile("v1", old, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
            val legacy = assertNotNull(readExtractionRecord(proof)).copy(
                completeness_version = oldVersion, patch_list_hash = sha256(oldBytes))
            ExtractionCache.readAndSeed(family, legacy, oldBytes)
            val cached = assertNotNull(ExtractionCache.get(family, hash, force = false))
            fun ordinaryLookup() = extractWithRuntimes(artifact.toURI(), false, providerDigest = digest)
            assertEquals(cached, ordinaryLookup())
            if (withDigest) {
                // Leave only the provider-digest cache warm and fail before observing the hash.
                ExtractionCache.clear()
                assertTrue(artifact.delete())
                assertEquals(cached, ordinaryLookup())
                processBundle(folder, fallback = { _, _ -> null })
                val unavailable = assertNotNull(readExtractionRecord(proof))
                assertEquals("artifact_unavailable", unavailable.status)
                assertNull(unavailable.file_hash)
                assertRetained(unavailable)
                artifact.writeText("not a patch archive")
            }
            repeat(2) {
                processBundle(folder, fallback = { _, _ -> null })
                val failed = assertNotNull(readExtractionRecord(proof))
                assertEquals("runtime_parsing_failure", failed.status)
                assertEquals(hash, failed.file_hash)
                assertEquals(0, failed.completeness_version)
                assertRetained(failed)
                assertEquals(cached, ordinaryLookup())
            }

            ExtractionCache.put(family, cached.copy(patches = patches, completenessVersion = AUDITED_EXPORT_COMPLETENESS))
            // Another source audited the same bytes before this URI requested an audit.
            assertEquals(AUDITED_EXPORT_COMPLETENESS, ordinaryLookup().completenessVersion)
            assertEquals(patches, ordinaryLookup().patches)
            processBundle(folder, fallback = { _, _ -> null })
            val audited = assertNotNull(readExtractionRecord(proof))
            assertEquals(AUDITED_EXPORT_COMPLETENESS, audited.completeness_version)
            assertEquals(sha256(list), audited.patch_list_hash)
            assertEquals(patches, decodePatchList(list.readBytes())?.patches)
            assertTrue(historicalCandidates(root, 1, runtimeFingerprint()).isEmpty())
            assertEquals(AUDITED_EXPORT_COMPLETENESS, ordinaryLookup().completenessVersion)
            assertNull(extractWithRuntimes(artifact.toURI(), false, force = true, providerDigest = digest).patches)
        }
    }

    @Test fun timeoutCannotDowngradeAnAuditedEmptyInventory() = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("not a patch archive") }
        val hash = sha256(artifact)
        val family = "ReVanced:v22"
        with(StoredInventory(root, url = artifact.toURI().toString(), original = hash)) {
            val empty = JsonArray(emptyList())
            val audited = refresh(RuntimeResult(empty, "verified", hash, "test:runtime:1", completenessVersion = 5))
            val saved = list.readBytes()
            val timeout = refresh(RuntimeResult(null, "artifact_download_timeout"))
            assertEquals(5, timeout.completeness_version)
            assertEquals(hash, timeout.retained_audit_file_hash)
            assertEquals(sha256(saved), timeout.retained_audit_list_hash)

            // A sibling supplies an older checkpoint for the same bytes on the next run.
            ExtractionCache.clear()
            val legacy = audited.copy(completeness_version = 3, patch_list_hash = sha256(bytes))
            ExtractionCache.readAndSeed(family, legacy, bytes)
            assertEquals(3, ExtractionCache.get(family, hash, force = false)?.completenessVersion)
            processBundle(folder, fallback = { _, _ -> null })
            val retry = assertNotNull(readExtractionRecord(proof))
            assertEquals("runtime_parsing_failure", retry.status)
            assertEquals(5, retry.completeness_version)
            assertEquals(sha256(saved), retry.retained_audit_list_hash)
            assertContentEquals(saved, list.readBytes())

            val embedded = EmbeddedPatchMetadata("v1", shorter)
            val failed = refresh(RuntimeResult(null, "runtime_initialization_failure", hash,
                embeddedMetadata = listOf(embedded)))
            assertEquals("runtime_initialization_failure", failed.status)
            assertEquals(5, failed.completeness_version)
            assertNull(failed.fallback_patch_count)
            assertContentEquals(saved, list.readBytes())
        }
    }

    @Test fun olderCheckpointCannotDisplaceAnAuditedResult() = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("not a patch archive") }
        val hash = sha256(artifact)
        with(StoredInventory(root, version = AUDITED_EXPORT_COMPLETENESS, digest = hash, url = artifact.toURI().toString(), original = hash)) {
            val family = "ReVanced:v22"
            val audited = assertNotNull(readExtractionRecord(proof))
            val old = Json.encodeToString(LocalPatchesFile("v1", shorter, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
            val legacy = audited.copy(completeness_version = 3, patch_list_hash = sha256(old))
            list.writeBytes(old)
            proof.writeText(Json.encodeToString(legacy))
            processBundle(folder, fallback = { _, _ -> null })
            assertEquals(3, readExtractionRecord(proof)?.completeness_version)
            assertEquals(shorter, decodePatchList(list.readBytes())?.patches)

            list.writeBytes(bytes)
            proof.writeText(Json.encodeToString(audited))
            ExtractionCache.readAndSeed(family, audited, bytes)
            ExtractionCache.readAndSeed(family, legacy, old)
            assertEquals(AUDITED_EXPORT_COMPLETENESS, ExtractionCache.get(family, hash, force = false)?.completenessVersion)

            processBundle(folder, fallback = { _, _ -> null })
            assertEquals(AUDITED_EXPORT_COMPLETENESS, readExtractionRecord(proof)?.completeness_version)
            assertEquals(decodePatchList(bytes)?.patches, decodePatchList(list.readBytes())?.patches)
        }
    }

    @Test fun exportAuditDoesNotRejectAHealthyProofForReplacementBytes() = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("replacement") }
        with(StoredInventory(root, url = artifact.toURI().toString())) {
            val hash = sha256(artifact)
            ExtractionCache.put("ReVanced:v22", RuntimeResult(shorter, "verified", hash, "test:runtime:1"))
            processBundle(folder, fallback = { _, _ -> null })
            val replacement = assertNotNull(readExtractionRecord(proof))
            assertEquals("verified", replacement.status)
            assertEquals(hash, replacement.file_hash)
            assertEquals(shorter, decodePatchList(list.readBytes())?.patches)
        }
    }

    @Test fun htmlSignInResponsesCannotRetireADigestlessInventory() = isolated { root ->
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                if (it.requestURI.path.endsWith(".rvp")) {
                    it.responseHeaders.add("Location", it.requestURI.path.removeSuffix(".rvp"))
                    it.sendResponseHeaders(302, -1)
                } else {
                    val login = if (it.requestURI.path == "/typed") {
                        it.responseHeaders.add("Content-Type", "text/html; charset=UTF-8")
                        "<form>Sign in</form>"
                    } else when (it.requestURI.path) {
                        "/comment" -> "<!-- proxy -->\n<html>Sign in</html>"
                        "/form" -> "<FORM method='post'>Sign in</FORM>"
                        else -> "\uFEFF \n<!DOCTYPE html><html><body>Sign in</body></html>"
                    }
                    val body = login.encodeToByteArray()
                    it.sendResponseHeaders(200, body.size.toLong())
                    it.responseBody.write(body)
                }
            }
        }
        server.start()
        try {
            for (name in listOf("typed", "untyped", "comment", "form")) {
                val url = "http://127.0.0.1:${server.address.port}/$name.rvp"
                with(StoredInventory(File(root, name).apply { mkdir() }, url = url)) {
                    processBundle(folder, fallback = { _, _ -> null })
                    val record = assertNotNull(readExtractionRecord(proof))
                    assertEquals("artifact_unavailable", record.status, name)
                    assertNull(record.file_hash)
                    assertRetained(record)
                }
            }
        } finally { server.stop(0) }
    }

    private object WorkerHomeProbe {
        @JvmStatic fun main(args: Array<String>) {
            check(workerJavaHome() == System.getProperty("java.home"))
            System.setProperty("catalog.worker.java_home", "worker-override")
            check(workerJavaHome() == "worker-override")
        }
    }

    @Test fun workerIgnoresAnUnrelatedAmbientJavaHome() = isolated { root ->
        val probe = WorkerHomeProbe::class.java
        val classpath = listOf(probe, ExtractionRecord::class.java, Unit::class.java)
            .joinToString(File.pathSeparator) { File(it.protectionDomain.codeSource.location.toURI()).path }
        val output = File(root, "probe.log")
        val executable = File(System.getProperty("java.home"), "bin/java")
        val process = ProcessBuilder(executable.path, "-cp", classpath, probe.name).apply {
            environment().remove("CATALOG_WORKER_JAVA_HOME")
            environment().remove("JAVA_HOME_21_X64")
            environment()["JAVA_HOME"] = File(root, "old-jdk").path
        }.redirectErrorStream(true).redirectOutput(output).start()
        try {
            assertTrue(process.waitFor(30, java.util.concurrent.TimeUnit.SECONDS))
            assertEquals(0, process.exitValue(), output.readText())
        } finally { if (process.isAlive) process.destroyForcibly().waitFor() }
    }

    @Test fun plainTextErrorsCannotRetireADigestlessInventory() = isolated { root ->
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                val body = "Service unavailable".encodeToByteArray()
                it.responseHeaders.add("Content-Type", "text/plain; charset=UTF-8")
                it.sendResponseHeaders(200, body.size.toLong())
                it.responseBody.write(body)
            }
        }
        server.start()
        try {
            with(StoredInventory(root, url = "http://127.0.0.1:${server.address.port}/bundle.rvp")) {
                processBundle(folder, fallback = { _, _ -> null })
                val record = assertNotNull(readExtractionRecord(proof))
                assertRetained(record)
                assertEquals("artifact_unavailable", record.status)
                assertNull(record.file_hash)
            }
        } finally { server.stop(0) }
    }

    @Test fun jsonErrorsCannotRetireADigestlessInventory() = isolated { root ->
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                val body = when (it.requestURI.path) {
                    "/api.rvp" -> {
                        it.responseHeaders.add("Content-Type", "application/problem+json; charset=utf-8")
                        """{"error":"authentication required"}"""
                    }
                    "/quoted.rvp" -> {
                        it.responseHeaders.add("Content-Type", "application/json")
                        "\"unavailable\""
                    }
                    else -> "\uFEFF  [ {\"message\":\"login required\"} ]"
                }.encodeToByteArray()
                it.sendResponseHeaders(200, body.size.toLong())
                it.responseBody.write(body)
            }
        }
        server.start()
        try {
            for (name in listOf("api", "quoted", "untyped")) {
                val url = "http://127.0.0.1:${server.address.port}/$name.rvp"
                with(StoredInventory(File(root, name).apply { mkdir() }, url = url)) {
                    processBundle(folder, fallback = { _, _ -> null })
                    val record = assertNotNull(readExtractionRecord(proof))
                    assertEquals("artifact_unavailable", record.status, name)
                    assertNull(record.file_hash)
                    assertRetained(record)
                }
            }
        } finally { server.stop(0) }
    }

    @Test fun incompleteDownloadsCannotRetireADigestlessInventory() = isolated { root ->
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                val code = it.requestURI.path.removePrefix("/").substringBefore('.').toInt()
                if (code == 204) it.sendResponseHeaders(code, -1) else {
                    if (code == 206) it.responseHeaders.add("Content-Range", "bytes 0-2/100")
                    it.sendResponseHeaders(code, 3)
                    it.responseBody.write("PK!".encodeToByteArray())
                }
            }
        }
        server.start()
        try {
            for (code in listOf(206, 204, 202)) {
                val url = "http://127.0.0.1:${server.address.port}/$code.rvp"
                with(StoredInventory(File(root, "$code").apply { mkdir() }, url = url)) {
                    processBundle(folder, fallback = { _, _ -> JsonArray(emptyList()) })
                    val record = assertNotNull(readExtractionRecord(proof))
                    assertEquals("artifact_unavailable", record.status, "HTTP $code")
                    assertNull(record.file_hash)
                    assertRetained(record)
                }
            }
        } finally { server.stop(0) }
    }

    @Test fun restoredMigrationKeepsOwnershipWithoutSeedingTheCache() = isolated { root ->
        with(StoredInventory(root, version = 5)) {
            val verified = assertNotNull(readExtractionRecord(proof))
            proof.writeText(Json.encodeToString(verified.copy(patch_list_hash = null,
                retained_audit_file_hash = original, retained_audit_list_hash = sha256(bytes))))
            val failed = refresh(failedInspection.copy(hash = original)) { JsonArray(emptyList()) }
            assertRetained(failed)
            assertNull(ExtractionCache.get("ReVanced:v22", original, force = false))
        }
    }

    @Test fun legacyFamilyOmissionProtectsExactBytesWithoutSeedingTheCache() = isolated { root ->
        with(StoredInventory(root, version = 5)) {
            val verified = assertNotNull(readExtractionRecord(proof))
            for (family in listOf(null, "")) {
                proof.writeText(Json.encodeToString(verified.copy(bundle_type = family)))
                val failed = refresh(failedInspection.copy(hash = original)) { JsonArray(emptyList()) }
                assertRetained(failed)
                assertEquals("ReVanced:v22", failed.bundle_type)
                assertNull(ExtractionCache.get("ReVanced:v22", original, force = false))
            }
        }
    }

    @Test fun embeddedFallbackSurvivesARetryAndCanBeMigratedOrVerified() = isolated { root ->
        with(StoredInventory(root)) {
            val unsupported = failedInspection.copy(terminal = false,
                embeddedMetadata = listOf(EmbeddedPatchMetadata(null, shorter)))
            val published = refresh(unsupported)
            assertEquals(unsupported.status, published.status)
            assertEquals(1, published.fallback_patch_count)
            assertNull(published.patch_list_hash)
            assertEquals(replacement, published.retained_audit_file_hash)
            assertEquals(sha256(list), published.retained_audit_list_hash)

            // A parser upgrade can change the encoding of the same embedded list.
            list.writeText(Json.encodeToString(LocalPatchesFile("v1", shorter, metadata_schema_version = 0)))
            proof.writeText(Json.encodeToString(published.copy(retained_audit_list_hash = sha256(list))))
            val retry = refresh(RuntimeResult(null, "artifact_download_timeout")) { JsonArray(emptyList()) }
            assertEquals(replacement, retry.retained_audit_file_hash)
            assertEquals(sha256(list), retry.retained_audit_list_hash)
            assertEquals(1, retry.fallback_patch_count)
            val migrated = refresh(unsupported)
            assertEquals(PATCH_METADATA_SCHEMA_VERSION, decodePatchList(list.readBytes())?.metadata_schema_version)
            assertEquals(sha256(list), migrated.retained_audit_list_hash)
            assertNull(ExtractionCache.get("ReVanced:v22", replacement, force = false))

            val verified = refresh(RuntimeResult(patches, "verified", replacement, "test:runtime:1"))
            assertEquals(patches, decodePatchList(list.readBytes())?.patches)
            assertEquals(sha256(list), verified.patch_list_hash)
            assertNull(verified.retained_audit_file_hash)
            assertNull(verified.retained_audit_list_hash)
            assertNull(verified.fallback_patch_count)
        }
    }

    @Test fun interruptedRuntimePublicationStillRetiresOnReplacement() = interruptedPublication(false)

    @Test fun interruptedEmbeddedPublicationStillRetiresOnReplacement() = interruptedPublication(true)

    private fun interruptedPublication(embedded: Boolean) = isolated { root ->
        with(StoredInventory(root)) {
            val result = if (embedded) failedInspection.copy(
                embeddedMetadata = listOf(EmbeddedPatchMetadata("v1", shorter)))
            else RuntimeResult(shorter, "verified", replacement, "test:runtime:1")
            processBundle(folder, extract = { _, _ -> result }, publishList = { file, data ->
                atomicWriteBytes(file, data)
                throw java.io.IOException("Interrupted before recording the result")
            })
            assertEquals(shorter, decodePatchList(list.readBytes())?.patches)
            val pending = assertNotNull(readExtractionRecord(proof))
            assertEquals(replacement, pending.file_hash)
            assertNull(pending.patch_list_hash)
            assertFalse(pending.terminal)
            assertNotEquals("verified", pending.status)
            val timeout = refresh(RuntimeResult(null, "artifact_download_timeout"))
            assertEquals(replacement, timeout.retained_audit_file_hash)
            assertEquals(sha256(list), timeout.retained_audit_list_hash)
            assertEquals(if (embedded) 1 else null, timeout.fallback_patch_count)
            val next = refresh(failedInspection.copy(hash = original))
            assertFalse(list.exists())
            assertTrue(replacement in next.retired_inventories)
        }
    }

    @Test fun interruptedPublicationPreservesOldBytesButNeverClaimsEdits() = isolated { root ->
        with(StoredInventory(root)) {
            val runtime = RuntimeResult(shorter, "verified", original, "test:runtime:1")
            var attempted = false
            processBundle(folder, extract = { _, _ -> runtime }, publishList = { _, _ ->
                attempted = true
                throw java.io.IOException("Interrupted before list replacement")
            })
            assertTrue(attempted)
            assertRetained(refresh(RuntimeResult(null, "artifact_download_timeout")))
            processBundle(folder, extract = { _, _ -> runtime }, publishList = { file, data ->
                atomicWriteBytes(file, data)
                throw java.io.IOException("Interrupted after list replacement")
            })
            list.appendText("\n")
            val edited = list.readBytes()
            refresh(failedInspection)
            assertContentEquals(edited, list.readBytes())
        }
    }

    @Test fun replacingAnArchiveLeavesEditedAndIndependentlyPublishedListsAlone() = isolated { root ->
        with(StoredInventory(root)) {
            val mismatched = EmbeddedPatchMetadata("v2", shorter)
            val publisher = refresh(failedInspection.copy(embeddedMetadata = listOf(mismatched))) { shorter }
            assertEquals(1, publisher.fallback_patch_count)
            assertNull(publisher.retained_audit_list_hash)
            assertNull(publisher.retained_audit_file_hash)
            val independent = list.readBytes()
            refresh(failedInspection.copy(hash = original))
            assertContentEquals(independent, list.readBytes())

            val embedded = refresh(failedInspection.copy(embeddedMetadata = listOf(mismatched.copy(version = "v1"))))
            assertEquals(sha256(list), embedded.retained_audit_list_hash)
            list.appendText("\n")
            val edited = list.readBytes()
            refresh(failedInspection.copy(hash = original))
            assertContentEquals(edited, list.readBytes())
        }
    }

    @Test fun timeoutDoesNotLoseTheOwnerBeforeAReplacementFailsInspection() = isolated { root ->
        with(StoredInventory(root)) {
            val timeout = refresh(RuntimeResult(null, "artifact_download_timeout"))
            val failed = refresh(failedInspection)
            assertFalse(list.exists(), "The old inventory must not be published for the replacement")
            assertNull(timeout.file_hash)
            assertEquals(sha256(bytes), timeout.retained_audit_list_hash)
            assertEquals(original, timeout.retained_audit_file_hash)
            assertEquals(replacement, failed.file_hash)
            assertTrue(failed.terminal)
            assertNull(failed.retained_audit_list_hash)
            assertNull(failed.retained_audit_file_hash)
        }
    }

    @Test fun interruptedRetirementRevokesProofAndRetriesOnlyTheOriginalList() = isolated { root ->
        with(StoredInventory(root, version = 5)) {
            repeat(2) {
                val pending = interruptRetirement(failedInspection)
                assertEquals("inventory_retirement_pending", pending.status)
                assertNull(pending.file_hash)
                assertRetained(pending)
                assertEquals(listOf(folder), historicalCandidates(root, 1, runtimeFingerprint()))
            }
            val failed = refresh(failedInspection)
            assertFalse(list.exists())
            assertEquals(replacement, failed.file_hash)
            assertNull(failed.retained_audit_file_hash)
            assertNull(failed.retained_audit_list_hash)
            assertTrue(failed.terminal)
        }
    }

    @Test fun hashlessRetriesPreserveTheOriginalRetirementWithoutOwningNewLists() = isolated { root ->
        with(StoredInventory(root)) {
            val pending = interruptRetirement(failedInspection)
            val cutoff = "2026-09-01T00:00:00Z"
            proof.writeText(Json.encodeToString(pending.copy(attempted_at = cutoff)))
            val cooldown = RuntimeResult(null, "provider_cooldown", paused = true)
            val timeout = RuntimeResult(null, "artifact_download_timeout")
            fun assertRetired(record: ExtractionRecord) {
                assertNull(record.file_hash)
                assertNull(record.retained_audit_file_hash)
                assertNull(record.retained_audit_list_hash)
                assertFalse(record.terminal)
                val data = Json.parseToJsonElement(proof.readText()).jsonObject
                assertEquals(buildJsonObject { put(original, JsonPrimitive(cutoff)) }, data["retired_inventories"])
            }
            val cooled = refresh(cooldown) { fail("Cooldown must not fetch a fallback") }
            assertFalse(list.exists())
            assertEquals("provider_cooldown", cooled.status)
            assertRetired(cooled)
            assertRetired(refresh(timeout))
            val fallback = refresh(timeout) { shorter }
            assertRetired(fallback)
            assertEquals(1, fallback.fallback_patch_count)
            assertTrue(list.exists())
            assertRetired(refresh(timeout))
            assertTrue(list.exists())
            val replacementRecord = refresh(failedInspection)
            assertEquals(replacement, replacementRecord.file_hash)
            assertEquals(mapOf<String, String?>(original to cutoff), replacementRecord.retired_inventories)
        }
    }

    @Test fun completedRetirementSurvivesARejectedReplacementAndLaterRetries() = isolated { root ->
        with(StoredInventory(root)) {
            val timeout = RuntimeResult(null, "artifact_unavailable")
            assertRetained(refresh(timeout))
            val rejected = refresh(failedInspection)
            assertFalse(list.exists())
            assertEquals(replacement, rejected.file_hash)
            assertNull(rejected.retained_audit_file_hash)
            val cutoff = assertNotNull(rejected.retired_inventories[original])
            val marks = mapOf<String, String?>(original to cutoff)
            assertEquals(marks, refresh(timeout).retired_inventories)
            val verified = refresh(RuntimeResult(shorter, "verified", replacement, runtime = "test"))
            assertEquals(marks, verified.retired_inventories)
            val retained = refresh(timeout)
            assertEquals(replacement, retained.retained_audit_file_hash)
            assertEquals(marks, retained.retired_inventories)
            val reverted = refresh(failedInspection.copy(hash = original))
            assertEquals(setOf(replacement), reverted.retired_inventories.keys)
            assertFalse(list.exists())
        }
    }

    @Test fun retryingALockedRetirementDoesNotAdvanceItsCutoff() = isolated { root ->
        with(StoredInventory(root)) {
            val pending = interruptRetirement(failedInspection).copy(attempted_at = "2026-09-01T00:00:00Z")
            proof.writeText(Json.encodeToString(pending))
            val timeout = RuntimeResult(null, "artifact_download_timeout")
            assertEquals(pending, interruptRetirement(timeout))
            assertEquals(pending, interruptRetirement(failedInspection))
            val recovered = refresh(failedInspection.copy(hash = original, paused = true))
            assertEquals(original, recovered.file_hash)
            assertRetained(recovered)
            assertFalse("retired_inventories" in Json.parseToJsonElement(proof.readText()).jsonObject)
        }
    }

    @Test fun aRetirementCannotFollowADifferentReleaseThroughATimeout() = isolated { root ->
        with(StoredInventory(root)) {
            interruptRetirement(failedInspection)
            input.writeText(input.readText().replace("v1", "v2"))
            assertEquals("v2", refresh(RuntimeResult(null, "artifact_download_timeout")).version)
            assertContentEquals(bytes, list.readBytes())
            assertFalse("retired_inventories" in Json.parseToJsonElement(proof.readText()).jsonObject)
        }
    }

    @Test fun onlyReconfirmingTheOwnerCancelsAnInterruptedRetirement() = isolated { root ->
        with(StoredInventory(root)) {
            interruptRetirement(failedInspection)
            assertRetained(refresh(failedInspection.copy(hash = original)))
            val timeout = RuntimeResult(null, "artifact_download_timeout")
            assertRetained(refresh(timeout))

            interruptRetirement(failedInspection)
            val failed = refresh(timeout)
            assertFalse(list.exists())
            assertNull(failed.file_hash)
            assertNull(failed.retained_audit_file_hash)
            assertFalse(failed.terminal)
        }
    }

    @Test fun interruptedRetirementKeepsEmbeddedOwnershipButDoesNotClaimAnEdit() = isolated { root ->
        with(StoredInventory(root)) {
            val embedded = EmbeddedPatchMetadata(null, shorter)
            val published = refresh(failedInspection.copy(embeddedMetadata = listOf(embedded)))
            val retry = failedInspection.copy(hash = original)
            val pending = interruptRetirement(retry)
            assertNull(pending.file_hash)
            assertFalse(pending.terminal)
            assertEquals(1, pending.fallback_patch_count)
            assertEquals(replacement, pending.retained_audit_file_hash)
            assertEquals(published.retained_audit_list_hash, pending.retained_audit_list_hash)

            list.appendText("\n")
            val edited = list.readBytes()
            val failed = refresh(retry)
            assertContentEquals(edited, list.readBytes())
            assertNull(failed.retained_audit_file_hash)
            assertNull(failed.retained_audit_list_hash)
            assertNull(failed.fallback_patch_count)
            assertEquals(original, failed.file_hash)
        }
    }

    @Test fun timeoutAfterAProviderDigestChangeDoesNotRebindTheOldList() = isolated { root ->
        with(StoredInventory(root, digest = "a".repeat(64))) {
            input.writeText(input.readText().replace(original, replacement))
            val timeout = refresh(RuntimeResult(null, "artifact_download_timeout"))
            assertNull(timeout.file_hash)
            assertEquals(replacement, timeout.provider_digest)
            assertFalse(list.exists(), "The announced checksum already rules out the old inventory")
            assertNull(timeout.retained_audit_file_hash)
            assertNull(timeout.retained_audit_list_hash)
            assertFalse(timeout.terminal)
            val failed = refresh(failedInspection)
            assertFalse(list.exists())
            assertEquals(replacement, failed.file_hash)
            assertTrue(failed.terminal)
        }
    }

    @Test fun announcedReplacementAllowsTaggedFallbackWithoutTrustingRejectedBytes() = isolated { root ->
        for (status in listOf("artifact_digest_mismatch", "artifact_download_timeout")) {
            with(StoredInventory(File(root, status).apply { mkdir() }, digest = "a".repeat(64))) {
                val timeout = RuntimeResult(null, "artifact_download_timeout")
                assertRetained(refresh(timeout))
                val digest = " SHA256:${replacement.uppercase()} "
                input.writeText(input.readText().replace(original, digest))
                val rejected = failedInspection.copy(hash = original,
                    embeddedMetadata = listOf(EmbeddedPatchMetadata(null, JsonArray(emptyList()))))
                val record = refresh(if (status == timeout.status) timeout else rejected) {
                    assertFalse(list.exists())
                    shorter
                }
                assertEquals(shorter, decodePatchList(list.readBytes())?.patches)
                assertEquals(status, record.status)
                assertEquals(digest, record.provider_digest)
                assertEquals(1, record.fallback_patch_count)
                assertNull(record.file_hash)
                assertNull(record.patch_list_hash)
                assertNull(record.retained_audit_file_hash)
                assertNull(record.retained_audit_list_hash)
                assertFalse(record.terminal)
            }
        }
    }

    @Test fun onlyARecognizedDifferentProviderChecksumCanRetireWithoutADownload() = isolated { root ->
        with(StoredInventory(root, digest = "a".repeat(64))) {
            val metadata = input.readText()
            val timeout = RuntimeResult(null, "artifact_download_timeout")
            for (digest in listOf("SHA256:${original.uppercase()}", "sha256:bad", "other:$replacement")) {
                input.writeText(metadata.replace(original, digest))
                assertRetained(refresh(timeout) { fail("Still owned for $digest") })
            }
            input.writeText(metadata.replace(original, replacement))
            val paused = refresh(RuntimeResult(null, "provider_cooldown", paused = true)) {
                fail("Must defer fallback")
            }
            assertFalse(list.exists())
            assertEquals("provider_cooldown", paused.status)
            assertNull(paused.file_hash)
            assertFalse(paused.terminal)
        }
    }

    @Test fun hashlessRetriesDoNotDowngradeAnIntactInventoryToTaggedMetadata() = isolated { root ->
        with(StoredInventory(root)) {
            refresh(RuntimeResult(null, "artifact_download_timeout"))
            val unavailable = refresh(RuntimeResult(null, "artifact_unavailable")) { shorter }
            assertRetained(unavailable)
            assertNull(unavailable.file_hash)
            val same = refresh(failedInspection.copy(hash = original)) { shorter }
            assertRetained(same)
            assertEquals(original, same.file_hash)
            assertNull(ExtractionCache.get("ReVanced:v22", original, force = false))
            assertEquals(listOf(folder), historicalCandidates(root, 1, runtimeFingerprint()))
        }
    }

    @Test fun legacyNamedOptionsDoNotHideTheOwnerOfAnInventory() = isolated { root ->
        with(StoredInventory(root, options = """[{"name":"appIcon"}]""")) {
            val failed = refresh(failedInspection)
            assertFalse(list.exists())
            assertEquals(replacement, failed.file_hash)
            assertTrue(failed.terminal)
        }
    }

    @Test fun currentInventoryAlsoExpiresWhenReplacementInspectionFails() = isolated { root ->
        with(StoredInventory(root, version = 5)) {
            val failed = refresh(failedInspection) { throw ProviderCooldown("https://example.test") }
            assertFalse(list.exists())
            assertEquals(replacement, failed.file_hash)
            assertFalse(failed.terminal)
        }
    }

    @Test fun rejectedBytesCannotReplaceAnInventoryConfirmedByTheProvider() = isolated { root ->
        with(StoredInventory(root, digest = "SHA256:${"A".repeat(64)}")) {
            val mismatch = refresh(failedInspection) { shorter }
            assertEquals("artifact_digest_mismatch", mismatch.status)
            assertRetained(mismatch)
            assertNull(mismatch.file_hash)
            assertRetained(refresh(RuntimeResult(null, "artifact_digest_mismatch", replacement)))
            assertRetained(refresh(failedInspection.copy(hash = original)) { shorter })
        }
    }

    @Test fun repeatedDownloadOfPausedRejectionUpdatesOnlyTheObservation() = isolated { root ->
        with(StoredInventory(root)) {
            assertTrue(list.delete())
            val old = refresh(failedInspection.copy(hash = original)).copy(attempted_at = "2025-01-01T00:00:00Z")
            assertTrue(old.terminal)
            proof.writeText(Json.encodeToString(old))
            val observed = refresh(failedInspection.copy(hash = original, paused = true)) {
                fail("An unchanged terminal rejection must still skip fallback")
            }
            assertEquals(old.attempted_at, observed.attempted_at)
            val stamp = Json.parseToJsonElement(proof.readText()).jsonObject["artifact_observed_at"]
            assertTrue(java.time.Instant.parse(assertNotNull(stamp).jsonPrimitive.content) >
                java.time.Instant.parse(old.attempted_at))
            assertEquals(old.status, observed.status)
            assertEquals(old.failure_fingerprint, observed.failure_fingerprint)
            assertTrue(observed.terminal)
            assertFalse(historyDeferral(input).exists())
        }
    }

    @Test fun repeatedDownloadPrecedesASiblingAfterMetadataCooldown() = repeatDuringCooldown(false)

    @Test fun repeatedDownloadPrecedesASiblingAfterSupportCooldown() = repeatDuringCooldown(true)

    private fun repeatDuringCooldown(support: Boolean) = isolated { root ->
        with(StoredInventory(root)) {
            assertTrue(list.delete())
            val earlier = ExtractionRecord("v1", "https://example.test/demo.rvp", "runtime_unavailable",
                original, attempted_at = "2025-01-01T00:00:00Z", bundle_type = "ReVanced:v22")
            proof.writeText(Json.encodeToString(earlier))
            val blocked = RuntimeResult(null, "provider_cooldown", paused = true)
            assertEquals(earlier, refresh(blocked))
            val sibling = java.time.Instant.parse("2025-01-02T00:00:00Z")
            val result = if (support) blocked.copy(hash = original) else failedInspection.copy(hash = original)
            var metadata = false
            processBundle(folder, selectedInputs = listOf(input), extract = { _, _ -> result }, fallback = { _, _ ->
                metadata = true
                throw ProviderCooldown("https://example.test")
            })
            assertEquals(!support, metadata)
            val observed = assertNotNull(readExtractionRecord(proof))
            assertEquals(original, observed.file_hash)
            assertTrue(java.time.Instant.parse(observed.attempted_at) > sibling, "Stale download observation")
            assertEquals(earlier.copy(attempted_at = observed.attempted_at), observed)
            assertFalse(observed.terminal)
            assertNull(observed.patch_list_hash)
            assertTrue(historyDeferral(input).isFile)
            assertEquals(listOf(folder), historicalCandidates(root, 1, runtimeFingerprint()))
        }
    }

    @Test fun cooldownRetiresInstalledPendingInventory() = pendingDuringCooldown(edited = false)

    @Test fun cooldownLeavesEditedPendingInventoryAlone() = pendingDuringCooldown(edited = true)

    private fun pendingDuringCooldown(edited: Boolean) = isolated { root ->
        val url = "https://pending-$edited.example.test/demo.rvp"
        with(StoredInventory(root, url = url)) {
            processBundle(folder, extract = { _, _ -> RuntimeResult(shorter, "verified", replacement, "test:runtime:1") },
                publishList = { file, data ->
                    atomicWriteBytes(file, data)
                    throw java.io.IOException("Interrupted before recording the result")
                })
            val pending = assertNotNull(readExtractionRecord(proof))
            assertEquals(sha256(list), pending.pending_inventory?.list_hash)
            assertNull(pending.patch_list_hash)
            assertNull(pending.retained_audit_list_hash)
            if (edited) list.appendText("\n")
            val installed = list.readBytes()
            assertFailsWith<ProviderCooldown> { URI(url).toURL().deferProvider("600", null, true) }
            fun plan(digest: String?): HistoricalWork {
                input.writeText("""{"version":"v1","download_url":"$url","provider_digest":${JsonPrimitive(digest)}}""")
                return historicalWork(root, 1, runtimeFingerprint()).also {
                    assertTrue(it.historical.isEmpty() && it.latest.isEmpty() && it.deferred == 0)
                }
            }
            assertTrue(plan(null).retirements.isEmpty())
            assertTrue(plan("sha256:$replacement").retirements.isEmpty())
            val retirements = plan("sha256:$original").retirements
            assertEquals(listOf(input), retirements)
            processBundle(folder, selectedInputs = retirements, retireOnly = true)
            assertTrue(plan(null).retirements.isEmpty())
            if (edited) assertContentEquals(installed, list.readBytes())
            else {
                assertFalse(list.exists())
                assertTrue(replacement in assertNotNull(readExtractionRecord(proof)).retired_inventories)
            }
        }
    }

    @Test fun cooldownNeedsEvidenceOfAReplacementToRetireTheOldInventory() = isolated { root ->
        with(StoredInventory(root)) {
            val old = assertNotNull(readExtractionRecord(proof)).copy(status = "runtime_initialization_failure",
                patch_list_hash = null, retained_audit_list_hash = sha256(bytes))
            proof.writeText(Json.encodeToString(old))
            val cooldown = RuntimeResult(null, "provider_cooldown", paused = true)
            assertEquals(old, refresh(cooldown))
            val repeated = refresh(cooldown.copy(hash = original))
            assertNotNull(repeated.attempted_at)
            assertEquals(old.copy(attempted_at = repeated.attempted_at), repeated)
            assertEquals(repeated, refresh(cooldown))
            assertContentEquals(bytes, list.readBytes())
            val deferred = refresh(cooldown.copy(hash = replacement)) { fail("Must defer fallback") }
            assertFalse(list.exists())
            assertEquals(replacement, deferred.file_hash)
            assertFalse(deferred.terminal)
        }
    }

    @Test fun missingRuntimeAllowsTaggedRecoveryAfterATimeout() = retryUnattributed(embedded = false)

    @Test fun missingRuntimeAllowsEmbeddedRecoveryAfterATimeout() = retryUnattributed(embedded = true)

    private fun retryUnattributed(embedded: Boolean) = isolated { root ->
        with(StoredInventory(root)) {
            val legacy = assertNotNull(readExtractionRecord(proof)).copy(runtime = null)
            proof.writeText(Json.encodeToString(legacy))
            val rejected = failedInspection.copy(hash = original)
            var requests = 0
            val pending = refresh(rejected) {
                requests++
                throw java.net.SocketTimeoutException("Metadata timed out")
            }
            assertEquals(1, requests)
            assertRetained(pending)
            val retry = if (embedded) rejected.copy(
                embeddedMetadata = listOf(EmbeddedPatchMetadata(null, shorter))) else rejected
            val recovered = refresh(retry) { requests++; shorter }
            assertEquals(if (embedded) 1 else 2, requests)
            assertEquals(1, recovered.fallback_patch_count)
            assertEquals(shorter, decodePatchList(list.readBytes())?.patches)
            assertNull(recovered.patch_list_hash)
            assertEquals(if (embedded) original else null, recovered.retained_audit_file_hash)
            assertFalse(proof.readText().contains("retained_audit_unattributed"))
        }
    }

    @Test fun missingRuntimeStillRetiresTheBoundListAfterATimeout() = isolated { root ->
        with(StoredInventory(root)) {
            val legacy = assertNotNull(readExtractionRecord(proof)).copy(runtime = null)
            proof.writeText(Json.encodeToString(legacy))
            assertRetained(refresh(failedInspection.copy(hash = original)) { throw java.io.IOException() })
            val failed = refresh(failedInspection)
            assertFalse(list.exists())
            assertTrue(original in failed.retired_inventories)
        }
    }

    @Test fun missingRuntimeDoesNotHideAReplacementOfTheBoundBinary() = isolated { root ->
        with(StoredInventory(root)) {
            val legacy = assertNotNull(readExtractionRecord(proof)).copy(runtime = null)
            proof.writeText(Json.encodeToString(legacy))
            val result = refresh(failedInspection)
            assertFalse(list.exists(), "The list is still bound to the replaced binary")
            assertEquals(replacement, result.file_hash)
            assertTrue(original in result.retired_inventories)
        }
    }

    @Test fun aModifiedListIsNotRetiredUsingAnEarlierRetryRecord() = isolated { root ->
        with(StoredInventory(root)) {
            refresh(failedInspection.copy(hash = original))
            val edited = bytes + '\n'.code.toByte()
            list.writeBytes(edited)
            refresh(failedInspection)
            assertContentEquals(edited, list.readBytes())
            assertEquals(1, refresh(failedInspection) { shorter }.fallback_patch_count)
        }
    }

    @Test fun namedOptionProofDependsOnThePatcherThatExtractedIt() = isolated {
        val family = "ReVanced:v22"
        val legacy = "app.revanced:revanced-patcher:21.1.0-dev.5"
        val modern = "app.revanced:patcher-jvm:22.1.0-dev.1"
        val named = """{"name":"versionCode","type":"kotlin.String"}"""
        fun seed(runtime: String, version: Int, option: String = named): RuntimeResult? {
            ExtractionCache.clear()
            val patches = Json.parseToJsonElement("""[{"name":"Patch","options":[$option]}]""").jsonArray
            val bytes = Json.encodeToString(LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)).toByteArray()
            val hash = "a".repeat(64)
            val record = ExtractionRecord("v1", "https://example.test/bundle.rvp", "verified",
                file_hash = hash, runtime = runtime, patch_list_hash = sha256(bytes),
                bundle_type = family, completeness_version = version)
            assertEquals(patches, ExtractionCache.readAndSeed(family, record, bytes)?.patches)
            return ExtractionCache.get(family, hash, force = false)
        }
        val inventory = Json.parseToJsonElement("""[{"name":"Patch","options":[$named]}]""").jsonArray
        for (version in listOf(0, 3, 4)) {
            assertFalse(hasCurrentPatchCompleteness(family, inventory, version, legacy))
            assertTrue(hasCurrentPatchCompleteness(family, inventory, version, modern))
            assertNull(seed(legacy, version))
            if (version == 4) assertNull(seed(modern, version)) else assertNotNull(seed(modern, version))
        }
        assertTrue(hasCurrentPatchCompleteness(family, inventory, 5, legacy))
        assertNull(seed(legacy, 5))
        assertNotNull(seed(legacy, AUDITED_EXPORT_COMPLETENESS))
        assertNotNull(seed(legacy, 3, """{"name":"versionCode","key":"versionCode","title":"Version code"}"""))
    }

    @Test fun replacementAtSameUrlCanRecoverWithinOneRun() = isolated { root ->
        val artifact = File(root, "bundle.rvp").apply { writeText("original") }
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        val input = File(folder, "demo-stable-patches-bundle.json")
        val proof = File(folder, "demo-stable-extraction.json")
        fun refresh(version: String, hash: String): ExtractionRecord {
            input.writeText(
                """{"version":"$version","download_url":"${artifact.toURI()}","provider_digest":"sha256:$hash"}""")
            processBundle(folder, fallback = { _, _ -> null })
            return Json.decodeFromString<ExtractionRecord>(proof.readText())
        }
        val original = sha256(artifact)
        ExtractionCache.put("ReVanced:v22", RuntimeResult(patches, "verified", original, "test:patcher:1"))
        assertEquals("verified", refresh("v1", original).status)

        val replacement = "replacement".encodeToByteArray()
        val hash = sha256(replacement)
        assertEquals("artifact_digest_mismatch", refresh("v2", hash).status)
        artifact.writeBytes(replacement)
        ExtractionCache.put("ReVanced:v22", RuntimeResult(patches, "verified", hash, "test:patcher:1"))
        val repaired = refresh("v2", hash)
        assertEquals("verified", repaired.status)
        assertEquals(hash, repaired.file_hash)
    }

    @Test fun sameUrlWithoutASha256ChecksTheCurrentBytes() = isolated { root ->
        for ((index, digest) in listOf(null, "opaque-revision").withIndex()) {
            val artifact = File(root, "mutable-$index.rvp").apply { writeText("original") }
            val first = sha256(artifact)
            ExtractionCache.put("ReVanced:v22", RuntimeResult(patches, "verified", first, "test:patcher:1"))
            fun extract() = extractWithRuntimes(artifact.toURI(), false, providerDigest = digest)
            val original = extract()
            assertEquals("verified", original.status)
            assertEquals(first, original.hash)

            artifact.writeText("replacement")
            val replacement = extract()
            assertEquals(sha256(artifact), replacement.hash)
            assertNotEquals("verified", replacement.status)
            assertNull(replacement.patches)
        }
    }

    @Test fun checksumOfAReplacementCannotSeedEarlierPatchMetadata() = isolated { root ->
        val list = File(root, "patches.json")
        val content = LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)
        list.writeText(Json.encodeToString(content))
        val original = list.readBytes()
        atomicWriteText(list, original.decodeToString().replace("Cached patch", "Replacement patch"))
        val hash = "a".repeat(64)
        val record = ExtractionRecord("v1", "https://test/patches.rvp", "verified",
            file_hash = hash, runtime = "test:runtime:1", patch_list_hash = sha256(list),
            bundle_type = "ReVanced:v22")
        ExtractionCache.readAndSeed("ReVanced:v22", record, original)
        assertNull(ExtractionCache.get("ReVanced:v22", hash))
    }

    @Test fun corruptStaleAndUnverifiedProofCannotSeedExtraction() = isolated { root ->
        val list = File(root, "list.json")
        val content = LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)
        list.writeText(Json.encodeToString(content))
        val good = ExtractionRecord("v1", URI("https://test/bundle.rvp").toString(), "verified",
            file_hash = "a".repeat(64), runtime = "test:patcher:1", patch_list_hash = sha256(list),
            bundle_type = "ReVanced:v22", runtime_config_hash = runtimeConfigHash())
        for (record in listOf(good.copy(status = "fallback"), good.copy(patch_list_hash = "bad"),
            good.copy(provider_digest = "sha256:" + "b".repeat(64)),
            good.copy(runtime = " "), good.copy(bundle_type = "Morphe:V1"))) {
            ExtractionCache.readAndSeed("ReVanced:v22", record, list.readBytes())
            assertNull(ExtractionCache.get("ReVanced:v22", good.file_hash!!))
        }
        val stale = Json.encodeToString(content.copy(metadata_schema_version = 0)).encodeToByteArray()
        ExtractionCache.readAndSeed("ReVanced:v22", good.copy(patch_list_hash = sha256(stale)), stale)
        assertNull(ExtractionCache.get("ReVanced:v22", good.file_hash!!))

        val malformed = list.readBytes()
        malformed[malformed.indexOf('C'.code.toByte())] = 0xff.toByte()
        val matchingProof = good.copy(patch_list_hash = sha256(malformed))
        assertNull(ExtractionCache.readAndSeed("ReVanced:v22", matchingProof, malformed))
        assertNull(ExtractionCache.get("ReVanced:v22", good.file_hash))
    }

    @Test fun storedSchemaVersionMustBeAJsonInteger() {
        fun payload(schema: String) =
            """{"version":"v1","patches":[],"metadata_schema_version":$schema}""".encodeToByteArray()
        assertNotNull(decodePatchList(payload("3")))
        for (schema in listOf("\"3\"", "3.0", "3e0", "true")) {
            assertNull(decodePatchList(payload(schema)), schema)
        }
    }

    @Test fun rejectsUnpublishableFieldsOutsideTheStoredPatchArray() {
        val valid = """{"version":"v1","patches":[],"extra":1e200}"""
        assertNotNull(decodePatchList(valid.encodeToByteArray()))
        assertNull(decodePatchList(valid.replace("1e200", "1e400").encodeToByteArray()))
    }

    @Test fun verifiedNonemptyMetadataSurvivesAddingAnotherRuntime() = isolated { root ->
        val list = File(root, "list.json")
        val content = LocalPatchesFile("v1", patches, PATCH_METADATA_SCHEMA_VERSION)
        list.writeText(Json.encodeToString(content))
        val record = ExtractionRecord("v1","https://test/bundle.rvp","verified",
            file_hash = "a".repeat(64), runtime = "test:patcher:1", patch_list_hash = sha256(list),
            bundle_type = "ReVanced:v22", runtime_config_hash = "previous-config")
        ExtractionCache.readAndSeed("ReVanced:v22", record, list.readBytes())
        assertNotNull(ExtractionCache.get("ReVanced:v22",record.file_hash!!))
    }

    @Test fun memoryCacheEvictionPreservesRecentResultsAndRejectsOversizedEntries() {
        val cache = RuntimeResultCache(maxEntries = 2, maxBytes = 1024)
        val result = RuntimeResult(patches, "verified", "hash", "runtime")
        cache["one"] = result
        cache["two"] = result
        assertEquals(result, cache["one"])
        cache["three"] = result
        assertNull(cache["two"])
        assertEquals(result, cache["one"])
        val huge = JsonArray(listOf(JsonPrimitive("x".repeat(2000))))
        cache["huge"] = result.copy(patches = huge)
        assertNull(cache["huge"])
        assertEquals(result, cache["one"])
        cache["one"] = result.copy(patches = huge)
        assertNull(cache["one"])
        assertEquals(result, cache["three"])
    }

    @Test fun lateCheckpointCannotReplaceAnAuditCompletedDuringWeighing() = isolated {
        val family = "Morphe:V1"
        val hash = "a".repeat(64)
        val audited = RuntimeResult(patches, "verified", hash, "runtime", completenessVersion = AUDITED_EXPORT_COMPLETENESS)
        val attempts = object : AbstractList<RuntimeAttempt>() {
            override val size: Int get() {
                ExtractionCache.put(family, audited)
                return 0
            }
            override fun get(index: Int): RuntimeAttempt = error("Empty list")
        }
        ExtractionCache.put(family, audited.copy(completenessVersion = 0, attempts = attempts))
        assertSame(audited, ExtractionCache.get(family, hash, force = false))
    }

    @Test fun memoryCacheWeighsResultsOutsideTheMonitor() {
        val cache = RuntimeResultCache()
        val attempts = object : AbstractList<RuntimeAttempt>() {
            override val size: Int get() {
                assertFalse(Thread.holdsLock(cache))
                return 0
            }
            override fun get(index: Int): RuntimeAttempt = error("Empty list")
        }
        val result = RuntimeResult(patches, "verified", attempts = attempts)
        cache["one"] = result
        assertSame(result, cache["one"])
    }

    @Test fun identicalArtifactsShareOneConcurrentExtraction() = isolated {
        val workers = Executors.newFixedThreadPool(4)
        val attempts = AtomicInteger()
        try {
            val futures = (1..20).map {
                workers.submit(java.util.concurrent.Callable {
                    ExtractionCache.withArtifact("ReVanced:v22", "hash") {
                        ExtractionCache.get("ReVanced:v22", "hash") ?: run {
                            attempts.incrementAndGet()
                            Thread.sleep(10)
                            RuntimeResult(patches, "verified", "hash", "runtime").also {
                                ExtractionCache.put("ReVanced:v22", it)
                            }
                        }
                    }
                })
            }
            assertTrue(futures.all { it.get().status == "verified" })
            assertEquals(1, attempts.get())
        } finally { workers.shutdownNow() }
    }
}
