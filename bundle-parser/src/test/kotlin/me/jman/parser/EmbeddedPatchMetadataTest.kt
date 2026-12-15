package me.jman.parser

import java.io.File
import java.util.jar.JarEntry
import java.util.jar.JarOutputStream
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.json.*
import kotlin.io.path.createTempDirectory
import kotlin.test.*

class EmbeddedPatchMetadataTest {
    private val payload = """
        {"version":"1.0.1","patches":[{"name":"Camera Looks","compatiblePackages":[
          {"name":"Pixel Camera","packageName":"com.google.android.GoogleCamera",
           "targets":[{"version":"11.0"}]}]}]}
    """.trimIndent()

    private fun archive(file: File, content: String = payload) {
        JarOutputStream(file.outputStream()).use {
            it.putNextEntry(JarEntry("classes.dex"))
            it.write("fixture".toByteArray())
            it.closeEntry()
            it.putNextEntry(JarEntry("patches-list.json"))
            it.write(content.toByteArray())
            it.closeEntry()
        }
    }

    @Test fun unsupportedArchiveKeepsEmbeddedMetadataWithoutVerifyingIt() {
        val root = createTempDirectory("embedded-metadata-").toFile()
        try {
            val artifact = File(root, "pixel.mpp").also { archive(it) }
            val result = extractWithRuntimes(artifact.toURI(), false, "Morphe:V1")
            assertEquals("incomplete_patch_inventory", result.status)
            assertNull(result.patches)
            val metadata = result.embeddedMetadata
            assertEquals("1.0.1", metadata.single().version)
            val patches = assertNotNull(embeddedFallbackPatches(metadata, "v1.0.1"))
            val compatibility = patches.single().jsonObject.getValue("compatiblePackages").jsonObject
            assertEquals(JsonArray(listOf(JsonPrimitive("11.0"))), compatibility["com.google.android.GoogleCamera"])
            assertFalse("Pixel Camera" in compatibility)
            assertNull(embeddedFallbackPatches(metadata, "1.0.0"))
        } finally { root.deleteRecursively() }
    }

    @Test fun fallbackPublicationRetainsFailureStatusAndRejectsDigestMismatch() {
        val root = createTempDirectory("embedded-publication-").toFile()
        try {
            val artifact = File(root, "pixel.mpp").also { archive(it) }
            for (mismatch in listOf(false, true)) {
                val folder = File(root, if (mismatch) "bad-patch-bundles" else "demo-patch-bundles").apply { mkdir() }
                val alias = folder.name.removeSuffix("-patch-bundles")
                val digest = if (mismatch) ",\"provider_digest\":\"sha256:${"b".repeat(64)}\"" else ""
                File(folder, "$alias-latest-patches-bundle.json").writeText(
                    """{"version":"v1.0.1","download_url":"${artifact.toURI()}","bundle_type":"Morphe:V1"$digest}"""
                )
                var fallbacks = 0
                processBundle(folder, fallback = { _, _ -> fallbacks++; null })
                val record = Json.decodeFromString<ExtractionRecord>(
                    File(folder, "$alias-latest-extraction.json").readText())
                assertNull(record.patch_list_hash)
                val output = File(folder, "$alias-latest-patches-list.json")
                if (mismatch) {
                    assertEquals("artifact_digest_mismatch", record.status)
                    assertNull(record.fallback_patch_count)
                    assertFalse(output.exists())
                    assertEquals(1, fallbacks)
                } else {
                    assertEquals("incomplete_patch_inventory", record.status)
                    assertEquals(1, record.fallback_patch_count)
                    assertEquals(0, fallbacks)
                    val list = Json.decodeFromString<LocalPatchesFile>(output.readText())
                    assertEquals("v1.0.1", list.version)
                    assertEquals(1, list.patches.size)
                }
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun obsoleteEmptyJvmProofAllowsEmbeddedRecoveryWithoutVerification() {
        val root = createTempDirectory("embedded-empty-proof-").toFile()
        try {
            val artifact = File(root, "pixel.mpp").also { archive(it) }
            val folder = File(root, "demo-patch-bundles").apply { mkdir() }
            val uri = artifact.toURI()
            File(folder, "demo-latest-patches-bundle.json").writeText(
                """{"version":"v1.0.1","download_url":"$uri","bundle_type":"Morphe:V1"}""")
            val list = File(folder, "demo-latest-patches-list.json")
            val proof = File(folder, "demo-latest-extraction.json")
            list.writeText("""{"version":"v1.0.1","metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION,"patches":[]}""")
            recordExtraction(proof, "v1.0.1", uri, RuntimeResult(JsonArray(emptyList()), "verified",
                sha256(artifact), "test:patcher:1", completenessVersion = 1),
                family = "Morphe:V1", publishedList = list.readBytes())
            processBundle(folder, fallback = { _, _ -> fail("Embedded metadata should take priority") })
            val record = assertNotNull(readExtractionRecord(proof))
            assertEquals("incomplete_patch_inventory", record.status)
            assertNull(record.patch_list_hash)
            assertEquals(1, record.fallback_patch_count)
            assertEquals(sha256(artifact), record.retained_audit_file_hash)
            assertEquals(sha256(list), record.retained_audit_list_hash)
            val recovered = assertNotNull(decodePatchList(list.readBytes())).patches.single()
            assertEquals(JsonPrimitive("Camera Looks"), recovered.jsonObject["name"])
        } finally { root.deleteRecursively() }
    }

    @Test fun onlyObsoleteEmptyProofsAllowTaggedRecoveryAfterAHashlessRetry() {
        val root = createTempDirectory("tagged-empty-proof-").toFile()
        try {
            val folder = File(root, "demo-patch-bundles").apply { mkdir() }
            val uri = File(root, "demo.rvp").toURI()
            File(folder, "demo-latest-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"$uri"}""")
            val list = File(folder, "demo-latest-patches-list.json")
            val proof = File(folder, "demo-latest-extraction.json")
            val tagged = Json.parseToJsonElement("""[{"name":"Tagged"}]""").jsonArray
            val hash = "d".repeat(64)
            for (version in listOf(0, 1, 2, 5)) {
                list.writeText("""{"version":"v1","metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION,"patches":[]}""")
                recordExtraction(proof, "v1", uri, RuntimeResult(JsonArray(emptyList()), "verified",
                    hash, "test:patcher:1", completenessVersion = version),
                    family = "ReVanced:v22", publishedList = list.readBytes())
                processBundle(folder, extract = { _, _ -> RuntimeResult(null, "artifact_download_timeout") },
                    fallback = { _, _ -> null })
                assertTrue(assertNotNull(decodePatchList(list.readBytes())).patches.isEmpty())
                var requests = 0
                processBundle(folder, extract = { _, _ -> RuntimeResult(null, "runtime_parsing_failure", hash) },
                    fallback = { _, _ -> requests++; tagged })
                val record = assertNotNull(readExtractionRecord(proof))
                assertNull(record.patch_list_hash)
                val obsolete = version < 2
                assertEquals(if (obsolete) 1 else 0, requests, "completeness $version")
                assertEquals(if (obsolete) tagged else JsonArray(emptyList()), decodePatchList(list.readBytes())?.patches)
                assertEquals(if (obsolete) 1 else null, record.fallback_patch_count)
            }
        } finally {
            ExtractionCache.clear()
            root.deleteRecursively()
        }
    }

    @Test fun unsupportedReplacementAtTheSameUrlRetiresTheEmbeddedList() {
        val root = createTempDirectory("embedded-replacement-").toFile()
        try {
            val artifact = File(root, "demo.mpp").also { archive(it) }
            val folder = File(root, "demo-patch-bundles").apply { mkdir() }
            File(folder, "demo-latest-patches-bundle.json").writeText(
                """{"version":"v1.0.1","download_url":"${artifact.toURI()}"}""")
            val list = File(folder, "demo-latest-patches-list.json")
            fun refresh(): ExtractionRecord {
                processBundle(folder, fallback = { _, _ -> null })
                return assertNotNull(readExtractionRecord(File(folder, "demo-latest-extraction.json")))
            }
            val first = refresh()
            val listHash = sha256(list)
            assertEquals(first, refresh())
            JarOutputStream(artifact.outputStream()).use { }
            val replacement = refresh()
            assertFalse(list.exists(), "Embedded metadata belongs to the previous archive")
            assertEquals(first.file_hash, first.retained_audit_file_hash)
            assertEquals(listHash, first.retained_audit_list_hash)
            assertNull(first.patch_list_hash)
            assertEquals(sha256(artifact), replacement.file_hash)
            assertNull(replacement.retained_audit_file_hash)
            assertNull(replacement.retained_audit_list_hash)
        } finally { root.deleteRecursively() }
    }

    @Test fun embeddedFallbackUsesTheFirstUsableListForTheRequestedVersion() {
        val root = createTempDirectory("embedded-siblings-").toFile()
        try {
            val artifact = File(root, "bundle.mpp")
            val invalidUtf8 = """[{"name":"X"}]""".encodeToByteArray()
            invalidUtf8[invalidUtf8.indexOf('X'.code.toByte())] = 0xff.toByte()
            val current = """{"version":"v2","patches":[{"name":"Current patch"}]}"""
            for ((preferred, names) in listOf(
                payload.encodeToByteArray() to listOf("Current patch"),
                invalidUtf8 to listOf("Current patch"),
                """{"version":"v2","patches":[]}""".encodeToByteArray() to emptyList(),
            )) {
                JarOutputStream(artifact.outputStream()).use { jar ->
                    for ((name, bytes) in listOf("patches-list.json" to preferred,
                            "patches.json" to current.encodeToByteArray())) {
                        jar.putNextEntry(JarEntry(name))
                        jar.write(bytes)
                        jar.closeEntry()
                    }
                }
                val patches = assertNotNull(embeddedFallbackPatches(embeddedPatchMetadata(artifact), "v2"))
                assertEquals(names, patches.map { it.jsonObject.getValue("name").jsonPrimitive.content })
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun embeddedListSurvivesAnAbsentCompatibleRuntime() {
        val root = createTempDirectory("embedded-no-runtime-").toFile()
        val property = "catalog.runtime.config"
        val previous = System.getProperty(property)
        try {
            val config = File(root, "config.json").apply { writeText("""{"worker":{},"runtimes":[]}""") }
            System.setProperty(property, config.absolutePath)
            val artifact = File(root, "bundle.mpp")
            JarOutputStream(artifact.outputStream()).use { jar ->
                jar.putNextEntry(JarEntry("fixture/BundleMarker.class"))
                jar.write(fixtureJvmClass())
                jar.closeEntry()
                jar.putNextEntry(JarEntry("patches-list.json"))
                jar.write(payload.encodeToByteArray())
                jar.closeEntry()
            }
            val result = extractWithRuntimes(artifact.toURI(), false, "Morphe:V1")
            assertEquals("missing_compatible_runtime", result.status)
            assertNull(result.patches)
            assertEquals(1, embeddedFallbackPatches(result.embeddedMetadata, "v1.0.1")?.size)
        } finally {
            if (previous == null) System.clearProperty(property) else System.setProperty(property, previous)
            root.deleteRecursively()
        }
    }

    @Test fun malformedAndOversizedEmbeddedListsDoNotStopExtraction() {
        val root = createTempDirectory("embedded-invalid-").toFile()
        try {
            for (content in listOf("{", "[\"invalid\"]", " ".repeat(1024 * 1024 + 1),
                    """{"version":{},"patches":[]}""")) {
                val artifact = File(root, "pixel.mpp").also { archive(it, content) }
                assertTrue(embeddedPatchMetadata(artifact).isEmpty())
            }
            val artifact = File(root, "array.mpp").also { archive(it, """[{"name":"Patch"}]""") }
            assertEquals(1, embeddedFallbackPatches(embeddedPatchMetadata(artifact), "v1")?.size)
        } finally { root.deleteRecursively() }
    }

    @Test fun productionPixelCameraArchiveRecoversNamesAndPackageIds() {
        val directory = System.getenv("CATALOG_EMBEDDED_METADATA_AUDIT") ?: return
        val metadata = embeddedPatchMetadata(File(directory, "pixel101.mpp"))
        val patches = assertNotNull(embeddedFallbackPatches(metadata, "1.0.1"))
        assertTrue(patches.isNotEmpty())
        assertTrue(patches.all {
            "com.google.android.GoogleCamera" in it.jsonObject.getValue("compatiblePackages").jsonObject
        })
    }

    @Test fun currentReseamInspectionMapsItsEntireNativeInventory() {
        val path = System.getenv("CATALOG_RESEAM_026_AUDIT") ?: return
        val payload = File(path).readText()
        val original = Json.parseToJsonElement(payload).jsonObject.getValue("patches").jsonArray
        val result = parseReseamInspection(payload, "hash", "app.reseam:reseam:0.26.0")
        assertEquals("verified", result.status)
        assertEquals(256, original.size)
        assertEquals(original.size, result.patches?.size)
        assertEquals(original.map { it.jsonObject["name"] }, result.patches!!.map { it.jsonObject["name"] })
    }
}
