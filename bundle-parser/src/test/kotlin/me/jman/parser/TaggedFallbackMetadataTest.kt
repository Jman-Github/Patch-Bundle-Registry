package me.jman.parser

import com.sun.net.httpserver.HttpServer
import java.io.File
import java.io.IOException
import java.net.InetSocketAddress
import java.net.URI
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.*
import kotlin.io.path.createTempDirectory
import kotlin.test.*

class TaggedFallbackMetadataTest {
    private val payload = """[{"name":"Publisher patch","compatiblePackages":[
        {"name":"Example app","packageName":"com.example.app","versions":["1.0"]}]}]"""

    @Test fun githubFallbackKeepsEncodedTagAsOneSegment() {
        val location = assertNotNull(parseReleaseLocation(URI(
            "https://github.com/owner/repo/releases/download/release%2Fv1+beta%23rc/patches.rvp"
        )))
        assertEquals("release/v1+beta#rc", location.tag)
        assertEquals(
            "https://api.github.com/repos/owner/repo/releases/tags/release%2Fv1%2Bbeta%23rc",
            location.metadataUrl,
        )
    }

    @Test fun gitlabReVancedFallbackUsesTheMatchingTagAndNeverRetriesTheSameRef() {
        val base = "https://gitlab.com/gltieo/revanced-patches/-/releases/v1.7.8/downloads"
        val file = "https://gitlab.com/api/v4/projects/gltieo%2Frevanced-patches/repository/files/patches-list.json/raw"
        val requests = mutableListOf<String>()
        fun resolve(family: String, asset: String, version: String) = generateFallbackPatchList(
            URI("$base/$asset"), version, family,
            fetchRelease = { fail("Unexpected GitHub release lookup") },
            downloadRepository = { _, _, _ -> fail("Unexpected GitHub repository lookup") },
            download = { url -> requests += url; payload },
        )
        val tag = "$file?ref=refs%2Ftags%2Fv1.7.8"
        for ((family, asset) in listOf("ReVanced:v22" to "patches.rvp", "ReVanced:v21" to "patches.jar",
            "Morphe:V1" to "patches.mpp")) {
            requests.clear()
            val patches = assertNotNull(resolve(family, asset, "1.7.8"), family)
            assertEquals("Publisher patch", patches.single().jsonObject.getValue("name").jsonPrimitive.content)
            assertEquals(listOf(tag), requests)
            requests.clear()
            assertNull(resolve(family, asset, "v1.7.7"))
            assertEquals(listOf(tag, "$file?ref=HEAD", "$file?ref=refs%2Fheads%2Fmain", "$file?ref=refs%2Fheads%2Fmaster"), requests)
        }
        requests.clear()
        assertNull(resolve("Reseam", "patches.rvp", "v1.7.8"))
        assertTrue(requests.isEmpty())
    }

    @Test fun githubFallbackKeepsFamilyPrecedenceWithoutRepeatingRepositoryMisses() {
        val calls = mutableListOf<String>()
        val release = Json.parseToJsonElement("""{"assets":[
            {"name":"patches.json","browser_download_url":"https://example.test/patches.json"}]}""").jsonObject
        fun resolve(family: String, found: Boolean) = generateFallbackPatchList(
            URI("https://github.com/owner/repo/releases/download/v1/patches.rvp"), "v1", family,
            fetchRelease = { calls += "release"; release },
            downloadRepository = { _, _, ref -> calls += ref ?: "default"; if (found) payload else null },
            download = { calls += "asset"; if (found) payload else null },
        )
        val asset = listOf("release", "asset")
        val repository = listOf("refs/tags/v1", "default")
        for (family in listOf("ReVanced:v22", "Morphe:V1")) {
            calls.clear()
            assertNotNull(resolve(family, true))
            assertEquals(if (family == "Morphe:V1") repository.take(1) else asset, calls)
            calls.clear()
            assertNull(resolve(family, false))
            assertEquals(if (family == "Morphe:V1") repository + asset else asset + repository, calls)
        }
        calls.clear()
        assertNull(resolve("Reseam", true))
        assertTrue(calls.isEmpty())
    }

    private fun runInstalledParser(root: File, historyLimit: Int? = null, metadataSeconds: Int = 1,
                                   temporaryDirectory: File? = null): File {
        val log = File(root, "parser.log")
        val parser = ProcessBuilder(
            File(System.getProperty("java.home"), "bin/java").absolutePath,
            "-Dcatalog.metadata.timeout_seconds=$metadataSeconds", "-cp", File("build/install/bundle-parser/lib/*").absolutePath,
            "me.jman.parser.MainKt"
        ).directory(root).restrictWorkerEnvironment().apply {
            if (temporaryDirectory != null) command().add(1, "-Djava.io.tmpdir=${temporaryDirectory.absolutePath}")
            if (historyLimit != null) environment()["CATALOG_HISTORICAL_BATCH_SIZE"] = historyLimit.toString()
        }.redirectErrorStream(true).redirectOutput(log).start()
        try {
            assertTrue(parser.waitFor(20, TimeUnit.SECONDS), "Installed parser timed out")
            assertEquals(0, parser.exitValue(), log.readText())
            return log
        } finally {
            if (parser.isAlive) parser.destroyForcibly().waitFor(5, TimeUnit.SECONDS)
        }
    }

    @Test fun installedParserDefersOnlyActiveDiscoveryOriginsIncludingRedirects() {
        val root = createTempDirectory("parser-cooldown-").toFile()
        val limited = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val other = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val origin = "http://127.0.0.1:${limited.address.port}"
        val open = "http://127.0.0.1:${other.address.port}"
        val contacts = CopyOnWriteArrayList<String>()
        val artifact = "not a jar".toByteArray()
        val metadata = payload.toByteArray()
        for (server in listOf(limited, other)) {
            server.createContext("/") { exchange ->
                exchange.use {
                    val path = it.requestURI.path
                    contacts += "${server.address.port}$path"
                    if (server == other && (path.startsWith("/proxy/") || path.startsWith("/api/"))) {
                        it.responseHeaders.add("Location", origin + it.requestURI)
                        it.sendResponseHeaders(302, -1)
                    } else {
                        val bytes = if (path.startsWith("/api/")) metadata else artifact
                        it.sendResponseHeaders(200, bytes.size.toLong())
                        it.responseBody.write(bytes)
                    }
                }
            }
            server.start()
        }
        try {
            val config = File(root, "config").apply { mkdir() }
            File(config, "git-hosts.json").writeText(
                """{"${URI(origin).authority}":"gitlab","${URI(open).authority}":"gitlab"}""")
            val folder = File(root, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
            val handoff = File(root, "internal/provider-cooldowns.json")
            val now = System.currentTimeMillis() / 1000
            handoff.writeText("""{"$origin":${now + 7200},"https://127.0.0.1:${other.address.port}":${now + 7200}}""")
            val prior = mutableMapOf<File, String>()
            for ((channel, base) in mapOf("direct" to origin, "proxy" to open, "metadata" to open)) {
                val url = "$base/$channel/project/-/releases/v1/downloads/patches.rvp"
                File(folder, "demo-$channel-patches-bundle.json").writeText("""{"version":"v1","download_url":"$url"}""")
                prior[File(folder, "demo-$channel-extraction.json")] =
                    """{"version":"v1","download_url":"$url","status":"runtime_unavailable","file_hash":"${sha256(artifact)}"}"""
                prior[File(folder, "demo-$channel-patches-list.json")] = """{"version":"v1","patches":[{"name":"Existing"}]}"""
            }
            prior.forEach { (file, contents) -> file.writeText(contents) }
            File(folder, "demo-active-patches-bundle.json").writeText("""{"version":"v1","download_url":"$open/active.rvp"}""")
            val log = runInstalledParser(root)
            assertTrue(contacts.none { it.startsWith("${limited.address.port}/") }, contacts.toString())
            assertTrue(contacts.any { "/proxy/" in it })
            assertTrue(contacts.none { "/api/v4/projects/proxy/" in it }, contacts.toString())
            assertTrue(contacts.any { "/api/v4/projects/metadata/" in it })
            assertEquals("runtime_parsing_failure", readExtractionRecord(File(folder, "demo-active-extraction.json"))?.status)
            prior.forEach { (file, contents) ->
                if (file.name == "demo-metadata-extraction.json") {
                    // Only this binary arrived before the redirect reached the blocked origin.
                    val observed = assertNotNull(readExtractionRecord(file))
                    assertNotNull(observed.attempted_at)
                    assertEquals(Json.decodeFromString<ExtractionRecord>(contents), observed.copy(attempted_at = null))
                } else assertEquals(contents, file.readText(), file.name + log.readText())
            }

            handoff.writeText("""{"$origin":$now,"$open":"${now + 7200}"}""")
            runInstalledParser(root)
            for (channel in listOf("direct", "proxy", "metadata")) {
                assertEquals(1, readExtractionRecord(File(folder, "demo-$channel-extraction.json"))?.fallback_patch_count,
                    "$channel: $contacts")
            }
        } finally { limited.stop(0); other.stop(0); root.deleteRecursively() }
    }

    @Test fun lateArtifactCooldownRotatesUnattemptedHistory() = rotateCooledHistory(metadata = false)

    @Test fun lateMetadataCooldownRotatesHistoryWithoutChangingPriorEvidence() = rotateCooledHistory(metadata = true)

    private fun rotateCooledHistory(metadata: Boolean) {
        val root = createTempDirectory("late-history-limit-").toFile()
        val limited = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val other = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val requests = CopyOnWriteArrayList<String>()
        val authority = "127.0.0.1:${limited.address.port}"
        val history = File(root, "internal/cache/history")
        fun input(name: String, url: String): File {
            val folder = File(history, "$name-patch-bundles").apply { mkdirs() }
            File(folder, "$name-stable-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"$url"}""")
            return File(folder, "$name-stable-extraction.json")
        }
        try {
            limited.createContext("/") { exchange ->
                exchange.use {
                    val lookup = it.requestURI.path.startsWith("/api/")
                    requests += if (lookup) "metadata" else "limited"
                    it.sendResponseHeaders(if (metadata && !lookup) 404 else 429, -1)
                }
            }
            other.createContext("/") { exchange ->
                requests += "other"
                exchange.use { it.sendResponseHeaders(404, -1) }
            }
            limited.start()
            other.start()
            val url = "http://$authority/group/project/-/releases/v1/downloads/a.rvp"
            val proof = input("a", url)
            val prior = Json.encodeToString(ExtractionRecord("v1", url, "runtime_unavailable",
                file_hash = "a".repeat(64), attempted_at = "2025-01-01", failure_fingerprint = "old"))
            if (metadata) {
                File(root, "config").mkdir()
                File(root, "config/git-hosts.json").writeText("""{"$authority":"gitlab"}""")
                proof.writeText(prior)
            }
            val independent = input("b", "http://127.0.0.1:${other.address.port}/b.rvp")
            val first = if (metadata) listOf("limited", "metadata") else listOf("limited")
            val log = runInstalledParser(root, historyLimit = 1)
            assertEquals(first, requests, log.readText())
            assertFalse(independent.exists())
            val second = runInstalledParser(root, historyLimit = 1)
            assertEquals(first + "other", requests, second.readText())
            assertNotNull(readExtractionRecord(independent))
            val third = runInstalledParser(root, historyLimit = 1)
            assertEquals(first + "other" + first, requests, third.readText())
            if (metadata) assertEquals(prior, proof.readText()) else assertFalse(proof.exists())
        } finally { limited.stop(0); other.stop(0); root.deleteRecursively() }
    }

    @Test fun activeProviderCooldownDoesNotConsumeTheHistoricalBatch() {
        val root = createTempDirectory("cooled-history-").toFile()
        val blocked = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val open = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val requests = CopyOnWriteArrayList<String>()
        try {
            for ((name, server) in listOf("a" to blocked, "b" to open)) {
                server.createContext("/") { exchange ->
                    requests += name
                    exchange.use { it.sendResponseHeaders(404, -1) }
                }
                server.start()
                val folder = File(root, "internal/cache/history/$name-patch-bundles").apply { mkdirs() }
                val url = "http://127.0.0.1:${server.address.port}/$name.rvp"
                File(folder, "$name-stable-patches-bundle.json").writeText(
                    """{"version":"v1","download_url":"$url"}""")
            }
            val handoff = File(root, "internal/provider-cooldowns.json")
            val origin = "http://127.0.0.1:${blocked.address.port}"
            handoff.writeText("""{"$origin":${Long.MAX_VALUE}}""")
            val first = runInstalledParser(root, historyLimit = 1)
            assertEquals(listOf("b"), requests, first.readText())
            handoff.writeText("""{"$origin":1}""")
            val second = runInstalledParser(root, historyLimit = 1)
            assertEquals(listOf("b", "a"), requests, second.readText())
        } finally { blocked.stop(0); open.stop(0); root.deleteRecursively() }
    }

    @Test fun cooledHistoryRetiresOnlyReplacedOwnedInventoriesAndRetriesAfterExpiry() = cooledHistory(false)

    @Test fun unavailableBatchStorageDoesNotBlockLocalRetirement() = cooledHistory(true)

    private fun cooledHistory(blockTemporaryDirectory: Boolean) {
        val root = createTempDirectory("cooled-inventories-").toFile()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val requests = CopyOnWriteArrayList<String>()
        try {
            server.createContext("/") { exchange ->
                requests += exchange.requestURI.path
                exchange.use { it.sendResponseHeaders(404, -1) }
            }
            server.start()
            val origin = "http://127.0.0.1:${server.address.port}"
            val history = File(root, "internal/cache/history")
            val folder = File(history, "demo-patch-bundles").apply { mkdirs() }
            val handoff = File(root, "internal/provider-cooldowns.json")
            handoff.writeText("""{"$origin":${Long.MAX_VALUE}}""")
            val old = "a".repeat(64)
            val replacement = "SHA256:${"B".repeat(64)}"
            fun inventory(tag: String, digest: String? = replacement, pending: Boolean = false): Pair<File, File> {
                val url = "$origin/$tag.rvp"
                File(folder, "demo-$tag-patches-bundle.json").writeText(
                    """{"version":"v1","download_url":"$url","provider_digest":${JsonPrimitive(digest)}}""")
                val list = File(folder, "demo-$tag-patches-list.json").apply {
                    writeText("""{"version":"v1","metadata_schema_version":$PATCH_METADATA_SCHEMA_VERSION,
                        "patches":[{"name":"Old"}]}""")
                }
                val record = if (pending) ExtractionRecord("v1", url, "inventory_retirement_pending",
                    provider_digest = replacement, retained_audit_file_hash = old, retained_audit_list_hash = sha256(list))
                else ExtractionRecord("v1", url, "verified", old, "test:runtime:1", sha256(list),
                    provider_digest = old, bundle_type = "ReVanced:v22", completeness_version = AUDITED_EXPORT_COMPLETENESS)
                val proof = File(folder, "demo-$tag-extraction.json")
                proof.writeText(Json.encodeToString(record))
                return list to proof
            }
            val changed = inventory("changed")
            val pending = inventory("pending", pending = true)
            val edited = inventory("edited").first.apply { appendText("\n") }
            val preserved = listOf(inventory("same", "SHA256:${old.uppercase()}"), inventory("missing", null),
                inventory("opaque", "other:${"b".repeat(64)}"), inventory("disabled"))
                .flatMap { it.toList() }.plus(edited).associateWith { it.readText() }
            File(root, "internal/cache/disabled-extraction.json").writeText(
                """["history/${folder.name}/demo-disabled-patches-bundle.json"]""")

            // The process cannot allocate a temporary directory, but the history folder is writable.
            val blocked = if (blockTemporaryDirectory) File(root, "not-a-directory").apply { writeText("file") } else null
            val log = runInstalledParser(root, historyLimit = 1, temporaryDirectory = blocked).readText()
            assertTrue(requests.isEmpty(), log)
            assertTrue("0 latest, 0 older selected, 0 deferred" in log, log)
            preserved.forEach { (file, before) -> assertEquals(before, file.readText(), file.name) }
            for ((list, proof) in listOf(changed, pending)) {
                assertFalse(list.exists(), list.name)
                val record = assertNotNull(readExtractionRecord(proof))
                assertEquals("provider_cooldown", record.status)
                assertFalse(record.terminal)
                assertNull(record.file_hash)
                assertNull(record.patch_list_hash)
                assertNull(record.retained_audit_file_hash)
                assertNull(record.retained_audit_list_hash)
            }
            File(history, "sources.json").writeText(
                """{"changed":{"cache_path":"history/${folder.name}/demo-changed-patches-bundle.json"}}""")
            handoff.writeText("""{"$origin":1}""")
            val retry = runInstalledParser(root, historyLimit = 1)
            assertEquals(listOf("/changed.rvp"), requests, retry.readText())
        } finally { server.stop(0); root.deleteRecursively() }
    }

    @Test fun fallbackRequestsShareTheBinaryDeadlineAndRemainRetryable() {
        val root = createTempDirectory("bundle-deadline-").toFile()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val authority = "127.0.0.1:${server.address.port}"
        val refs = CopyOnWriteArrayList<String>()
        server.createContext("/") { exchange ->
            exchange.use {
                val bytes = if (it.requestURI.path.startsWith("/api/")) {
                    refs += it.requestURI.query
                    if (refs.size == 1) Thread.sleep(1600)
                    payload.toByteArray()
                } else {
                    if (refs.isEmpty()) Thread.sleep(750)
                    "not a jar".toByteArray()
                }
                it.sendResponseHeaders(200, bytes.size.toLong())
                it.responseBody.write(bytes)
            }
        }
        server.start()
        try {
            val config = File(root, "config").apply { mkdir() }
            File(config, "git-hosts.json").writeText("""{"$authority":"gitlab"}""")
            File(config, "patcher-runtimes.json").writeText(
                """{"worker":{"bundle_timeout_seconds":2},"runtimes":[]}""")
            val folder = File(root, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
            val uri = "http://$authority/group/project/-/releases/v1/downloads/patches.rvp"
            File(folder, "demo-latest-patches-bundle.json").writeText("""{"version":"v1","download_url":"$uri"}""")
            val proof = File(folder, "demo-latest-extraction.json")
            val list = File(folder, "demo-latest-patches-list.json")
            val log = runInstalledParser(root, metadataSeconds = 5)
            val tag = "ref=refs/tags/v1"
            assertEquals(listOf(tag), refs, log.readText())
            assertFalse(list.exists(), "A late tag response must not publish a list")
            assertFalse(assertNotNull(readExtractionRecord(proof)).terminal)
            runInstalledParser(root, metadataSeconds = 5)
            assertEquals(listOf(tag, tag), refs)
            assertEquals(1, readExtractionRecord(proof)?.fallback_patch_count)
            assertTrue(list.isFile)
        } finally { server.stop(0); root.deleteRecursively() }
    }

    @Test fun installedParserRetriesATimedOutGitLabTagAfterTerminalBinaryRejection() =
        retryGitlabTag()

    @Test fun retryAfterOnMissingTagDefersTheOriginWithoutMakingTheFailureTerminal() =
        retryGitlabTag(404)

    @Test fun headerlessRateLimitStopsGitLabBranchProbesUntilTheNextRun() = retryGitlabTag(429)

    private fun retryGitlabTag(firstStatus: Int? = null) {
        val root = createTempDirectory("retry-gitlab-tag-").toFile()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val authority = "127.0.0.1:${server.address.port}"
        val refs = CopyOnWriteArrayList<String>()
        val tagged = "ref=refs/tags/v1"
        server.createContext("/") { exchange ->
            exchange.use {
                val bytes = if (it.requestURI.path.endsWith("/patches.rvp")) {
                    "not a jar".toByteArray()
                } else {
                    val ref = it.requestURI.query
                    refs += ref
                    if (ref != tagged) {
                        it.sendResponseHeaders(404, -1)
                        return@use
                    }
                    if (refs.size == 1 && firstStatus != null) {
                        if (firstStatus == 404) it.responseHeaders.set("Retry-After", "7200")
                        it.sendResponseHeaders(firstStatus, -1)
                        return@use
                    }
                    if (refs.size == 1) Thread.sleep(1300)
                    payload.toByteArray()
                }
                it.sendResponseHeaders(200, bytes.size.toLong())
                it.responseBody.write(bytes)
            }
        }
        server.start()
        try {
            val config = File(root, "config").apply { mkdir() }
            File(config, "git-hosts.json").writeText("""{"$authority":"gitlab"}""")
            val folder = File(root, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
            val uri = "http://$authority/group/project/-/releases/v1/downloads/patches.rvp"
            File(folder, "demo-latest-patches-bundle.json").writeText("""{"version":"v1","download_url":"$uri"}""")
            val list = File(folder, "demo-latest-patches-list.json")
            val proof = File(folder, "demo-latest-extraction.json")
            val firstLog = runInstalledParser(root)
            val first = readExtractionRecord(proof)
            if (firstStatus != null) {
                assertEquals(listOf(tagged), refs, firstLog.readText())
            } else {
                assertEquals("runtime_parsing_failure", assertNotNull(first, firstLog.readText()).status)
                assertEquals(listOf(tagged, "ref=HEAD", "ref=refs/heads/main", "ref=refs/heads/master"), refs)
            }
            val pending = assertNotNull(first, firstLog.readText())
            assertEquals(sha256("not a jar".toByteArray()), pending.file_hash)
            assertFalse(pending.terminal)
            assertNull(pending.patch_list_hash)
            assertFalse(list.exists())
            val log = runInstalledParser(root)
            val recovered = assertNotNull(readExtractionRecord(proof), log.readText())
            assertTrue(recovered.terminal)
            assertEquals(sha256("not a jar".toByteArray()), recovered.file_hash)
            assertEquals(1, recovered.fallback_patch_count)
            assertNull(recovered.patch_list_hash)
            assertEquals("Publisher patch", Json.decodeFromString<LocalPatchesFile>(list.readText())
                .patches.single().jsonObject.getValue("name").jsonPrimitive.content)
            assertEquals(2, refs.count { it == tagged })
        } finally { server.stop(0); root.deleteRecursively() }
    }

    private fun resolveAsset(url: String, available: Boolean = false) = generateFallbackPatchList(
        URI("https://github.com/owner/repo/releases/download/v1/patches.rvp"), "v1",
        fetchRelease = {
            Json.parseToJsonElement("""{"assets":[{"name":"patches.json","browser_download_url":"$url"}]}""")
                .jsonObject
        },
        downloadRepository = { _, _, ref -> if (available && ref != null) payload else null },
    )

    @Test fun secondaryRateLimitWithQuotaLeftKeepsOnlyUnresolvedLookupsRetryable() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val requests = CopyOnWriteArrayList<String>()
        server.createContext("/") { exchange ->
            exchange.use {
                val path = it.requestURI.path
                requests += path
                val message = if (path == "/denied") "Resource not accessible by integration"
                    else "You have exceeded a Secondary Rate Limit. Please wait a few minutes before you try again."
                val body = """{"message":"$message","status":"403"}""".toByteArray()
                it.responseHeaders.add("X-RateLimit-Remaining", "4999")
                it.responseHeaders.add("Content-Type", "application/json")
                it.sendResponseHeaders(403, body.size.toLong())
                it.responseBody.write(body)
            }
        }
        server.start()
        try {
            val base = "http://127.0.0.1:${server.address.port}"
            assertNull(resolveAsset("$base/denied"))
            assertFailsWith<ProviderCooldown> { resolveAsset("$base/limited") }
            assertNotNull(resolveAsset("$base/limited", available = true))
            assertNull(downloadPlainText("$base/limited", emptyMap()))
            assertEquals(listOf("/denied", "/limited"), requests)
        } finally { server.stop(0) }
    }

    @Test fun forbiddenMetadataStopsAtThePrefixWithoutWaitingForTheChunkedTail() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val release = CountDownLatch(1)
        server.createContext("/") { exchange ->
            exchange.use {
                it.responseHeaders.add("X-RateLimit-Remaining", "4999")
                it.sendResponseHeaders(403, 0)
                val prefix = "Resource not accessible by integration".padEnd(4096)
                it.responseBody.write((prefix + "secondary rate limit").toByteArray())
                it.responseBody.flush()
                release.await(10, TimeUnit.SECONDS)
            }
        }
        server.start()
        val lookup = FutureTask { resolveAsset("http://127.0.0.1:${server.address.port}/denied") }
        val client = thread(isDaemon = true) { lookup.run() }
        try {
            assertNull(lookup.get(5, TimeUnit.SECONDS))
        } finally {
            release.countDown()
            lookup.cancel(true)
            client.join(2000)
            server.stop(0)
        }
    }

    @Test fun missingRedirectLocationKeepsMetadataRetryable() = checkRedirectFailure(null)

    @Test fun redirectLoopKeepsMetadataRetryable() = checkRedirectFailure("/loop")

    @Test fun rejectedRedirectKeepsMetadataRetryable() = checkRedirectFailure("file:///invalid")

    private fun checkRedirectFailure(location: String?) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val recovered = java.util.concurrent.atomic.AtomicBoolean()
        server.createContext("/") { exchange ->
            exchange.use {
                if (recovered.get()) {
                    val body = """[{"name":"Recovered"}]""".encodeToByteArray()
                    it.sendResponseHeaders(200, body.size.toLong())
                    it.responseBody.write(body)
                } else {
                    if (location != null) it.responseHeaders.add("Location", location)
                    it.sendResponseHeaders(302, -1)
                }
            }
        }
        server.start()
        try {
            val url = "http://127.0.0.1:${server.address.port}/loop"
            assertFailsWith<IOException> { resolveAsset(url) }
            assertNotNull(resolveAsset(url, available = true))
            recovered.set(true)
            assertEquals("Recovered", assertNotNull(resolveAsset(url)).single().jsonObject["name"]?.jsonPrimitive?.content)
        } finally { server.stop(0) }
    }

    @Test fun emptySuccessfulMetadataRemainsRetryable() = checkMetadataBody("")

    @Test fun htmlMetadataRemainsRetryable() = checkMetadataBody("<!-- gateway --><form>Sign in</form>")

    @Test fun emptyJsonInventoryIsStillACompletedLookup() = checkMetadataBody("[]", complete = true)

    private fun checkMetadataBody(body: String, complete: Boolean = false) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                val bytes = body.encodeToByteArray()
                it.sendResponseHeaders(200, bytes.size.toLong())
                it.responseBody.write(bytes)
            }
        }
        server.start()
        try {
            val url = "http://127.0.0.1:${server.address.port}/patches.json"
            if (complete) assertEquals(JsonArray(emptyList()), resolveAsset(url))
            else assertFailsWith<IOException> { resolveAsset(url) }
            assertNotNull(resolveAsset(url, available = true))
        } finally { server.stop(0) }
    }

    @Test fun transientAssetFailuresDoNotHideRepositorySuccessOrTurnIntoDefinitiveMisses() {
        // Rate limits persist across lookups, so each response needs its own origin.
        for (code in listOf(206, 204, 202, 403, 408, 429, 503, 404)) checkAssetFailure(code)
    }

    private fun checkAssetFailure(code: Int) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                if (code == 403) it.responseHeaders.add("X-RateLimit-Remaining", "0")
                if (code == 206 || code == 202) {
                    val body = """[{"name":"Incomplete"}]""".encodeToByteArray()
                    it.sendResponseHeaders(code, body.size.toLong())
                    it.responseBody.write(body)
                } else it.sendResponseHeaders(code, -1)
            }
        }
        server.start()
        try {
            val url = "http://127.0.0.1:${server.address.port}/$code"
            if (code == 404) {
                assertNull(resolveAsset(url))
                return
            }
            val error = assertFailsWith<IOException>("HTTP $code") { resolveAsset(url) }
            assertEquals(code == 403 || code == 429, error is ProviderCooldown)
            val patches = assertNotNull(resolveAsset(url, available = true), "HTTP $code")
            assertEquals("Publisher patch", patches.single().jsonObject.getValue("name").jsonPrimitive.content)
        } finally { server.stop(0) }
    }

    @Test fun gitlabFallbackRecognizesOnlyConfiguredOrDefaultPorts() {
        fun location(origin: String) = parseGitLabReleaseLocation(URI(
            "$origin/group/project/-/releases/v1/downloads/p.mpp"
        ))
        assertNotNull(location("https://gitlab.com"))
        assertEquals(location("https://gitlab.com"), location("https://gitlab.com:443"))
        assertEquals(location("http://gitlab.com"), location("http://gitlab.com:80"))
        assertNull(location("https://gitlab.com:8443"))
        assertNull(location("https://user@gitlab.com:443"))
    }

    @Test fun gitlabTaggedFallbackMatchesSelfHostedDefaultPortsInBothDirections() {
        val host = "git.example.test"
        for ((scheme, port) in listOf("https" to 443, "http" to 80)) {
            val explicit = "$host:$port"
            for ((key, release) in listOf(explicit to host, host to explicit)) {
                val hosts = buildJsonObject { put(key, "gitlab") }
                val tokens = """{"$key":"test-only"}"""
                val expected = if (scheme == "https") mapOf("PRIVATE-TOKEN" to "test-only") else emptyMap()
                val uri = URI(
                    "$scheme://${release.uppercase()}/group/sub/project/-/releases/release%2Fv1+beta/downloads/patches.mpp"
                )
                assertEquals(expected, gitHostHeaders(uri.toURL(), tokens, hosts))
                val location = assertNotNull(parseGitLabReleaseLocation(uri, hosts), "$uri with $hosts")
                val patches = generatePatchListFromGitLabRepositoryFile(location, "release/v1+beta") { url ->
                    assertEquals(
                        "$scheme://$key/api/v4/projects/group%2Fsub%2Fproject/repository/files/patches-list.json/raw" +
                            "?ref=refs%2Ftags%2Frelease%2Fv1%2Bbeta",
                        url,
                    )
                    assertEquals(expected, gitHostHeaders(URI(url).toURL(), tokens, hosts))
                    payload
                }
                assertEquals("Publisher patch", assertNotNull(patches).single().jsonObject["name"]?.jsonPrimitive?.content)
            }
        }
    }

    @Test fun gitlabFallbackRespectsExactKindsAndIsolatesOtherAuthorities() {
        val host = "git.example.test"
        val explicit = "$host:443"
        fun location(origin: String, hosts: JsonObject) = parseGitLabReleaseLocation(
            URI("$origin/group/project/-/releases/v1/downloads/p.mpp"), hosts,
        )
        for ((gitlab, gitea) in listOf(host to explicit, explicit to host)) {
            val hosts = buildJsonObject {
                put(gitlab, "gitlab")
                put(gitea, "gitea")
            }
            assertEquals(gitlab, location("https://$gitlab", hosts)?.authority)
            assertNull(location("https://$gitea", hosts))
        }
        val hosts = buildJsonObject { put(explicit, "gitlab") }
        val tokens = """{"$explicit":"test-only"}"""
        for (origin in listOf("http://$host", "https://$host:8443", "https://other.example.test", "https://user@$host")) {
            assertNull(location(origin, hosts), origin)
            assertTrue(gitHostHeaders(URI(origin).toURL(), tokens, hosts).isEmpty(), origin)
        }
        assertTrue(gitHostHeaders(URI("http://$explicit").toURL(), tokens, hosts).isEmpty())
        assertNull(location("https://$host", buildJsonObject { put("$host:80", "gitlab") }))
        val custom = buildJsonObject { put("$host:8443", "gitlab") }
        assertEquals("$host:8443", location("https://$host:8443", custom)?.authority)
        assertNull(location("https://$host", custom))
        assertTrue(gitHostHeaders(URI("https://$host:8443").toURL(), tokens, custom).isEmpty())
    }

    @Test fun publicMetadataRetriesOnlyRejectedCredentialsAndNeverResendsThem() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val sent = mutableListOf<Boolean>()
        server.createContext("/") { exchange ->
            val authenticated = exchange.requestHeaders.containsKey("PRIVATE-TOKEN")
            sent += authenticated
            val code = when {
                exchange.requestURI.path == "/busy" -> 429
                authenticated || exchange.requestURI.path == "/private" -> 401
                else -> 200
            }
            val body = "public".toByteArray()
            exchange.sendResponseHeaders(code, if (code == 200) body.size.toLong() else -1L)
            exchange.responseBody.use { if (code == 200) it.write(body) }
        }
        server.start()
        try {
            val base = "http://127.0.0.1:${server.address.port}"
            val headers = mapOf("PRIVATE-TOKEN" to "test-only")
            assertEquals("public", downloadPlainText("$base/public", headers))
            assertEquals(listOf(true, false), sent)
            sent.clear()
            assertNull(downloadPlainText("$base/private", headers))
            assertNull(downloadPlainText("$base/private", emptyMap()))
            assertNull(downloadPlainText("$base/busy", headers))
            assertEquals(listOf(true, false, false, true), sent)
        } finally { server.stop(0) }
    }

    @Test fun gitlabFallbackKeepsEncodedTagAsOneSegment() {
        val location = assertNotNull(parseGitLabReleaseLocation(URI(
            "https://gitlab.com/group/sub/project/-/releases/release%2Fv1+beta%23rc/downloads/patches.mpp"
        )))
        assertEquals("group/sub/project", location.projectPath)
        assertEquals("release/v1+beta#rc", location.tag)
    }

    @Test fun gitlabFallbackTrustsUnversionedMetadataOnlyAtAnExplicitMatchingTag() {
        val location = GitLabReleaseLocation("group/sub/project", "release/v1+beta")
        val file = "https://gitlab.com/api/v4/projects/group%2Fsub%2Fproject/repository/files/patches-list.json/raw"
        val tag = "$file?ref=refs%2Ftags%2Frelease%2Fv1%2Bbeta"
        val main = "$file?ref=refs%2Fheads%2Fmain"
        val master = "$file?ref=refs%2Fheads%2Fmaster"

        val tagged = generatePatchListFromGitLabRepositoryFile(location, location.tag) { url ->
            assertEquals(tag, url)
            payload
        }
        assertEquals("Publisher patch", assertNotNull(tagged).single().jsonObject["name"]?.jsonPrimitive?.content)

        val requests = mutableListOf<String>()
        val fromBranch = generatePatchListFromGitLabRepositoryFile(location, "v2") { url ->
            requests += url
            if (url == master) """{"version":"v2","patches":$payload}""" else payload
        }
        assertEquals(listOf(tag, "$file?ref=HEAD", main, master), requests)
        assertNotNull(fromBranch)
    }

    @Test fun gitlabFallbackReadsTheConfiguredDefaultBranch() {
        val location = GitLabReleaseLocation("group/project", "v2")
        val patches = generatePatchListFromGitLabRepositoryFile(location, "v2") { url ->
            if (url.endsWith("?ref=HEAD")) """{"version":"v2","patches":$payload}""" else null
        }
        assertEquals("Publisher patch", assertNotNull(patches).single().jsonObject["name"]?.jsonPrimitive?.content)
    }

    @Test fun invalidMetadataAttachmentCannotHideAUsableSibling() {
        for (invalid in listOf("null", "{}", "\"broken\"", "\"file:///patches.json\"")) {
            val release = Json.parseToJsonElement("""
                {"assets":[{"name":"patches.json","browser_download_url":$invalid},
                           {"name":"patches-list.json","browser_download_url":"https://test/list.json"}]}
            """).jsonObject
            assertEquals(listOf("https://test/list.json"), patchMetadataAssetUrls(release), invalid)
        }
    }

    @Test fun releaseAssetsAreTriedInPriorityOrderUntilOneContainsUsableMetadata() {
        val preferred = "https://test/preferred.json"
        val sibling = "https://test/list.json"
        val release = Json.parseToJsonElement("""
            {"assets":[{"name":"patches-list.json","browser_download_url":"$sibling"},
                       {"name":"patches.json","browser_download_url":"$preferred"},
                       {"name":"patches.json","browser_download_url":"$preferred"}]}
        """).jsonObject
        for (unusable in listOf(null, "{", """{"version":"v1","patches":[]}""")) {
            val requests = mutableListOf<String>()
            val patches = releaseAssetPatchList(release, "v2") { url ->
                requests += url
                if (url == preferred) unusable else payload
            }
            assertEquals(listOf(preferred, sibling), requests)
            assertEquals("Publisher patch", assertNotNull(patches).single().jsonObject["name"]?.jsonPrimitive?.content)
        }
        assertEquals(JsonArray(emptyList()), releaseAssetPatchList(release, "v2") { url ->
            assertEquals(preferred, url)
            "[]"
        })
        assertNull(releaseAssetPatchList(release, "v2") { null })
    }

    @Test fun unversionedArraysAreAcceptedOnlyAtTheMatchingReleaseTag() {
        val patches = assertNotNull(parseRepositoryPatchListPayload(payload, "0.4.4", "v0.4.4"))
        assertEquals("Publisher patch", patches.single().jsonObject["name"]?.jsonPrimitive?.content)
        assertTrue("com.example.app" in patches.single().jsonObject.getValue("compatiblePackages").jsonObject)
        assertNull(parseRepositoryPatchListPayload(payload, "v0.4.4"))
        assertNull(parseRepositoryPatchListPayload(payload, "v0.4.4", "v0.4.3"))
        assertNull(parseRepositoryPatchListPayload(payload, "v0.4.4", "main"))
        assertNull(parseRepositoryPatchListPayload("""["bad"]""", "v1", "v1"))
    }

    @Test fun nullVersionUsesTaggedMetadataConversionWithoutAcceptingEmptyOrUnrelatedLists() {
        val wrapped = """{"version":null,"patches":[{"name":"Example","excluded":true}]}"""
        val patches = assertNotNull(parseRepositoryPatchListPayload(wrapped, "v1", "v1"))
        assertEquals(JsonPrimitive(false), patches.single().jsonObject["use"])
        assertNull(parseRepositoryPatchListPayload(wrapped, "v1"))
        assertNull(parseRepositoryPatchListPayload(wrapped, "v1", "v2"))
        assertNull(parseRepositoryPatchListPayload("""{"version":null,"patches":[]}""", "v1", "v1"))
    }

    @Test fun taggedDefaultsPreserveExplicitBooleanPrecedence() {
        val payload = """{"version":null,"patches":[
            {"name":"Off","default":false},
            {"name":"On","default":true,"excluded":true},
            {"name":"Explicit","use":false,"default":true},
            {"name":"Excluded","default":null,"excluded":true},
            {"name":"Text","default":"false"}
        ]}"""
        for (metadata in listOf(payload, payload.replaceFirst("null", "\"v1\""))) {
            val patches = assertNotNull(parseRepositoryPatchListPayload(metadata, "v1", "v1"))
            assertEquals(listOf(false, true, false, false, true).map { JsonPrimitive(it) },
                patches.map { it.jsonObject["use"] })
        }
    }

    @Test fun versionedGitlabMetadataKeepsStructuredFieldsWhenApplyingSelection() {
        val patch = """{"name":"Off","default":false,"options":{"color":{"default":"blue"}},
            "compatiblePackages":[{"name":"com.video","versions":["1"]}]}"""
        val location = GitLabReleaseLocation("group/project", "v1")
        val patches = generatePatchListFromGitLabRepositoryFile(location, "v1") {
            """{"version":"v1","patches":[$patch]}"""
        }
        val result = assertNotNull(patches).single().jsonObject
        assertEquals(JsonPrimitive(false), result["use"])
        val original = Json.parseToJsonElement(patch).jsonObject
        assertEquals(original["options"], result["options"])
        assertEquals(original["compatiblePackages"], result["compatiblePackages"])
    }

    @Test fun taggedFallbackPreservesKeyedOptionsRegardlessOfVersionWrapper() {
        val location = GitLabReleaseLocation("group/project", "v1")
        val options = Json.parseToJsonElement("""{"color":{"default":"blue","values":{"Red":"red"}}}""")
        val patches = """[{"name":"Off","default":false,"options":$options}]"""
        for (metadata in listOf("""{"version":null,"patches":$patches}""", """{"patches":$patches}""", patches)) {
            val result = generatePatchListFromGitLabRepositoryFile(location, "v1") { url ->
                assertTrue(url.endsWith("ref=refs%2Ftags%2Fv1"))
                metadata
            }
            val patch = assertNotNull(result).single().jsonObject
            assertEquals(JsonPrimitive(false), patch["use"])
            assertEquals(options, patch["options"], metadata)
        }
    }

    @Test fun wrappedUnversionedListRequiresAMatchingRepositoryTag() {
        val wrapped = """{"patches":$payload}"""
        assertNotNull(parseRepositoryPatchListPayload(wrapped, "0.4.4", "v0.4.4"))
        assertNull(parseRepositoryPatchListPayload(wrapped, "0.4.4"))
        assertNull(parseRepositoryPatchListPayload(wrapped, "0.4.4", "v0.4.3"))
    }

    @Test fun gitlabFallbackSkipsMalformedUtf8AndReadsTheNextRef() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val broken = """{"version":"v2","patches":[{"name":"X"}]}""".encodeToByteArray()
        broken[broken.indexOf('X'.code.toByte())] = 0xff.toByte()
        val valid = """{"version":"v2","patches":[{"name":"Résumé"}]}""".encodeToByteArray()
        server.createContext("/") { exchange ->
            val bytes = if (exchange.requestURI.path == "/tag") broken else valid
            exchange.sendResponseHeaders(200, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
        server.start()
        try {
            val location = GitLabReleaseLocation("group/project", "v2")
            val patches = generatePatchListFromGitLabRepositoryFile(location, "v2") { url ->
                val ref = if (url.endsWith("ref=HEAD")) "branch" else "tag"
                downloadPlainText("http://127.0.0.1:${server.address.port}/$ref")
            }
            assertEquals("Résumé", assertNotNull(patches).single().jsonObject["name"]?.jsonPrimitive?.content)
        } finally {
            server.stop(0)
        }
    }

    @Test fun explicitVersionsStillNeedToMatchWhenTheTagMatches() {
        val wrapped = """{"version":"v0.4.3","patches":$payload}"""
        assertNull(parseRepositoryPatchListPayload(wrapped, "v0.4.4", "v0.4.4"))
        assertNotNull(parseRepositoryPatchListPayload(wrapped, "v0.4.3"))
    }

    @Test fun productionTaggedListRetainsThePublishersNameAndAppId() {
        val path = System.getenv("CATALOG_TAGGED_FALLBACK_AUDIT") ?: return
        val patches = assertNotNull(parseRepositoryPatchListPayload(File(path).readText(), "v0.4.4", "v0.4.4"))
        assertEquals(1, patches.size)
        val patch = patches.single().jsonObject
        assertEquals("Unlock FirePass Premium", patch.getValue("name").jsonPrimitive.content)
        assertTrue("com.findthefirellc.findthefire" in patch.getValue("compatiblePackages").jsonObject)
    }

    @Test fun recoveredTaggedMetadataIsPersistedWithoutBinaryVerification() {
        val root = createTempDirectory("tagged-fallback-").toFile()
        val folder = File(root, "demo-patch-bundles").apply { mkdir() }
        try {
            File(folder, "demo-latest-patches-bundle.json").writeText(
                """{"version":"v0.4.4","download_url":"https://example.test/patches.mpp","bundle_type":"Morphe:V1"}"""
            )
            processBundle(folder,
                extract = { _, _ -> RuntimeResult(null, "runtime_missing_dependency", "a".repeat(64), terminal = true) },
                fallback = { _, version -> parseRepositoryPatchListPayload(payload, version, "v0.4.4") })
            val record = Json.decodeFromString<ExtractionRecord>(
                File(folder, "demo-latest-extraction.json").readText())
            assertEquals("runtime_missing_dependency", record.status)
            assertEquals(1, record.fallback_patch_count)
            assertNull(record.patch_list_hash)
            val list = Json.decodeFromString<LocalPatchesFile>(
                File(folder, "demo-latest-patches-list.json").readText())
            assertEquals("v0.4.4", list.version)
            assertEquals(1, list.patches.size)
        } finally { root.deleteRecursively() }
    }
}
