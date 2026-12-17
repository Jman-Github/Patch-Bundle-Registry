package me.jman.parser

import java.io.File
import java.io.IOException
import kotlin.io.path.createTempDirectory
import kotlin.test.*

class BundleSupportTest {
    @Test fun rejectedSupportRedirectIsNotAnInvalidPin() {
        val root = createTempDirectory("support-redirect-").toFile()
        try {
            val hash = "a".repeat(64)
            val bytes = "dependency".encodeToByteArray()
            fun config(url: String) = RuntimeConfiguration(WorkerSettings(), emptyList(), bundle_support = listOf(
                BundleSupport(listOf(hash), listOf(RuntimeExecutable(url, sha256(bytes))))
            ))
            val valid = config("https://example.test/base.rvp")
            val problem = assertFailsWith<IOException> {
                supportArtifacts(valid, hash, ExtractionBudget().deadline, root) { _, file ->
                    file.writeText("partial")
                    throw IllegalArgumentException("Refusing HTTPS downgrade redirect")
                }
            }
            assertIs<IllegalArgumentException>(problem.cause)
            assertTrue(root.walk().none { it.isFile })
            assertFailsWith<IllegalArgumentException> {
                supportArtifacts(config("http://example.test/base.rvp"), hash, root) { _, _ -> fail("insecure pin") }
            }
            assertFailsWith<ProviderCooldown> {
                supportArtifacts(valid, hash, root) { _, _ -> throw ProviderCooldown("https://example.test") }
            }
            val retry = supportArtifacts(valid, hash, root) { _, file -> file.writeBytes(bytes) }
            assertEquals(sha256(bytes), sha256(retry.single()))
        } finally { root.deleteRecursively() }
    }

    @Test fun pinnedCompilerDependenciesAreHashedCachedAndRestrictedToTheirArtifacts() {
        val root = createTempDirectory("bundle-support").toFile()
        try {
            val bytes = File(root,"bytes").apply { writeText("verified compiler dependency") }
            val hash = sha256(bytes)
            val config = RuntimeConfiguration(WorkerSettings(),emptyList(),bundle_support=listOf(
                BundleSupport(listOf("a".repeat(64)),listOf(RuntimeExecutable("https://example.test/base.rvp",hash)))
            ))
            var calls = 0
            val downloader: (java.net.URL,File) -> Unit = { _, file -> calls++; file.writeBytes(bytes.readBytes()) }
            assertTrue(supportArtifacts(config,"b".repeat(64),root,downloader).isEmpty())
            val first = supportArtifacts(config,"a".repeat(64),root,downloader).single()
            assertEquals(hash,sha256(first))
            assertEquals(first,supportArtifacts(config,"a".repeat(64),root,downloader).single())
            assertEquals(1,calls)
            first.writeText("corrupt cache")
            assertFailsWith<IOException> {
                supportArtifacts(config,"a".repeat(64),root) { _, file -> file.writeText("incorrect bytes") }
            }
            assertEquals(hash,sha256(supportArtifacts(config,"a".repeat(64),root,downloader).single()))
        } finally {root.deleteRecursively()}
    }
}


class CompilerDependencySampleTest {
    @Test fun missingCompileOnlyDependencyCanBeRecoveredFromPinnedSupport() {
        val path = System.getenv("CATALOG_VOICEOVER_ARTIFACT") ?: return
        val artifact = File(path)
        val config = kotlinx.serialization.json.Json { ignoreUnknownKeys = true }
            .decodeFromString<RuntimeConfiguration>(
                File(catalogProjectRoot(), "config/patcher-runtimes.json").readText())
        val support = supportArtifacts(config, sha256(artifact))
        assertTrue(support.isNotEmpty())
        val result = extractWithRuntimes(artifact.toURI(), false, "ReVanced:v22")
        assertEquals("verified", result.status, result.attempts.toString())
        assertEquals(3, result.patches!!.size)
        assertTrue(isUsablePatchArray(result.patches!!))
    }
}
