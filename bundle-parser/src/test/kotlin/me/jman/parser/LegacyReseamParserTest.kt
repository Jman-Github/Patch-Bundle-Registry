package me.jman.parser

import java.io.File
import java.security.KeyPairGenerator
import java.security.MessageDigest
import java.security.Signature
import java.util.concurrent.TimeUnit
import java.util.jar.JarEntry
import java.util.jar.JarOutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream
import javax.tools.ToolProvider
import kotlin.io.path.createTempDirectory
import kotlin.test.*
import kotlinx.serialization.json.*

class LegacyReseamParserTest {
    private fun artifact(root: File, tampered: Boolean = false, laterSdk: Boolean = false,
                         empty: Boolean = false, unnamedDependency: Boolean = false,
                         oversizedClass: Boolean = false, booleanOption: Boolean = false,
                         nullableDefault: Boolean = false, exitOnce: Boolean = false): File {
        val api = File(root, "src/app/reseam/patch/ReseamPatch.java").apply {
            parentFile.mkdirs()
            writeText("""
                package app.reseam.patch;
                import java.util.List;
                public interface ReseamPatch {
                  String getName(); String getDescription(); boolean getEnabled();
                  List<Object> getCompatibleWith(); List<?> getDependencies(); List<Object> getOptions();
                }
            """.trimIndent())
        }
        val source = File(root, "src/fixture/Patches.java").apply {
            parentFile.mkdirs()
            writeText("""
                package fixture;
                import java.util.List; import app.reseam.patch.ReseamPatch;
                public class Patches {
                  private static final ReseamPatch patch = new Impl();
                  public static ReseamPatch getPatch() { return patch; }
                  private static class Impl implements ReseamPatch {
                    public String getName() { return "Old patch"; }
                    public String getDescription() { return "Historical metadata"; }
                    public boolean getEnabled() { return false; }
                    public List<Object> getCompatibleWith() { return List.of(new Compatible()); }
                    public List<String> getDependencies() { return List.of("Dependency"); }
                    public List<Object> getOptions() {
                      return List.of(new ${if (booleanOption) "Toggle" else "Option"}());
                    }
                  }
                  public static class Compatible {
                    public String getName() { return "com.older"; }
                    public List<String> getVersions() { return List.of("1.0"); }
                  }
                  public static class Option {
                    public String getKey() { return "setting"; }
                    public String getTitle() { return "Setting"; }
                    public String getDescription() { return "Old option"; }
                    public String getType() { return "String"; }
                    public String getDefaultString() { return "old-value"; }
                    public List<String> getValidValues() { return List.of("old-value"); }
                    public boolean getRequired() { return false; }
                  }
                  public static class Toggle extends Option {
                    public String getType() { return "Boolean"; }
                    public String getDefaultString() { return ""; }
                    ${if (nullableDefault) "public Boolean getDefaultBool() { return null; }"
                        else "public boolean getDefaultBool() { return false; }"}
                    public List<String> getValidValues() { return List.of(); }
                  }
                }
            """.trimIndent().let { code ->
                if (!empty) code else code
                    .replace("private static final ReseamPatch patch = new Impl();", "")
                    .replace("public static ReseamPatch getPatch() { return patch; }", "")
            }.let { code ->
                if (!laterSdk) code else code
                    .replace("public List<String> getDependencies() { return List.of(\"Dependency\"); }",
                        "public List<ReseamPatch> getDependencies() { return List.of(new Dependency()); }")
                    .replace("public static class Compatible {", """
                        private static class Dependency extends Impl {
                          public String getName() { return "Dependency"; }
                          public boolean getHidden() { return true; }
                          public List<ReseamPatch> getDependencies() { return List.of(); }
                          public List<Object> getOptions() { return List.of(); }
                        }
                        public static class Compatible {
                    """.trimIndent())
                    .replace("getType()", "getKind()")
                    .replace("getDefaultString()", "getDefault()")
            }.let { code ->
                if (!exitOnce) code else code.replace("getPatch() { return patch; }", """
                    getPatch() throws java.io.IOException {
                      if (new java.io.File(${JsonPrimitive(File(root, "first-exit").invariantSeparatorsPath)}).createNewFile())
                        System.exit(0);
                      return patch;
                    }
                """.trimIndent())
            }.let { code ->
                if (!unnamedDependency) code else code.replace(
                    "public String getName() { return \"Dependency\"; }",
                    "public String getName() { return null; }")
            })
        }
        val classes = File(root, "classes").apply { mkdirs() }
        assertEquals(0, ToolProvider.getSystemJavaCompiler().run(null, null, null,
            "-d", classes.path, api.path, source.path))
        val jar = File(root, "patches.jar")
        JarOutputStream(jar.outputStream()).use { output ->
            classes.walkTopDown().filter { it.isFile }.forEach { file ->
                output.putNextEntry(JarEntry(file.relativeTo(classes).invariantSeparatorsPath))
                output.write(file.readBytes())
                output.closeEntry()
            }
            if (oversizedClass) {
                output.putNextEntry(JarEntry("fixture/Oversized.class"))
                output.write(ByteArray(MAX_PATCH_CLASS_BYTES + 1))
                output.closeEntry()
            }
        }
        val hash = MessageDigest.getInstance("SHA-256").digest(jar.readBytes())
            .joinToString("") { "%02x".format(it) }
        val manifest = """
            [bundle]
            name = "fixture"
            author = "Example"
            description = "Old patches"
            format_version = 1
            [files]
            "patches.jar" = "$hash"
        """.trimIndent().toByteArray()
        val keys = KeyPairGenerator.getInstance("Ed25519").generateKeyPair()
        val signature = Signature.getInstance("Ed25519").run {
            initSign(keys.private); update(manifest); sign()
        }
        if (tampered) signature[0] = (signature[0].toInt() xor 1).toByte()
        return File(root, "bundle.reseam").also { file ->
            ZipOutputStream(file.outputStream()).use { zip ->
                for ((name, bytes) in mapOf("manifest.toml" to manifest,
                    "manifest.pubkey" to keys.public.encoded.takeLast(32).toByteArray(),
                    "manifest.sig" to signature, "patches.jar" to jar.readBytes())) {
                    zip.putNextEntry(ZipEntry(name)); zip.write(bytes); zip.closeEntry()
                }
            }
        }
    }

    @Test fun legacySdkExportsAreCompleteAndSigned() {
        val root = createTempDirectory("legacy-reseam-test-").toFile()
        try {
            val file = artifact(root)
            val body = inspectLegacyReseam(file, File(root, "inspection"))
            val result = parseReseamInspection(body.toString(), sha256(file), "builtin:reseam-jvm-inspector:1")
            assertEquals("verified", result.status)
            val patch = result.patches!!.single().jsonObject
            assertEquals("Old patch", patch.getValue("name").jsonPrimitive.content)
            assertFalse(patch.getValue("use").jsonPrimitive.boolean)
            assertEquals(listOf("1.0"), patch.getValue("compatiblePackages").jsonObject
                .getValue("com.older").jsonArray.map { it.jsonPrimitive.content })
            assertEquals("old-value", patch.getValue("options").jsonArray.single().jsonObject
                .getValue("default").jsonPrimitive.content)
        } finally { root.deleteRecursively() }
    }

    @Test fun typedBooleanDefaultBeatsAnEmptyStringAndReceivesFreshProof() {
        val root = createTempDirectory("legacy-reseam-boolean-").toFile()
        try {
            val file = artifact(root, booleanOption = true)
            val body = inspectLegacyReseam(file, File(root, "inspection"))
            val result = parseReseamInspection(body.toString(), sha256(file), "builtin:reseam-jvm-inspector:1")
            val option = result.patches!!.single().jsonObject.getValue("options").jsonArray.single().jsonObject
            assertEquals(JsonPrimitive(false), option["default"])
            assertEquals(5, result.completenessVersion)
        } finally { root.deleteRecursively() }
    }

    @Test fun nullableBooleanDefaultDoesNotReadTheInactiveString() {
        val root = createTempDirectory("legacy-reseam-nullable-").toFile()
        try {
            val file = artifact(root, booleanOption = true, nullableDefault = true)
            val body = inspectLegacyReseam(file, File(root, "inspection"))
            val raw = body.getValue("patches").jsonArray.single().jsonObject.getValue("options").jsonArray.single()
            assertEquals(JsonNull, raw.jsonObject["default_value"])
            val result = parseReseamInspection(body.toString(), sha256(file), "builtin:reseam-jvm-inspector:1")
            val option = result.patches!!.single().jsonObject.getValue("options").jsonArray.single().jsonObject
            assertEquals(JsonPrimitive("boolean"), option["type"])
            assertEquals(JsonNull, option["default"])
        } finally { root.deleteRecursively() }
    }

    @Test fun installedParserPassesConfiguredReaderToLegacyWorker() = checkInstalledParser(exitOnce = false)

    @Test fun legacyWorkerRestartsAfterExitZeroWithoutResponse() = checkInstalledParser(exitOnce = true)

    @Test fun legacyReaderCrashIsRetryable() = checkReaderFailure("raise SystemExit(2)")

    @Test fun legacyReaderEmptyResponseIsRetryable() = checkReaderFailure("raise SystemExit(0)")

    @Test fun missingLegacyReaderIsRetryable() = checkReaderFailure(null)

    @Test fun encryptedManifestIsRejectedByLegacyWorker() {
        val root = createTempDirectory("reseam-encrypted-").toFile()
        try {
            val file = artifact(root)
            val bytes = file.readBytes()
            // First entry is manifest.toml. Set its encryption flag in both headers.
            val view = java.nio.ByteBuffer.wrap(bytes).order(java.nio.ByteOrder.LITTLE_ENDIAN)
            val central = view.getInt(bytes.size - 6)
            assertEquals(0x02014b50, view.getInt(central))
            for (offset in listOf(6, central + 8)) bytes[offset] = (bytes[offset].toInt() or 1).toByte()
            file.writeBytes(bytes)
            val runtime = RuntimeDefinition("legacy", "Reseam", "reseam-jvm", LEGACY_RESEAM_RUNTIME, emptyList())
            val result = extractWithRuntime(file, sha256(file), runtime, InstalledRuntime(available = true),
                WorkerSettings(restart_attempts = 0), System.nanoTime() + 20_000_000_000L)
            assertTrue(result.terminal, result.toString())
            assertEquals("runtime_parsing_failure", result.status)
        } finally { root.deleteRecursively() }
    }

    private fun checkReaderFailure(script: String?) {
        val root = createTempDirectory("reseam-reader-").toFile()
        val config = File(root, "config/patcher-runtimes.json")
        val key = "catalog.runtime.config"
        val previous = System.setProperty(key, config.absolutePath)
        try {
            val file = artifact(root)
            val reader = File(root, "scripts/reseam_legacy.py")
            reader.parentFile.mkdirs()
            val runtime = RuntimeDefinition("legacy", "Reseam", "reseam-jvm", LEGACY_RESEAM_RUNTIME, emptyList())
            fun inspect() = extractWithRuntime(file, sha256(file), runtime, InstalledRuntime(available = true),
                WorkerSettings(restart_attempts = 0), System.nanoTime() + 20_000_000_000L)
            if (script != null) reader.writeText(script)
            val failure = inspect()
            assertFalse(failure.terminal, failure.toString())
            assertEquals("runtime_initialization_failure", failure.status)
            File("../scripts/reseam_legacy.py").copyTo(reader, overwrite = true)
            assertEquals("verified", inspect().status)
            file.writeText("not a ZIP")
            assertTrue(inspect().terminal)
        } finally {
            if (previous == null) System.clearProperty(key) else System.setProperty(key, previous)
            root.deleteRecursively()
        }
    }

    private fun checkInstalledParser(exitOnce: Boolean) {
        val root = createTempDirectory("installed-reseam-test-").toFile()
        try {
            val file = artifact(root, exitOnce = exitOnce)
            val config = File("../config/patcher-runtimes.json").canonicalFile
            val installed = File(root, "installed.json").apply {
                writeText("""{"reseam-jvm-legacy":{"available":true}}""")
            }
            val output = File(root, "result.json")
            val log = File(root, "parser.log")
            val parser = ProcessBuilder(
                File(System.getProperty("java.home"), "bin/java").absolutePath,
                "-Dcatalog.runtime.config=$config", "-Dcatalog.runtime.manifest=$installed",
                "-Dcatalog.diagnostics.directory=$root", "-Djava.io.tmpdir=$root",
                "-cp", "lib/*", "me.jman.parser.MainKt", "--extract-one", file.absolutePath,
                "modern", output.absolutePath, "--patch-names"
            ).directory(File("build/install/bundle-parser")).restrictWorkerEnvironment()
                .redirectErrorStream(true).redirectOutput(log).start()
            try {
                assertTrue(parser.waitFor(30, TimeUnit.SECONDS), "Installed parser timed out")
                assertEquals(0, parser.exitValue(), log.readText())
                val result = Json.parseToJsonElement(output.readText()).jsonObject
                assertEquals(exitOnce, File(root, "first-exit").isFile)
                assertEquals(JsonPrimitive("verified"), result["status"], result.toString())
                assertEquals(JsonArray(listOf(JsonPrimitive("Old patch"))), result["patch_names"])
            } finally {
                if (parser.isAlive) {
                    parser.toHandle().descendants().forEach { it.destroyForcibly() }
                    parser.destroyForcibly().waitFor(5, TimeUnit.SECONDS)
                }
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun configuredCheckoutDoesNotFallBackToAnotherCheckoutsReader() {
        val root = createTempDirectory("reseam-without-reader-").toFile()
        val key = "catalog.runtime.config"
        val previous = System.getProperty(key)
        try {
            val config = File(root, "config/patcher-runtimes.json")
            File("../config/patcher-runtimes.json").copyTo(config)
            val file = artifact(root)
            System.setProperty(key, config.absolutePath)
            val failure = assertFailsWith<IllegalStateException> {
                inspectLegacyReseam(file, File(root, "inspection"))
            }
            assertEquals("Legacy Reseam container reader is missing", failure.message)
        } finally {
            if (previous == null) System.clearProperty(key) else System.setProperty(key, previous)
            root.deleteRecursively()
        }
    }

    @Test fun laterJvmSdkRetainsObjectDependenciesAndGenericOptionDefaults() {
        val root = createTempDirectory("legacy-reseam-later-sdk-").toFile()
        try {
            val file = artifact(root, laterSdk = true)
            val body = inspectLegacyReseam(file, File(root, "inspection"))
            assertEquals(2, body.getValue("patches").jsonArray.size)
            val mapped = parseReseamInspection(body.toString(), sha256(file), "legacy").patches!!
            assertEquals(2, mapped.size)
            val patch = mapped.first { !it.jsonObject.getValue("hidden").jsonPrimitive.boolean }.jsonObject
            assertTrue(mapped.any { it.jsonObject.getValue("hidden").jsonPrimitive.boolean })
            assertEquals(listOf("Dependency"), patch.getValue("dependencies").jsonArray.map { it.jsonPrimitive.content })
            assertEquals("old-value", patch.getValue("options").jsonArray.single().jsonObject
                .getValue("default").jsonPrimitive.content)
        } finally { root.deleteRecursively() }
    }

    @Test fun unnamedLegacyObjectDependenciesReceiveStableInternalLabels() {
        val root = createTempDirectory("legacy-reseam-unnamed-").toFile()
        try {
            val file = artifact(root, laterSdk = true, unnamedDependency = true)
            val inspected = inspectLegacyReseam(file, File(root, "inspection"))
            val patches = parseReseamInspection(inspected.toString(), sha256(file), "legacy").patches!!
            val internal = patches.single { it.jsonObject["hidden"] == JsonPrimitive(true) }.jsonObject
            assertEquals(JsonNull, internal["name"])
            assertEquals("Dependency", internal["display_name"]?.jsonPrimitive?.content)
            assertEquals(2, patches.size)
        } finally { root.deleteRecursively() }
    }

    @Test fun validSignedEmptyBundleProducesVerifiedEmptyPatchList() {
        val root = createTempDirectory("legacy-reseam-empty-").toFile()
        try {
            val file = artifact(root, empty = true)
            val body = inspectLegacyReseam(file, File(root, "inspection"))
            val result = parseReseamInspection(body.toString(), sha256(file), "legacy")
            assertEquals("verified", result.status)
            assertEquals(JsonArray(emptyList()), result.patches)
        } finally { root.deleteRecursively() }
    }

    @Test fun invalidManifestSignatureCannotProduceVerifiedPatches() {
        val root = createTempDirectory("legacy-reseam-tamper-").toFile()
        try {
            assertFails {
                inspectLegacyReseam(artifact(root, true), File(root, "inspection"))
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun signedLegacyJarCannotExpandAnOversizedClassDuringInspection() {
        val root = createTempDirectory("legacy-reseam-oversized-class-").toFile()
        try {
            // The outer container remains small and correctly signed, but the
            // nested JVM ZIP entry expands past the class-inspection limit.
            val file = artifact(root, oversizedClass = true)
            val failure = assertFailsWith<IllegalArgumentException> {
                inspectLegacyReseam(file, File(root, "inspection"))
            }
            assertContains(failure.message.orEmpty(), "Patch class exceeds inspection budget")
        } finally { root.deleteRecursively() }
    }

    @Test fun cachedHistoricalReseamArtifactsAllRetainTheirPatchMetadata() {
        val manifest = System.getenv("CATALOG_RESEAM_AUDIT") ?: return
        val rows = Json.parseToJsonElement(File(manifest).readText()).jsonArray
        assertTrue(rows.isNotEmpty())
        val root = createTempDirectory("historical-reseam-test-").toFile()
        val report = mutableListOf<JsonElement>()
        try {
            for ((index, value) in rows.withIndex()) {
                val row = value.jsonObject
                val status = row.getValue("status").jsonPrimitive.content
                println("Historical Reseam ${row.getValue("version")}: ${row.getValue("url")}")
                val body = if (status == "legacy_jvm_required") {
                    inspectLegacyReseam(File(row.getValue("path").jsonPrimitive.content), File(root, "$index"))
                } else {
                    assertEquals("verified", status, row.getValue("url").jsonPrimitive.content)
                    Json.parseToJsonElement(File(row.getValue("inspection").jsonPrimitive.content).readText()).jsonObject
                }
                val expected = body.getValue("patches").jsonArray.count {
                    it.jsonObject["hidden"]?.jsonPrimitive?.booleanOrNull != true
                }
                if (status == "legacy_jvm_required") {
                    assertEquals(row.getValue("expected_patches").jsonPrimitive.int, expected,
                        row.getValue("url").jsonPrimitive.content)
                }
                val result = parseReseamInspection(body.toString(), "hash", "historical-audit")
                assertEquals("verified", result.status, row.getValue("url").jsonPrimitive.content)
                assertEquals(body.getValue("patches").jsonArray.size, result.patches?.size)
                assertEquals(body.getValue("patches").jsonArray.map { it.jsonObject["name"] },
                    result.patches!!.map { it.jsonObject["name"] }, "Publisher names must pass through unchanged")
                assertTrue(expected > 0)
                report += buildJsonObject {
                    put("url", row.getValue("url")); put("version", row.getValue("version"))
                    put("patches", result.patches!!.size); put("status", "verified")
                }
            }
            File(File(manifest).parentFile, "catalog-results.json").writeText(JsonArray(report).toString())
        } finally { root.deleteRecursively() }
    }
}
