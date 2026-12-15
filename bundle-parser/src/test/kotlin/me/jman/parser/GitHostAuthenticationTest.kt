package me.jman.parser

import java.net.URL
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class GitHostAuthenticationTest {
    @Test fun invalidScopedCredentialsNeverReachRequestHeaders() {
        for (host in listOf("github.com", "gitlab.com")) {
            for (invalid in listOf("sample\\n", "a\\rb", "a\\tb", "a\\u007fb", "a\\u2603b")) {
                val tokens = """{"$host":"$invalid"}"""
                assertTrue(gitHostHeaders(URL("https://$host/"), tokens).isEmpty(), host)
            }
        }
    }

    @Test fun invalidDownloadHeadersAndSignedUrlsStayOutOfWarnings() {
        val output = java.io.ByteArrayOutputStream()
        val saved = System.out
        try {
            System.setOut(java.io.PrintStream(output))
            downloadPlainText("http://127.0.0.1:1/file?signature=sample-query",
                mapOf("Authorization" to "Bearer sample-header\n"))
        } finally { System.setOut(saved) }
        val log = output.toString(Charsets.UTF_8)
        assertTrue("::warning::" in log)
        assertTrue("sample-header" !in log, "Invalid header disclosed in warning")
        assertTrue("sample-query" !in log, "Download query disclosed in warning")
    }

    @Test fun githubApiPrefersItsOwnTokenThenTheRepositoryScope() {
        val release = URL(ReleaseLocation("owner", "repo", "v1").metadataUrl)
        val contents = URL("https://api.github.com:443/repos/owner/repo/contents/patches-list.json?ref=v1")
        val both = """{"github.com":"test-repo","api.github.com":"test-api"}"""
        for (url in listOf(release, contents)) {
            assertTrue(gitHostHeaders(url, both)["Authorization"] == "Bearer test-api", url.path)
            for (key in listOf("github.com", "github.com:443")) {
                val scoped = """{"$key":"test-repo"}"""
                assertTrue(gitHostHeaders(url, scoped)["Authorization"] == "Bearer test-repo", "$key: ${url.path}")
            }
        }
        for (url in listOf("http://api.github.com/", "https://api.github.com:8443/",
            "https://user@api.github.com/", "https://api.github.com.example.test/")) {
            assertTrue(gitHostHeaders(URL(url), both).isEmpty(), url)
        }
    }

    @Test fun `HTTPS credentials work with either spelling of the default port`() {
        val implicit = URL("https://gitlab.com/group/repo/-/releases/v1/downloads/p.rvp")
        val explicit = URL("https://GITLAB.COM:443/api/v4/projects/group%2Frepo/releases")
        for (tokens in listOf("""{"gitlab.com":"test-only"}""", """{"gitlab.com:443":"test-only"}""")) {
            for (url in listOf(implicit, explicit)) {
                assertEquals(mapOf("PRIVATE-TOKEN" to "test-only"), gitHostHeaders(url, tokens))
            }
            assertTrue(gitHostHeaders(URL("https://gitlab.com:8443/release"), tokens).isEmpty())
            assertTrue(gitHostHeaders(URL("http://gitlab.com:443/release"), tokens).isEmpty())
            assertTrue(gitHostHeaders(URL("https://user@gitlab.com:443/release"), tokens).isEmpty())
        }
    }

    @Test fun `an exact token key wins over its default port alias`() {
        val tokens = """{"codeberg.org":"bare","codeberg.org:443":"explicit"}"""
        assertEquals("Bearer bare", gitHostHeaders(URL("https://codeberg.org/"), tokens)["Authorization"])
        assertEquals("Bearer explicit", gitHostHeaders(URL("https://codeberg.org:443/"), tokens)["Authorization"])
    }

    @Test fun `redirects retain the original credential across equivalent HTTPS authorities`() {
        val tokens = """{"gitlab.com":"bare","gitlab.com:443":"explicit"}"""
        val bare = URL("https://gitlab.com/group/repo/-/releases/v1/downloads/p.rvp")
        val explicit = URL("https://GITLAB.COM:443/api/v4/projects/group%2Frepo/packages/p.rvp")
        for ((origin, location, token) in listOf(Triple(bare, explicit, "bare"), Triple(explicit, bare, "explicit"))) {
            val headers = OriginHeaders(origin, gitHostHeaders(origin, tokens))
            val target = URL(origin, location.toExternalForm())
            assertEquals(mapOf("PRIVATE-TOKEN" to token), headers.forUrl(target))
            assertEquals(headers.forUrl(origin), headers.forUrl(URL(target, "../asset.rvp")))
            val otherOrigins = listOf(
                "https://gitlab.com:8443/asset",
                "http://gitlab.com:443/asset",
                "//downloads.example.test/asset",
                "https://g\u0131tlab.com/asset", // Dotless i is not the ASCII hostname.
                "https://user@gitlab.com/asset",
            )
            for (redirect in otherOrigins) {
                assertTrue(headers.forUrl(URL(target, redirect)).isEmpty(), redirect)
            }
        }
    }

    @Test fun `a configured nondefault port remains distinct from the default`() {
        val origin = URL("https://git.example.test:8443/releases")
        val token = mapOf("Authorization" to "Bearer test-only")
        val headers = OriginHeaders(origin, token)
        assertEquals(token, headers.forUrl(URL(origin, "/asset")))
        assertTrue(headers.forUrl(URL(origin, "https://git.example.test/asset")).isEmpty())
        assertTrue(headers.forUrl(URL(origin, "https://git.example.test:8444/asset")).isEmpty())
    }

    @Test fun `a token belongs only to its configured authority`() {
        val tokens = """{"codeberg.org":"codeberg-token"}"""
        assertEquals(mapOf("Authorization" to "Bearer codeberg-token"),
            gitHostHeaders(URL("https://codeberg.org/owner/repo/releases/download/v1/p.rvp"), tokens))
        assertTrue(gitHostHeaders(URL("http://codeberg.org/owner/repo"), tokens).isEmpty())
        assertTrue(gitHostHeaders(URL("https://downloads.example.test/p.rvp"), tokens).isEmpty())
        assertTrue(gitHostHeaders(URL("https://codeberg.org:8443/p.rvp"), tokens).isEmpty())
    }
}
