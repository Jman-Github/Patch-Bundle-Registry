package me.jman.parser

import com.sun.net.httpserver.HttpExchange
import com.sun.net.httpserver.HttpServer
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.URI
import java.net.URL
import java.nio.file.Files
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFails
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

class DownloadBoundsTest {
    private fun withProperty(name: String, value: String, action: () -> Unit) {
        val previous = System.getProperty(name)
        System.setProperty(name, value)
        try { action() } finally {
            if (previous == null) System.clearProperty(name) else System.setProperty(name, previous)
        }
    }

    private fun scriptedDownload(
        vararg replies: Pair<Int, String>, authenticated: Boolean = true, kind: String = "gitlab"
    ): List<Pair<String, String?>> {
        val requests = CopyOnWriteArrayList<Pair<String, String?>>()
        val hosts = JsonObject(mapOf("git.example.test" to JsonPrimitive(kind)))
        val tokens = if (authenticated) """{"git.example.test":"test-only"}""" else "{}"
        val credentials = gitHostHeaders(URL("https://git.example.test:443/start"), tokens, hosts)
        val output = Files.createTempFile("download-auth", ".bin").toFile()
        val expected = replies.last().second.takeIf { replies.last().first == 200 }
        try {
            downloadRequests(expected, download = { url, _ ->
                if (expected != null) {
                    downloadToFile(URL(url), output, credentials)
                    output.readText()
                } else {
                    assertFailsWith<IOException> { downloadToFile(URL(url), output, credentials) }
                    assertFalse(output.exists())
                    null
                }
            }) { origin, other ->
                val (code, body) = replies[requests.size]
                val token = requestHeaders.getFirst("PRIVATE-TOKEN") ?: requestHeaders.getFirst("Authorization")
                requests += requestURI.path to token
                when (code) {
                    200 -> sendMetadata(body)
                    302 -> redirect((if (body.startsWith("/cdn/")) other else origin) + body)
                    else -> sendResponseHeaders(code, -1)
                }
            }
            return requests
        } finally { output.delete() }
    }

    @Test fun rejectedDownloadCredentialsStayRemovedAcrossRedirects() {
        val requests = scriptedDownload(302 to "/file", 401 to "",
            302 to "/cdn/copy", 302 to "/final", 200 to "bundle")
        assertEquals(listOf(
            "/start" to "test-only", "/file" to "test-only", "/file" to null,
            "/cdn/copy" to null, "/final" to null,
        ), requests)
    }

    @Test fun onlyAnAuthenticatedUnauthorizedDownloadRetriesOnce() {
        val start = "/start"
        val sent = start to "test-only"
        assertEquals(listOf(start to "Bearer test-only", start to null),
            scriptedDownload(401 to "", 200 to "bundle", kind = "gitea"))
        assertEquals(listOf(sent, start to null), scriptedDownload(401 to "", 401 to ""))
        assertEquals(listOf(start to null), scriptedDownload(401 to "", authenticated = false))
        assertEquals(listOf(sent, "/cdn/file" to null), scriptedDownload(302 to "/cdn/file", 401 to ""))
        for (status in listOf(403, 404, 429, 500)) {
            assertEquals(listOf(sent), scriptedDownload(status to ""))
        }
    }

    @Test fun binaryResponsesEnforceDeclaredAndChunkedLimitsWithTheOriginalStatus() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                it.sendResponseHeaders(200, if (it.requestURI.path == "/declared.rvp") 5 else 0)
                it.responseBody.write("12345".toByteArray())
            }
        }
        server.start()
        val output = Files.createTempFile("download-limit", ".bin").toFile()
        try {
            withProperty("catalog.download.max_bytes", "4") {
                for (path in listOf("declared", "chunked")) {
                    val uri = URI("http://127.0.0.1:${server.address.port}/$path.rvp")
                    assertFailsWith<IllegalArgumentException> { downloadToFile(uri.toURL(), output) }
                    assertFalse(output.exists())
                    assertEquals("artifact_size_limit", extractWithRuntimes(uri, false).status)
                }
            }
        } finally { server.stop(0); output.delete() }
    }

    @Test fun oversizedFilesAreRejectedAndPartialOutputIsDeleted() {
        val input = Files.createTempFile("download-source", ".bin").toFile()
        val output = Files.createTempFile("download-target", ".bin").toFile()
        try {
            input.writeBytes(ByteArray(32))
            withProperty("catalog.download.max_bytes", "8") {
                assertFails { downloadToFile(input.toURI().toURL(), output) }
                assertFalse(output.exists())
            }
        } finally { input.delete(); output.delete() }
    }

    @Test fun continuouslyStreamingResponsesCannotBypassTheOverallDeadline() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            runCatching {
                exchange.sendResponseHeaders(200, 0)
                exchange.responseBody.use { stream ->
                    repeat(12) {
                        stream.write(1)
                        stream.flush()
                        Thread.sleep(200)
                    }
                }
            }
            exchange.close()
        }
        val output = Files.createTempFile("download-deadline", ".bin").toFile()
        server.start()
        try {
            withProperty("catalog.download.timeout_seconds", "1") {
                val started = System.nanoTime()
                assertFails { downloadToFile(URL("http://127.0.0.1:${server.address.port}/"), output) }
                assertTrue(System.nanoTime() - started < 3_000_000_000L)
                assertFalse(output.exists())
            }
        } finally { server.stop(0); output.delete() }
    }

    @Test fun metadataDeadlineCancelsTricklingHeaders() = checkDeadline("X-Slow: ")

    @Test fun metadataDeadlineCancelsBlockedChunkReads() =
        checkDeadline("Transfer-Encoding: chunked\r\n\r\n1;extension=")

    @Test fun binaryDeadlineCancelsTricklingHeadersAfterAnonymousRetry() =
        checkDeadline("X-Slow: ", binary = true)

    @Test fun binaryDeadlineClosesAPartiallyWrittenChunkedDownload() =
        checkDeadline("Transfer-Encoding: chunked\r\n\r\n1\r\nx\r\n1;extension=", binary = true)

    private fun checkDeadline(prefix: String, binary: Boolean = false) =
        withProperty(if (binary) "catalog.download.timeout_seconds" else "catalog.metadata.timeout_seconds", "1") {
            ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { server ->
                server.soTimeout = 5000
                val url = "http://127.0.0.1:${server.localPort}/"
                val file = if (binary) Files.createTempFile("download-retry", ".bin").toFile() else null
                val request = FutureTask<String?> {
                    if (file == null) downloadPlainText(url, emptyMap()) else {
                        assertFailsWith<SocketTimeoutException> {
                            downloadToFile(URL(url), file, mapOf("Authorization" to "Bearer test-only"))
                        }
                        assertFalse(file.exists())
                        null
                    }
                }
                fun readRequest(socket: Socket, authenticated: Boolean): java.io.BufferedReader {
                    socket.soTimeout = 5000
                    val input = socket.getInputStream().bufferedReader()
                    val headers = generateSequence { input.readLine() }.takeWhile { it.isNotEmpty() }.toList()
                    assertEquals(authenticated, headers.any { it.equals("Authorization: Bearer test-only", true) })
                    return input
                }
                val started = System.nanoTime()
                val client = thread(isDaemon = true) { request.run() }
                try {
                    if (binary) server.accept().use { socket ->
                        readRequest(socket, true)
                        socket.getOutputStream().write(
                            "HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".toByteArray())
                    }
                    server.accept().use { socket ->
                        val input = readRequest(socket, false)
                        val output = socket.getOutputStream()
                        output.write("HTTP/1.1 200 OK\r\n$prefix".toByteArray())
                        socket.soTimeout = 100
                        // Keep the read active past the deadline and verify the client closes the socket.
                        try {
                            while (true) {
                                output.write('x'.code)
                                output.flush()
                                try {
                                    assertEquals(-1, input.read())
                                    break
                                } catch (_: SocketTimeoutException) {
                                    assertTrue(System.nanoTime() - started < TimeUnit.SECONDS.toNanos(2),
                                        "Connection remained open beyond its deadline")
                                }
                            }
                        } catch (_: SocketException) {
                            // Cancellation can reset the connection instead of producing EOF.
                        }
                        assertNull(request.get(1, TimeUnit.SECONDS))
                        assertTrue(System.nanoTime() - started >= TimeUnit.MILLISECONDS.toNanos(750))
                    }
                } finally {
                    request.cancel(true)
                    client.join(2000)
                    file?.delete()
                }
            }
        }

    private fun downloadRequests(
        expected: String?,
        download: (String, Map<String, String>) -> String? = ::downloadPlainText,
        respond: HttpExchange.(origin: String, other: String) -> Unit,
    ): List<Pair<String, Boolean>> {
        val origin = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val other = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val base = "http://127.0.0.1:${origin.address.port}"
        val target = "http://127.0.0.1:${other.address.port}"
        val requests = CopyOnWriteArrayList<Pair<String, Boolean>>()
        try {
            for (server in listOf(origin, other)) {
                server.createContext("/") { exchange ->
                    exchange.use {
                        requests += it.requestURI.toString() to it.requestHeaders.containsKey("Authorization")
                        it.respond(base, target)
                    }
                }
                server.start()
            }
            assertEquals(expected, download("$base/start", mapOf("Authorization" to "Bearer test-only")))
            return requests
        } finally {
            origin.stop(0)
            other.stop(0)
        }
    }

    private fun HttpExchange.redirect(location: String) {
        responseHeaders.add("Location", location)
        sendResponseHeaders(302, -1)
    }

    private fun HttpExchange.sendMetadata(text: String) {
        val bytes = text.toByteArray()
        sendResponseHeaders(200, bytes.size.toLong())
        responseBody.use { it.write(bytes) }
    }

    @Test fun providerDeadlinesUseTheLatestValidFutureHeader() {
        val now = 1_000_000L
        assertEquals(now + 120, providerDeadline("0".repeat(5000) + "120", null, now))
        assertEquals(now + 120, providerDeadline("120", "9".repeat(5000), now))
        assertEquals(now + 180, providerDeadline("120", "1000180", now))
        assertEquals(now + 180, providerDeadline(Long.MAX_VALUE.toString(), "1000180", now))
        assertEquals(1_036_800L, providerDeadline("Tue, 13 Jan 1970 00:00:00 GMT", null, now))
        for (value in listOf("0", "+60", "-60", "bad", "9".repeat(5000), "Thu, 01 Jan 1970 00:00:00 GMT"))
            assertNull(providerDeadline(value, "1000000", now))
    }

    @Test fun zipDownloadSurvivesAMislabeledMediaType() {
        val output = Files.createTempFile("mislabeled-", ".rvp").toFile()
        try {
            downloadRequests("PK123", download = { url, _ ->
                downloadToFile(URL(url), output, emptyMap())
                output.readText()
            }) { _, _ ->
                responseHeaders.set("Content-Type", "text/html")
                sendMetadata("PK123")
            }
        } finally { output.delete() }
    }

    @Test fun rateLimitsWithoutDeadlinesDeferOnlyTheRespondingOrigin() {
        for (kind in listOf("busy", "malformed", "exhausted", "secondary")) {
            val requests = downloadRequests("open", download = { url, headers ->
                assertFailsWith<ProviderCooldown>(kind) {
                    downloadHttp(URL(url), ByteArrayOutputStream(), headers,
                        System.nanoTime() + TimeUnit.SECONDS.toNanos(5), 1024, "limit")
                }
                // Follow the redirect again. Only the target is cooling down.
                assertNull(downloadPlainText(url, headers))
                downloadPlainText(URL(URL(url), "/open").toString(), headers)
            }) { _, target ->
                when (requestURI.path) {
                    "/start" -> redirect("$target/file")
                    "/open" -> sendMetadata("open")
                    else -> when (kind) {
                        "busy" -> sendResponseHeaders(429, -1)
                        "malformed" -> {
                            responseHeaders.set("Retry-After", "bad")
                            sendResponseHeaders(429, -1)
                        }
                        "exhausted" -> {
                            responseHeaders.set("X-RateLimit-Remaining", "0")
                            sendResponseHeaders(403, -1)
                        }
                        else -> {
                            val body = "Secondary rate limit".toByteArray()
                            responseHeaders.set("X-RateLimit-Remaining", "4980")
                            sendResponseHeaders(403, body.size.toLong())
                            responseBody.write(body)
                        }
                    }
                }
            }
            assertEquals(listOf("/start" to true, "/file" to false, "/start" to true, "/open" to true), requests, kind)
        }
    }

    @Test fun providerCooldownIsCheckedAgainBeforeAnAnonymousRetry() {
        val handoff = Files.createTempFile("cooldowns-", ".json").toFile()
        try {
            handoff.writeText("{}")
            val requests = downloadRequests(null, download = { url, headers ->
                assertFailsWith<ProviderCooldown> {
                    downloadHttp(URL(url), ByteArrayOutputStream(), headers,
                        System.nanoTime() + TimeUnit.SECONDS.toNanos(5), 1024, "limit", cooldowns = handoff)
                }
                null
            }) { origin, _ ->
                handoff.writeText("""{"$origin":${Long.MAX_VALUE}}""")
                sendResponseHeaders(401, -1)
            }
            assertEquals(listOf("/start" to true), requests)
        } finally { handoff.delete() }
    }

    @Test fun providerCooldownKeysMatchDiscoveryOriginsAndIntegerDeadlines() {
        val handoff = Files.createTempFile("cooldowns-", ".json").toFile()
        try {
            handoff.writeText("""{"https://gitlab.com:443":${Long.MAX_VALUE},"http://[::1]:80":${Long.MAX_VALUE},
                "https://gitlab.com:8443":9223372036854775808,"http://gitlab.com:80":"${Long.MAX_VALUE}"}""")
            for (url in listOf("https://GITLAB.com/x", "https://gitlab.com:443/y", "http://[::1]/x")) {
                assertFailsWith<ProviderCooldown> { URL(url).checkProviderCooldown(handoff) }
            }
            for (url in listOf("http://gitlab.com/", "https://gitlab.com:8443/", "https://other.test/")) {
                URL(url).checkProviderCooldown(handoff)
            }
        } finally { handoff.delete() }
    }

    @Test fun metadataAuthNeverReplaysAnAnonymousRedirectTarget() {
        val requests = downloadRequests(null) { _, other ->
            if (requestURI.path == "/start") redirect("$other/private") else sendResponseHeaders(401, -1)
        }
        assertEquals(listOf("/start" to true, "/private" to false), requests)
    }

    @Test fun metadataAuthStaysRemovedOnReturnToTheOrigin() = checkAuthOnReturn(::downloadPlainText)

    @Test fun binaryAuthStaysRemovedOnReturnToTheOrigin() = checkAuthOnReturn { url, headers ->
        val output = Files.createTempFile("download-redirect", ".bin").toFile()
        try {
            downloadToFile(URL(url), output, headers)
            output.readText()
        } finally { output.delete() }
    }

    private fun checkAuthOnReturn(download: (String, Map<String, String>) -> String?) {
        val requests = downloadRequests("public", download) { origin, other ->
            when (requestURI.path) {
                "/start" -> redirect("/same")
                "/same" -> redirect("$other/copy")
                "/copy" -> redirect("$origin/final")
                else -> sendMetadata("public")
            }
        }
        assertEquals(listOf("/start" to true, "/same" to true, "/copy" to false, "/final" to false), requests)
    }

    @Test fun metadataAuthRetriesOnlyTheRejectedHopOnce() {
        val requests = downloadRequests(null) { origin, other ->
            when (requestURI.path) {
                "/start" -> redirect("/file?ref=v1")
                "/file" -> if (requestHeaders.containsKey("Authorization")) sendResponseHeaders(401, -1)
                    else redirect("$other/copy")
                "/copy" -> redirect("$origin/final")
                else -> sendResponseHeaders(401, -1)
            }
        }
        assertEquals(listOf(
            "/start" to true, "/file?ref=v1" to true, "/file?ref=v1" to false,
            "/copy" to false, "/final" to false,
        ), requests)
    }

    @Test fun metadataAuthRetrySharesTheOriginalDeadline() = withProperty("catalog.metadata.timeout_seconds", "1") {
        val requests = downloadRequests(null) { _, _ ->
            if (requestHeaders.containsKey("Authorization")) {
                Thread.sleep(450)
                sendResponseHeaders(401, -1)
            } else {
                Thread.sleep(750)
                sendMetadata("public")
            }
        }
        assertEquals(listOf("/start" to true, "/start" to false), requests)
    }

    @Test fun metadataAuthRetryNeitherConsumesNorResetsTheRedirectBudget() {
        for (last in 9..10) {
            val requests = downloadRequests(if (last == 9) "public" else null) { _, _ ->
                val hop = requestURI.path.removePrefix("/").toIntOrNull() ?: 0
                when {
                    hop == 9 && requestHeaders.containsKey("Authorization") -> sendResponseHeaders(401, -1)
                    hop == last -> sendMetadata("public")
                    else -> redirect("/${hop + 1}")
                }
            }
            assertEquals(11, requests.size)
            assertEquals(listOf("/9" to true, "/9" to false), requests.takeLast(2))
        }
    }

    @Test fun metadataAuthKeepsStatusSizeAndRedirectRestrictions() {
        for (status in listOf(403, 404, 429, 500)) {
            val requests = downloadRequests(null) { _, _ -> sendResponseHeaders(status, -1) }
            assertEquals(listOf("/start" to true), requests)
        }
        withProperty("catalog.metadata.max_bytes", "4") {
            val requests = downloadRequests(null) { _, _ ->
                if (requestHeaders.containsKey("Authorization")) sendResponseHeaders(401, -1) else sendMetadata("12345")
            }
            assertEquals(listOf("/start" to true, "/start" to false), requests)
        }
        val requests = downloadRequests(null) { origin, _ -> redirect(origin.replace("://", "://user@") + "/file") }
        assertEquals(listOf("/start" to true), requests)
    }

    @Test fun metadataRedirectsShareOneDeadline() {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val reachedTarget = AtomicBoolean()
        server.createContext("/start") { exchange ->
            exchange.use {
                Thread.sleep(500)
                it.responseHeaders.add("Location", "/target")
                it.sendResponseHeaders(307, -1)
            }
        }
        server.createContext("/target") { exchange ->
            exchange.use {
                reachedTarget.set(true)
                it.sendResponseHeaders(200, 1)
                Thread.sleep(750)
                it.responseBody.write('x'.code)
            }
        }
        server.start()
        try {
            withProperty("catalog.metadata.timeout_seconds", "1") {
                assertNull(downloadPlainText("http://127.0.0.1:${server.address.port}/start", emptyMap()))
                assertTrue(reachedTarget.get())
            }
        } finally { server.stop(0) }
    }

    @Test fun metadataChecksDeclaredAndChunkedSizesAndKeepsCredentialsOnOrigin() {
        val origin = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val destination = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val target = "http://127.0.0.1:${destination.address.port}"
        origin.createContext("/") { exchange ->
            exchange.use {
                val location = when (it.requestURI.path) {
                    "/start" -> "/same"
                    // Spell the same port differently without binding a privileged default port.
                    "/same" -> "http://127.0.0.1:0${origin.address.port}/canonical"
                    else -> "$target/exact"
                }
                if (it.requestHeaders.getFirst("PRIVATE-TOKEN") == "test-only") it.responseHeaders.add("Location", location)
                it.sendResponseHeaders(302, -1)
            }
        }
        destination.createContext("/") { exchange ->
            exchange.use {
                val path = it.requestURI.path
                val body = if (path == "/exact") "1234" else "12345"
                val status = if (it.requestHeaders.containsKey("PRIVATE-TOKEN")) 403 else 200
                it.sendResponseHeaders(status, if (path == "/declared") body.length.toLong() else 0L)
                it.responseBody.write(body.toByteArray())
            }
        }
        origin.start()
        destination.start()
        try {
            withProperty("catalog.metadata.max_bytes", "4") {
                val url = "http://127.0.0.1:${origin.address.port}/start"
                assertEquals("1234", downloadPlainText(url, mapOf("PRIVATE-TOKEN" to "test-only")))
                assertNull(downloadPlainText("$target/declared", emptyMap()))
                assertNull(downloadPlainText("$target/chunked", emptyMap()))
            }
        } finally {
            origin.stop(0)
            destination.stop(0)
        }
    }

    @Test fun retainedDiagnosticsRemoveTokensAndUrlCredentials() {
        val safe = sanitizedWorkerLog("Bearer private-token\nhttps://user:password@example.test/file?token=secret\n::warning::hello")
        assertFalse(safe.contains("private-token"))
        assertFalse(safe.contains("user:password"))
        assertFalse(safe.contains("?token"))
        assertFalse(safe.contains("::warning::"))
        assertTrue(safe.contains("example.test/file"))
        val configured = sanitizedWorkerLog("raw-secret Basic encoded-credential",
            mapOf("GIT_HOST_TOKENS" to """{"host":"raw-secret"}"""))
        assertFalse(configured.contains("raw-secret"))
        assertFalse(configured.contains("encoded-credential"))
    }
}
