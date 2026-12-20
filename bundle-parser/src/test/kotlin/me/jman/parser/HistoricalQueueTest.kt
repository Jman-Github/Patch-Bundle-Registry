package me.jman.parser

import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlin.test.Test
import kotlin.io.path.createTempDirectory
import java.io.File
import kotlin.test.assertEquals

class HistoricalQueueTest {
    private val directory = createTempDirectory("historical-queue-").toFile()

    private fun entry(name: String, attempted: String?, fingerprint: String?, verified: Boolean = false): File {
        val folder = File(directory, "$name-patch-bundles").apply { mkdirs() }
        File(folder, "$name-stable-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"https://example.test/bundle.rvp"}""")
        val patches = File(folder, "$name-stable-patches-list.json").apply {
            writeText("""{"version":"v1","patches":[{"name":"Patch"}],"metadata_schema_version":${PATCH_METADATA_SCHEMA_VERSION}}""")
        }
        val record = ExtractionRecord("v1", "https://example.test/bundle.rvp",
            if (verified) "verified" else "failed", "a".repeat(64), if (verified) "test:runtime:1" else null,
            if (verified) sha256(patches) else null, attempted, fingerprint,
            bundle_type = if (verified) "ReVanced:v22" else null)
        File(folder, "$name-stable-extraction.json").writeText(Json.encodeToString(record))
        return folder
    }

    @Test fun onlyMatchingTerminalFailuresReadTheFingerprint() {
        val record = ExtractionRecord("v1", "url", "failed", "a".repeat(64), terminal = true,
            bundle_type = "Morphe:V1", failure_fingerprint = "current")
        var reads = 0
        fun paused(candidate: ExtractionRecord, digest: String? = null) =
            pausedFailure(candidate, "v1", "url", "Morphe:V1", digest) { reads++; "current" }
        kotlin.test.assertFalse(paused(record.copy(terminal = false)))
        kotlin.test.assertFalse(paused(record.copy(status = "verified")))
        kotlin.test.assertFalse(paused(record.copy(version = "v2")))
        kotlin.test.assertFalse(paused(record, "b".repeat(64)))
        assertEquals(0, reads)
        kotlin.test.assertTrue(paused(record))
        kotlin.test.assertFalse(paused(record.copy(failure_fingerprint = "old")))
        assertEquals(2, reads)
    }

    @Test fun `malformed metadata does not stop the historical queue`() {
        val malformed = entry("malformed", null, null)
        File(malformed, "malformed-stable-patches-bundle.json").writeText("""{"patches":[],"bundle_type":{},"provider_digest":{}}""")
        val next = entry("next", null, null)
        val input = File(malformed, "malformed-stable-patches-bundle.json")
        val repaired = """{"version":"v1","download_url":"https://example.test/bundle.rvp"}"""
        assertEquals(listOf(next), historicalCandidates(directory, 1, "runtime"))
        for (badUrl in listOf("bad path.rvp", "relative.rvp", "https:///missing-host.rvp")) {
            input.writeText(repaired.replace("https://example.test/bundle.rvp", badUrl))
            assertEquals(listOf(next), historicalCandidates(directory, 1, "runtime"), badUrl)
        }
        input.writeText(repaired)
        assertEquals(listOf(malformed), historicalCandidates(directory, 1, "runtime"))
        directory.deleteRecursively()
    }

    @Test fun `invalid variant cannot promote another retry in its folder`() {
        try {
            val later = entry("later", "2026-02-01", "runtime")
            File(later, "bad-stable-patches-bundle.json").writeText("{}")
            val earlier = entry("earlier", "2026-01-01", "runtime")
            assertEquals(listOf(earlier), historicalCandidates(directory, 1, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `verified inputs use the same version and family as extraction`() {
        try {
            for ((name, url, family) in listOf(
                Triple("fragment", "https://example.test/bundle.mpp#release", "Morphe:V1"),
                Triple("legacy", "https://example.test/bundle.jar", "ReVanced:v21")
            )) {
                val folder = entry(name, null, null, verified = true)
                val metadata = if (name == "legacy")
                    """{"version":"upstream-tag","patches":{"version":"v1","url":"$url"}}"""
                else """{"version":"v1","download_url":"$url"}"""
                File(folder, "$name-stable-patches-bundle.json").writeText(metadata)
                val proof = File(folder, "$name-stable-extraction.json")
                val record = Json.decodeFromString<ExtractionRecord>(proof.readText())
                proof.writeText(Json.encodeToString(record.copy(download_url = url, bundle_type = family)))
            }
            assertEquals(emptyList(), historicalCandidates(directory, 2, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `disabled history does not consume the extraction batch`() {
        val disabled = entry("disabled", null, null)
        val enabled = entry("enabled", null, null)
        assertEquals(listOf(enabled), historicalCandidates(directory, 1, "runtime", setOf(disabled.name)))
        directory.deleteRecursively()
    }

    @Test fun `current extraction skips only the excluded input in a shared folder`() {
        val folder = File(directory, "bundles/demo-patch-bundles").apply { mkdirs() }
        try {
            for (channel in listOf("latest", "stable")) {
                File(folder, "demo-$channel-patches-bundle.json").writeText(
                    """{"version":"v1","download_url":"https://example.test/$channel.rvp"}""")
            }
            File(folder, "demo-stable-patches-bundle.json").copyTo(File(folder, "demo-stable.json"))
            val proof = File(folder, "demo-stable-extraction.json").apply { writeText("original") }
            val attempts = mutableListOf<String>()
            processBundle(folder, disabledInputs = setOf("bundles/${folder.name}/demo-stable-patches-bundle.json"),
                extract = { uri, _ ->
                    attempts.add(uri.path)
                    RuntimeResult(null, "download_failure")
                }, fallback = { _, _ -> null })
            assertEquals(listOf("/latest.rvp"), attempts)
            assertEquals("original", proof.readText())
        } finally { directory.deleteRecursively() }
    }

    @Test fun `canonical channel input owns its output when a legacy copy remains`() {
        val folder = File(directory, "bundles/demo-patch-bundles").apply { mkdirs() }
        try {
            for ((name, version) in listOf("demo-stable-patches-bundle" to "current",
                    "demo-stable" to "old", "demo-dev" to "dev")) {
                File(folder, "$name.json").writeText(
                    """{"version":"$version","download_url":"https://example.test/$version.rvp"}""")
            }
            val attempts = mutableListOf<String>()
            val patches = Json.parseToJsonElement("""[{"name":"Patch"}]""").jsonArray
            processBundle(folder, extract = { uri, _ ->
                attempts.add(uri.path)
                RuntimeResult(patches, "verified", "a".repeat(64), "test:runtime:1")
            }, fallback = { _, _ -> null })
            assertEquals(listOf("/current.rvp", "/dev.rvp"), attempts.sorted())
            val output = File(folder, "demo-stable-patches-list.json")
            assertEquals("current", Json.decodeFromString<LocalPatchesFile>(output.readText()).version)
            val record = File(folder, "demo-stable-extraction.json")
            assertEquals("current", Json.decodeFromString<ExtractionRecord>(record.readText()).version)
        } finally { directory.deleteRecursively() }
    }

    @Test fun `only the preferred legacy channel input is extracted`() {
        val folder = File(directory, "bundles/demo-patch-bundles").apply { mkdirs() }
        try {
            val names = listOf("demo-stable", "demo-stable-patches", "demo-stable-bundle")
            val inputs = names.map { name ->
                File(folder, "$name.json").apply {
                    writeText("""{"version":"$name","download_url":"https://example.test/$name.rvp"}""")
                }
            }
            for ((index, input) in inputs.withIndex()) {
                val attempts = mutableListOf<String>()
                processBundle(folder, extract = { uri, _ ->
                    attempts.add(uri.path)
                    RuntimeResult(null, "download_failure")
                }, fallback = { _, _ -> null })
                assertEquals(listOf("/${names[index]}.rvp"), attempts)
                input.delete()
            }
        } finally { directory.deleteRecursively() }
    }

    @Test fun `retry order compares instants across offsets and fractional seconds`() {
        try {
            val first = entry("date", "2026-03-01", "runtime")
            val second = entry("offset", "2026-03-02T01:00:00+02:00", "runtime")
            val third = entry("whole-second", "2026-03-01T23:30:00Z", "runtime")
            entry("fraction", "2026-03-01T23:30:00.001Z", "runtime")
            assertEquals(listOf(first, second, third), historicalCandidates(directory, 3, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `malformed proof fields cannot finish or pause historical work`() {
        try {
            val folder = entry("invalid", null, "runtime", verified = true)
            val proof = File(folder, "invalid-stable-extraction.json")
            val valid = Json.decodeFromString<ExtractionRecord>(proof.readText())
            val verified = Json.encodeToString(valid.copy(completeness_version = 2))
            val terminal = Json.encodeToString(valid.copy(status = "failed", terminal = true))
            for (malformed in listOf(
                verified.replace("\"completeness_version\":2", "\"completeness_version\":\"2\""),
                terminal.replace("\"terminal\":true", "\"terminal\":\"true\""),
                verified.dropLast(1) + ""","reseam_bundle":{"value":1e400}}"""
            )) {
                proof.writeText(malformed)
                assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            }
        } finally { directory.deleteRecursively() }
    }

    @Test fun `history retries a checksummed list containing invalid UTF-8`() {
        try {
            val folder = entry("invalid", null, null, verified = true)
            val list = File(folder, "invalid-stable-patches-list.json")
            val data = list.readBytes()
            data[data.indexOf('P'.code.toByte())] = 0xff.toByte()
            list.writeBytes(data)
            val proof = File(folder, "invalid-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(proof.readText())
            proof.writeText(Json.encodeToString(record.copy(patch_list_hash = sha256(data))))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `history retries verified options that the catalog cannot publish`() {
        try {
            val folder = entry("invalid", null, null, verified = true)
            val list = File(folder, "invalid-stable-patches-list.json")
            val proof = File(folder, "invalid-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(proof.readText())
            val original = list.readText()
            for (option in listOf("1e400", """"\ud800"""")) {
                list.writeText(original.replace(""""name":"Patch"""", """"options":[$option]"""))
                proof.writeText(Json.encodeToString(record.copy(patch_list_hash = sha256(list))))
                assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"), option)
            }
        } finally { directory.deleteRecursively() }
    }

    @Test fun `bounded history queue skips verified work and rotates failures`() {
        val old = entry("old", "2026-01-01", "runtime")
        entry("new", "2026-02-01", "runtime")
        entry("verified", null, null, true)
        assertEquals(listOf(old), historicalCandidates(directory, 1, "runtime"))
        val changed = entry("changed", "2026-03-01", "previous-runtime")
        assertEquals(listOf(changed, old), historicalCandidates(directory, 2, "runtime"))
        directory.deleteRecursively()
    }
    @Test fun `forced retries retain deferred proof and inspect every variant in a folder`() {
        try {
            val shared = entry("shared", "2026-01-01", null, verified = true)
            val deferred = entry("deferred", "2026-02-01", null, verified = true)
            val input = File(shared, "shared-stable-patches-bundle.json")
            input.copyTo(File(shared, "other-stable-patches-bundle.json"))
            File(shared, "shared-stable-patches-list.json")
                .copyTo(File(shared, "other-stable-patches-list.json"))
            fun request(folder: File, stem: String, source: String = stem): File {
                val proof = File(folder, "$stem-extraction.json")
                val previous = Json.decodeFromString<ExtractionRecord>(File(folder, "$source-extraction.json").readText())
                proof.writeText(Json.encodeToString(previous.copy(force_pending = true)))
                return proof
            }
            val pending = request(shared, "other-stable", "shared-stable")
            val later = request(deferred, "deferred-stable")
            val before = later.readText()
            val work = historicalWork(directory, 1, "runtime", setOf("bundles/${shared.name}"))
            assertEquals(listOf(shared), work.historical.keys.toList())
            assertEquals(1, work.deferred)
            assertEquals(before, later.readText())
            assertEquals(listOf(deferred), historicalCandidates(directory, 1, "runtime", setOf("history/${shared.name}")))
            assertEquals(true, Json.decodeFromString<ExtractionRecord>(pending.readText()).force_pending)
            val verified = File(shared, "shared-stable-extraction.json")
            val originalProof = verified.readText()
            var attempts = 0
            val (selectedFolder, inputs) = work.historical.entries.single()
            processBundle(selectedFolder, selectedInputs = inputs, extract = { _, _ ->
                attempts++
                RuntimeResult(null, "download_failure")
            }, fallback = { _, _ -> null })
            assertEquals(originalProof, verified.readText())
            assertEquals(1, attempts)
            assertEquals("download_failure", Json.decodeFromString<ExtractionRecord>(pending.readText()).status)
        } finally { directory.deleteRecursively() }
    }

    @Test fun `changed provider digest requeues verified historical metadata`() {
        val folder = entry("changed", null, null, true)
        val input = File(folder, "changed-stable-patches-bundle.json")
        val recordFile = File(folder, "changed-stable-extraction.json")
        val original = Json.decodeFromString<ExtractionRecord>(recordFile.readText())
        recordFile.writeText(Json.encodeToString(original.copy(file_hash = "a".repeat(64))))
        input.writeText("""{"version":"v1","download_url":"https://example.test/bundle.rvp",
            "provider_digest":"SHA256:${"A".repeat(64)}"}""")
        assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
        input.writeText("""{"version":"v1","download_url":"https://example.test/bundle.rvp",
            "provider_digest":"sha256:${"b".repeat(64)}"}""")
        assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
        directory.deleteRecursively()
    }

    @Test fun `verified history missing a runtime or with the wrong family is requeued`() {
        val folder = entry("stale", null, null, true)
        try {
            val recordFile = File(folder, "stale-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(recordFile.readText())
            assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
            recordFile.writeText(Json.encodeToString(record.copy(runtime = null)))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            recordFile.writeText(Json.encodeToString(record.copy(runtime = " ")))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            recordFile.writeText(Json.encodeToString(record.copy(bundle_type = "Morphe:V1")))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            recordFile.writeText(Json.encodeToString(record.copy(file_hash = "invalid")))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            val impossible = record.copy(runtime = null, terminal = true, failure_fingerprint = "runtime")
            recordFile.writeText(Json.encodeToString(impossible))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            kotlin.test.assertFalse(pausedFailure(impossible, record.version, record.download_url,
                "ReVanced:v22", null) { "runtime" })
            recordFile.writeText(Json.encodeToString(record))
            assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `superseded history folders do not consume the extraction batch`() {
        entry("obsolete", null, null)
        val active = entry("selected", null, null)
        File(directory, "sources.json").writeText(
            """{"selected":{"cache_path":"internal/cache/history/${active.name}/selected-stable-patches-bundle.json"}}""")
        assertEquals(listOf(active), historicalCandidates(directory, 1, "runtime"))
        directory.deleteRecursively()
    }

    @Test fun `terminal rejections pause until artifact family identity or runtime changes`() {
        val folder = entry("rejected", "2026-01-01", "runtime")
        try {
            val recordFile = File(folder, "rejected-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(recordFile.readText()).copy(
                status = "runtime_parsing_failure", terminal = true,
                bundle_type = "ReVanced:v22", file_hash = "a".repeat(64))
            recordFile.writeText(Json.encodeToString(record))
            assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "new-runtime"))
            recordFile.writeText(Json.encodeToString(record.copy(file_hash = "incomplete")))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            recordFile.writeText(Json.encodeToString(record))
            val raw = File(folder, "rejected-stable-patches-bundle.json")
            for (changed in listOf(
                """"provider_digest":"sha256:${"b".repeat(64)}",""",
                """"bundle_type":"Morphe:V1",""",
            )) {
                raw.writeText("""{$changed"version":"v1","download_url":"https://example.test/bundle.rvp"}""")
                assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            }
            for ((version, url) in listOf("v2" to record.download_url, "v1" to "https://example.test/new.rvp")) {
                raw.writeText("""{"version":"$version","download_url":"$url"}""")
                assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            }
        } finally { directory.deleteRecursively() }
    }

    @Test fun `verified checkpoints with stale options are queued only once`() {
        try {
            val folder = entry("options", null, null, true)
            val patches = File(folder, "options-stable-patches-list.json")
            patches.writeText("""{"version":"v1","patches":[{"name":"Patch","options":[{"name":""}]}],"metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION}""")
            val marker = File(folder, "options-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(marker.readText()).copy(patch_list_hash = sha256(patches))
            marker.writeText(Json.encodeToString(record.copy(completeness_version = 4)))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            marker.writeText(Json.encodeToString(record.copy(completeness_version = 5)))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            marker.writeText(Json.encodeToString(record.copy(completeness_version = AUDITED_EXPORT_COMPLETENESS)))
            assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `history distinguishes patcher 21 aliases from native patcher 22 names`() {
        try {
            val folder = entry("named", null, null, true)
            val patches = File(folder, "named-stable-patches-list.json")
            patches.writeText("""{"version":"v1","patches":[{"name":"Patch","options":[{"name":"appIcon"}]}],
                "metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION}""")
            val marker = File(folder, "named-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(marker.readText()).copy(patch_list_hash = sha256(patches))
            fun candidates(runtime: String, version: Int): List<File> {
                marker.writeText(Json.encodeToString(record.copy(runtime = runtime, completeness_version = version)))
                return historicalCandidates(directory, 1, "runtime")
            }
            val legacy = "app.revanced:revanced-patcher:21.1.0-dev.5"
            assertEquals(listOf(folder), candidates(legacy, 4))
            assertEquals(listOf(folder), candidates(legacy, 5))
            assertEquals(emptyList(), candidates(legacy, AUDITED_EXPORT_COMPLETENESS))
            val modern = "app.revanced:patcher-jvm:22.1.0-dev.1"
            assertEquals(listOf(folder), candidates(legacy, 3))
            assertEquals(emptyList(), candidates(modern, 3))
            assertEquals(listOf(folder), candidates(modern, 4))
            assertEquals(listOf(folder), candidates(modern, 5))
            assertEquals(emptyList(), candidates(modern, AUDITED_EXPORT_COMPLETENESS))
        } finally { directory.deleteRecursively() }
    }

    @Test fun `old Morphe and legacy compatibility metadata is refreshed once`() {
        for (family in listOf("Morphe:V1", "ReVanced:v21", "ReVanced:v22")) {
            val folder = entry("schema", null, null, true)
            val input = File(folder, "schema-stable-patches-bundle.json")
            input.writeText("""{"version":"v1","download_url":"https://example.test/bundle.rvp","bundle_type":"$family"}""")
            val patches = File(folder, "schema-stable-patches-list.json")
            patches.writeText("""{"version":"v1","patches":[],"metadata_schema_version":2}""")
            val oldMarker = File(folder, "schema-stable-extraction.json")
            val oldRecord = Json.decodeFromString<ExtractionRecord>(oldMarker.readText())
            oldMarker.writeText(Json.encodeToString(oldRecord.copy(
                bundle_type = family, patch_list_hash = sha256(patches))))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            patches.writeText("""{"version":"v1","patches":[],"metadata_schema_version":${PATCH_METADATA_SCHEMA_VERSION}}""")
            val marker = File(folder, "schema-stable-extraction.json")
            val record = Json.decodeFromString<ExtractionRecord>(marker.readText())
            marker.writeText(Json.encodeToString(record.copy(patch_list_hash = sha256(patches), completeness_version = 1)))
            assertEquals(listOf(folder), historicalCandidates(directory, 1, "runtime"))
            marker.writeText(Json.encodeToString(record.copy(patch_list_hash = sha256(patches), completeness_version = 2)))
            assertEquals(emptyList(), historicalCandidates(directory, 1, "runtime"))
            folder.deleteRecursively()
        }
        directory.deleteRecursively()
    }

    @Test fun `latest history runs outside the ordinary batch and keeps verification policies`() {
        val first = entry("latest-stable", "2026-03-01", "runtime")
        val second = entry("latest-dev", "2026-03-01", "runtime")
        val older = entry("ordinary", null, null)
        val verified = entry("verified-latest", null, null, true)
        val disabled = entry("disabled-latest", null, null)
        val firstInput = first.listFiles()!!.single { it.name.endsWith("-patches-bundle.json") }
        firstInput.copyTo(File(first, "z-older-stable-patches-bundle.json"))
        firstInput.copyTo(File(first, "obsolete-stable-patches-bundle.json"))
        val folders = listOf(first, second, older, verified, disabled)
        val registry = kotlinx.serialization.json.buildJsonObject {
            for (folder in folders) put(folder.name, kotlinx.serialization.json.buildJsonObject {
                put("cache_path", kotlinx.serialization.json.JsonPrimitive(
                    "internal/cache/history/${folder.name}/${folder.name.removeSuffix("-patch-bundles")}-stable-patches-bundle.json"))
                put("is_latest", kotlinx.serialization.json.JsonPrimitive(folder != older))
            })
            put("older-shared-variant", kotlinx.serialization.json.buildJsonObject {
                put("cache_path", kotlinx.serialization.json.JsonPrimitive(
                    "internal/cache/history/${first.name}/z-older-stable-patches-bundle.json"))
                put("is_latest", kotlinx.serialization.json.JsonPrimitive(false))
            })
        }
        File(directory, "sources.json").writeText(registry.toString())
        val work = historicalWork(directory, 1, "runtime", setOf(disabled.name))
        assertEquals(setOf(first, second), work.latest.keys)
        assertEquals(listOf(firstInput), work.latest.getValue(first))
        assertEquals(listOf(older), work.historical.keys.toList())
        assertEquals(1, work.deferred)
        val blocked = "history/${first.name}/z-older-stable-patches-bundle.json"
        val filtered = historicalWork(directory, 2, "runtime", setOf(disabled.name, blocked))
        assertEquals(listOf(firstInput), filtered.latest[first])
        assertEquals(setOf(older), filtered.historical.keys)
        val larger = historicalWork(directory, 2, "runtime", setOf(disabled.name))
        assertEquals(listOf(File(first, "z-older-stable-patches-bundle.json")), larger.historical[first])
        directory.deleteRecursively()
    }

    @Test fun `larger history batches preserve deferred work and skip completed entries on resume`() {
        try {
            val first = entry("first", null, null)
            val second = entry("second", null, null)
            val third = entry("third", null, null)
            val initial = historicalWork(directory, 1, "runtime")
            assertEquals(listOf(first), initial.historical.keys.toList())
            assertEquals(2, initial.deferred)
            entry("first", null, null, verified = true)
            val resumed = historicalWork(directory, DEFAULT_HISTORICAL_BATCH_SIZE, "runtime")
            assertEquals(listOf(second, third), resumed.historical.keys.toList())
            assertEquals(0, resumed.deferred)
        } finally { directory.deleteRecursively() }
    }

    @Test fun `backfill accepts a full history batch and rejects invalid limits`() {
        try {
            assertEquals(emptyList(), historicalCandidates(directory, 10000, "runtime"))
            for (limit in listOf(0, -1, 10001)) {
                kotlin.test.assertFailsWith<IllegalArgumentException> {
                    historicalCandidates(directory, limit, "runtime")
                }
            }
        } finally { directory.deleteRecursively() }
    }

    @Test fun `default history queue is no longer limited to twenty five bundles`() {
        try {
            repeat(30) { entry("bundle-" + it.toString().padStart(2, '0'), null, null) }
            val work = historicalWork(directory, DEFAULT_HISTORICAL_BATCH_SIZE, "runtime")
            assertEquals(30, work.historical.size)
            assertEquals(0, work.deferred)
        } finally { directory.deleteRecursively() }
    }

    @Test fun `opaque digests invalidate earlier extraction markers`() {
        assertEquals(false, matchesProviderDigest("new-digest", "hash", "old-digest"))
        assertEquals(true, matchesProviderDigest("new-digest", "hash", "new-digest"))
    }

}
