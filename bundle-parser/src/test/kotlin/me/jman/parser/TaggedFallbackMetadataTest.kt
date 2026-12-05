package me.jman.parser

import com.sun.net.httpserver.HttpServer
import java.io.File
import java.net.InetSocketAddress
import java.net.URI
import kotlinx.serialization.decodeFromString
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
