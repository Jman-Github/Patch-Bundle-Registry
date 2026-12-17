package me.jman.parser

import java.io.File
import java.util.jar.JarEntry
import java.util.jar.JarFile
import java.util.jar.JarOutputStream
import javax.tools.ToolProvider
import kotlin.io.path.createTempDirectory
import kotlin.test.*
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.*

class RuntimeLoaderTest {
    @Test fun inspectionWorkersDoNotInheritRefreshCredentialsOrWorkflowCommands() {
        val builder = ProcessBuilder("java")
        val env = builder.environment()
        env.clear()
        env["Path"] = "bin"
        env["PYTHON"] = "python3"
        env["SystemRoot"] = "Windows"
        for (key in listOf("GH_PAT", "GIT_HOST_TOKENS", "CLOUDFLARE_API_TOKEN", "R2_SECRET_ACCESS_KEY",
            "GITHUB_OUTPUT", "GITHUB_ENV", "JAVA_TOOL_OPTIONS", "NEW_PROVIDER_CREDENTIAL")) {
            env[key] = "not-for-worker"
        }
        builder.restrictWorkerEnvironment()
        assertEquals(setOf("bin", "python3", "Windows"), env.values.toSet())
    }

    @Test fun selectedRuntimeOwnsKotlinReflectionAndItsInterfaces() {
        val stdlib = Unit::class.java.protectionDomain.codeSource.location
        ChildFirstRuntimeClassLoader(arrayOf(stdlib), false, javaClass.classLoader).use { loader ->
            for (name in listOf("kotlin.jvm.internal.Reflection", "kotlin.reflect.KClass")) {
                assertSame(loader, loader.loadClass(name).classLoader, name)
            }
            assertSame(Function1::class.java, loader.loadClass("kotlin.jvm.functions.Function1"))
            assertSame(Function2::class.java, loader.loadClass("kotlin.jvm.functions.Function2"))
        }
    }

    @Test fun legacyFacadeKeepsTheFingerprintOverloadInTheRuntimeNamespace() = withRuntime(
        "app/revanced/patcher/FingerprintKt.java",
        """package app.revanced.patcher;
           public class FingerprintKt {}
           class Fingerprint {
             Fingerprint(Integer flags, String returns, java.util.List<?> parameters, java.util.List<?> opcodes,
                         java.util.List<?> strings, kotlin.jvm.functions.Function2<?, ?, ?> custom, int threshold) {}
           }
           class FingerprintBuilder {
             FingerprintBuilder(int threshold) {}
             Fingerprint build() { return new Fingerprint(null, null, null, null, null, null, 0); }
           }"""
    ) { jar, artifact ->
        val stdlib = File(Unit::class.java.protectionDomain.codeSource.location.toURI())
        for (legacy in listOf(false, true)) {
            withRuntimeLoader(listOf(jar, stdlib), artifact, legacy) { loader ->
                val facade = loader.loadClass("app.revanced.patcher.FingerprintKt")
                val block = loader.loadClass("kotlin.jvm.functions.Function1")
                if (!legacy) {
                    assertFailsWith<NoSuchMethodException> { facade.getMethod("fingerprint", block) }
                } else {
                    val method = facade.getMethod("fingerprint", block)
                    assertSame(loader.loadClass("app.revanced.patcher.Fingerprint"), method.returnType)
                    val callback = java.lang.reflect.Proxy.newProxyInstance(loader, arrayOf(block)) { _, _, args ->
                        val builder = args[0]
                        val filter = loader.loadClass("app.revanced.patcher.InstructionFilter")
                        val filters = java.lang.reflect.Array.newInstance(filter, 1)
                        val location = loader.loadClass("app.revanced.patcher.InstructionLocation")
                        val first = loader.loadClass("app.revanced.patcher.InstructionLocation\$MatchFirst")
                        val string = loader.loadClass("app.revanced.patcher.InstructionFilterKt")
                            .getMethod("string", String::class.java, location)
                        java.lang.reflect.Array.set(filters, 0, string.invoke(null, "hello", first.getConstructor().newInstance()))
                        builder.javaClass.getMethod("instructions", filters.javaClass).invoke(builder, filters)
                        assertSame(facade.classLoader, builder.javaClass.classLoader)
                        assertSame(facade.classLoader, filter.classLoader)
                        null
                    }
                    assertSame(method.returnType, method.invoke(null, callback).javaClass)
                }
            }
        }
    }

    @Test fun legacySmaliPreservesGuavaDescriptorsAlongsideTheListConstructor() = withRuntime(
        "com/android/tools/smali/dexlib2/immutable/reference/ImmutableMethodReference.java",
        """package com.android.tools.smali.dexlib2.immutable.reference;
           import com.google.common.collect.ImmutableList;
           public class ImmutableMethodReference implements MethodReference {
               private final ImmutableList<String> types;
               public ImmutableMethodReference(String owner, String name, Iterable<? extends CharSequence> args, String result) {
                   types = new ImmutableList<>();
                   if (args != null) for (CharSequence arg : args) types.add(arg.toString());
               }
               public ImmutableMethodReference(String owner, String name, ImmutableList<String> args, String result) {
                   types = args;
               }
               public ImmutableList<String> getParameterTypes() { return types; }
           }
           interface MethodReference { java.util.List<String> getParameterTypes(); }""",
        extraSources = mapOf(
            "com/google/common/collect/ImmutableList.java" to """package com.google.common.collect;
                public class ImmutableList<E> extends java.util.ArrayList<E> {}""",
            "fixture/LegacyCaller.java" to """package fixture;
                import com.android.tools.smali.dexlib2.immutable.reference.ImmutableMethodReference;
                import com.google.common.collect.ImmutableList;
                public class LegacyCaller {
                    public static boolean links() {
                        ImmutableList<String> args = new ImmutableList<>();
                        return new ImmutableMethodReference("LExample;", "run", args, "V").getParameterTypes() == args;
                    }
                }"""
        )
    ) { jar, artifact ->
        for (legacy in listOf(false, true)) {
            withRuntimeLoader(listOf(jar), artifact, legacy) { loader ->
                val name = "com.android.tools.smali.dexlib2.immutable.reference.ImmutableMethodReference"
                val reference = loader.loadClass(name)
                assertSame(loader.parent, reference.classLoader)
                assertEquals(true, loader.loadClass("fixture.LegacyCaller").getMethod("links").invoke(null))
                val getters = reference.declaredMethods.filter { it.name == "getParameterTypes" }
                assertEquals(setOf(List::class.java, loader.loadClass("com.google.common.collect.ImmutableList")),
                    getters.map { it.returnType }.toSet())
                val string = String::class.java
                if (legacy) {
                    val constructor = reference.getConstructor(string, string, List::class.java, string)
                    val input = mutableListOf<CharSequence>(StringBuilder("I"), "Z")
                    val value = constructor.newInstance("LExample;", "run", input, "V")
                    input.clear()
                    for (getter in getters) {
                        assertEquals(listOf("I", "Z"), getter.invoke(value))
                        assertEquals(emptyList<String>(), getter.invoke(constructor.newInstance("LExample;", "run", null, "V")))
                    }
                } else {
                    assertFailsWith<NoSuchMethodException> { reference.getConstructor(string, string, List::class.java, string) }
                }
            }
        }
    }

    @Test fun legacyLoaderKeepsANativeSmaliListConstructor() = withRuntime(
        "com/android/tools/smali/dexlib2/immutable/reference/ImmutableMethodReference.java",
        """package com.android.tools.smali.dexlib2.immutable.reference;
           public class ImmutableMethodReference {
               public ImmutableMethodReference(String owner, String name, Iterable<?> args, String result) {
                   throw new AssertionError("Native List constructor was bypassed");
               }
               public ImmutableMethodReference(String owner, String name, java.util.List<?> args, String result) {}
               public String getName() { return "native"; }
           }"""
    ) { jar, artifact ->
        withRuntimeLoader(listOf(jar), artifact, true) { loader ->
            val name = "com.android.tools.smali.dexlib2.immutable.reference.ImmutableMethodReference"
            val reference = loader.loadClass(name)
            val string = String::class.java
            val value = reference.getConstructor(string, string, List::class.java, string)
                .newInstance("LExample;", "run", null, "V")
            assertEquals("native", reference.getMethod("getName").invoke(value))
            assertEquals(jar.toURI(), reference.protectionDomain.codeSource.location.toURI())
        }
    }

    @Test fun legacySmaliUsesTheStandaloneImplementationOnlyWhenTheClassIsMissing() = withRuntime(
        "com/google/common/collect/ImmutableList.java",
        """package com.google.common.collect;
           public abstract class ImmutableList<E> extends java.util.AbstractList<E> {}""",
        extraSources = mapOf(
            "com/android/tools/smali/dexlib2/immutable/util/CharSequenceConverter.java" to """
                package com.android.tools.smali.dexlib2.immutable.util;
                public class CharSequenceConverter {
                    public static com.google.common.collect.ImmutableList<String> immutableStringList(Iterable<?> items) {
                        throw new AssertionError();
                    }
                }""",
            "com/android/tools/smali/util/ImmutableUtils.java" to """package com.android.tools.smali.util;
                import com.google.common.collect.ImmutableList;
                public class ImmutableUtils {
                    public static <T> ImmutableList<T> nullToEmptyList(ImmutableList<T> items) { throw new AssertionError(); }
                }"""
        )
    ) { jar, artifact ->
        withRuntimeLoader(listOf(jar), artifact, true) { loader ->
            val reference = loader.loadClass("com.android.tools.smali.dexlib2.immutable.reference.ImmutableMethodReference")
            assertSame(loader.parent, reference.classLoader)
            for (parameterType in listOf(List::class.java, Iterable::class.java)) {
                val constructor = reference.getConstructor(String::class.java, String::class.java, parameterType, String::class.java)
                val input = mutableListOf<CharSequence>(StringBuilder("I"), "Z")
                val value = constructor.newInstance("LExample;", "run", input, "V")
                input.clear()
                assertEquals("run", reference.getMethod("getName").invoke(value))
                val types = reference.getMethod("getParameterTypes")
                assertEquals(listOf("I", "Z"), types.invoke(value))
                assertEquals(emptyList<String>(), types.invoke(constructor.newInstance("LExample;", "run", null, "V")))
            }
        }
    }

    @Test fun nestedJarLoaderSharesRuntimeButCannotFindBundleInSystemLoader() = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java",
        """package app.revanced.patcher.patch;
           public class PatchKt {
             public static java.util.List<Patch> loadPatchesFromJar(java.util.Set<java.io.File> files) throws Exception {
               if (ClassLoader.getSystemResource("fixture/BundleMarker.class") != null)
                 throw new AssertionError("Bundle leaked into system loader");
               java.net.URL url = files.iterator().next().toURI().toURL();
               try (var nested = new java.net.URLClassLoader(new java.net.URL[]{url})) {
                 nested.loadClass("fixture.BundleMarker");
                 if (nested.loadClass(Patch.class.getName()) != Patch.class)
                   throw new AssertionError("Duplicate runtime");
                 return java.util.List.of(new Patch());
               }
             }
           }"""
    ) { jar, artifact ->
        checkPatch(runWorker(jar, artifact, "revanced-legacy").jsonArray)
    }

    @Test fun failedInspectionRestoresTheThreadContextLoader() {
        val thread = Thread.currentThread()
        val previous = thread.contextClassLoader
        val fixture = File(Unit::class.java.protectionDomain.codeSource.location.toURI())
        assertFailsWith<IllegalStateException> {
            withRuntimeLoader(emptyList(), fixture, false) { error("Inspection failed") }
        }
        assertSame(previous, thread.contextClassLoader)
    }

    @Test fun revancedJarLoaderInitializesNamedExportsOnce() = checkNamedExport("revanced-legacy")

    @Test fun morpheJarLoaderInitializesNamedExportsOnce() = checkNamedExport("morphe")

    @Test fun omittedIdenticalNamedExportStillFails() = checkNamedExport("revanced-legacy", omitFirst = true)

    @Test fun sameNameGettersRequireBothDescriptors() = checkExportDescriptors(method = true)

    @Test fun sameNameFieldsRequireBothDescriptors() = checkExportDescriptors(method = false)

    @Test fun publicPatchGetterDoesNotResolvePrivateAndroidMethods() = checkPrivateSignature(method = true)

    @Test fun publicPatchFieldDoesNotResolvePrivateAndroidFields() = checkPrivateSignature(method = false)

    private fun checkPrivateSignature(method: Boolean) = withRuntime(
        "fixture/AndroidOnly.java", "package fixture; public class AndroidOnly {}",
        extraSources = mapOf("fixture/Exports.java" to """package fixture;
            import app.revanced.patcher.patch.Patch;
            public class Exports {
              ${if (method) "private static AndroidOnly unused() { return null; } public static Patch named() { return new Patch(); }"
                else "private static AndroidOnly unused; public static final Patch named = new Patch();"}
            }""")
    ) { jar, artifact ->
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/Exports.class"))
            it.write(File(jar.parentFile, "classes/fixture/Exports.class").readBytes())
        }
        withRuntimeLoader(listOf(jar), artifact, false) { loader ->
            val owner = loader.loadClass("fixture.Exports")
            val patch = if (method) owner.getMethod("named").invoke(null) else owner.getField("named").get(null)
            val result = completePatchMetadata(artifact, loader, "app/revanced/patcher", listOf(patch)) {
                buildJsonObject { put("name", "Visible") }
            }
            assertEquals(1, result.size)
        }
    }

    private fun checkExportDescriptors(method: Boolean) = withRuntime(
        "app/revanced/patcher/patch/Child.java",
        "package app.revanced.patcher.patch; public class Child extends Patch {}",
        extraSources = mapOf("fixture/Exports.java" to """package fixture;
            import app.revanced.patcher.patch.*;
            public class Exports {
              private static final Patch a = new Patch();
              private static final Child b = new Child();
              ${if (method) "public static Patch shared() { return a; } public static Child second() { return b; }"
                else "public static final Patch shared = a; public static final Child second = b;"}
            }""")
    ) { jar, artifact ->
        // Java forbids these overloads in source, but the JVM permits both descriptors.
        val bytes = File(jar.parentFile, "classes/fixture/Exports.class").readBytes()
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/Exports.class"))
            it.write(bytes.toString(Charsets.ISO_8859_1).replace("second", "shared").toByteArray(Charsets.ISO_8859_1))
        }
        withRuntimeLoader(listOf(jar), artifact, false) { loader ->
            val owner = loader.loadClass("fixture.Exports")
            val both = if (method) owner.declaredMethods.filter { it.name == "shared" }.map { it.invoke(null) }
                else owner.declaredFields.filter { it.name == "shared" }.map { it.get(null) }
            assertEquals(2, both.size)
            fun inspect(loaded: List<Any>) = completePatchMetadata(artifact, loader, "app/revanced/patcher", loaded) {
                buildJsonObject { put("name", it.javaClass.name) }
            }
            assertEquals(2, inspect(both).size)
            for (one in both) assertFailsWith<IncompletePatchInventory> { inspect(listOf(one)) }
        }
    }

    private fun checkNamedExport(loader: String, omitFirst: Boolean = false) {
        val namespace = if (loader == "morphe") "app.morphe.patcher.patch" else "app.revanced.patcher.patch"
        withRuntime(
            "${namespace.replace('.', '/')}/PatchKt.java",
            """package $namespace;
               public class PatchKt {
                 public static java.util.List<Patch> loadPatchesFromJar(java.util.Set<java.io.File> files) throws Exception {
                   return new PatchLoader.Jar(files);
                 }
               }
               class PatchLoader {
                 static class Jar extends java.util.ArrayList<Patch> {
                   Jar(java.util.Set<java.io.File> files) throws Exception {
                     var url = files.iterator().next().toURI().toURL();
                     try (var nested = new java.net.URLClassLoader(new java.net.URL[]{url})) {
                       add((Patch) nested.loadClass("fixture.Exports").getField("named").get(null));
                       if (nested.getResource("fixture/private.txt") == null ||
                           ClassLoader.getSystemResource("fixture/Exports.class") != null ||
                           ClassLoader.getSystemResources("fixture/private.txt").hasMoreElements())
                         throw new AssertionError("Wrong bundle resource visibility");
                       try {
                         ClassLoader.getSystemClassLoader().loadClass("fixture.Exports");
                         throw new AssertionError("Bundle class leaked into system loader");
                       } catch (ClassNotFoundException expected) {}
                     }
                   }
                 }
               }""",
            patchSource = """package $namespace;
                public class Patch {
                  private final String value;
                  public Patch(String value) { this.value = value; }
                  public String getName() { return "Named export"; }
                  public java.util.List<Option> getOptions() { return java.util.List.of(new Option()); }
                  public class Option {
                    public String getKey() { return "id"; }
                    public String getDefault() { return value; }
                  }
                }""",
            extraSources = mapOf("fixture/Exports.java" to """package fixture;
                import $namespace.Patch;
                public class Exports {
                  private static final String ID = java.util.UUID.randomUUID().toString();
                  static { System.out.println("Initialized " + ID); }
                  ${if (omitFirst) "public static final Patch omitted = new Patch(ID);" else ""}
                  public static final Patch named = new Patch(ID);
                  public static final Patch alias = named;
                }""")
        ) { jar, artifact ->
            val result = runWorker(jar, artifact, loader, if (omitFirst) 2 else 0)
            val initializations = File(jar.parentFile, "worker.log").readLines().filter { it.startsWith("Initialized ") }
            assertEquals(1, initializations.size)
            if (omitFirst) {
                assertEquals(JsonPrimitive("incomplete_patch_inventory"), result.jsonObject["failure_kind"])
            } else {
                val patch = result.jsonArray.single().jsonObject
                assertEquals(JsonPrimitive("Named export"), patch["name"])
                val id = patch.getValue("options").jsonArray.single().jsonObject.getValue("default").jsonPrimitive.content
                assertEquals(id, java.util.UUID.fromString(id).toString())
                assertEquals("Initialized $id", initializations.single())
            }
        }
    }

    private fun runWorker(jar: File, artifact: File, loader: String, expectedExit: Int = 0): JsonElement {
        val output = File(jar.parentFile, "patches.json")
        val log = File(jar.parentFile, "worker.log")
        val worker = ProcessBuilder(
            File(System.getProperty("java.home"), "bin/java").absolutePath,
            *runtimeLoaderArguments(loader, jar.absolutePath).toTypedArray(),
            "-cp", File("build/install/bundle-parser/lib/*").absolutePath,
            "me.jman.parser.MainKt", "--runtime-worker", loader, artifact.path, output.path
        ).directory(jar.parentFile).restrictWorkerEnvironment().redirectErrorStream(true).redirectOutput(log).start()
        try {
            assertTrue(worker.waitFor(30, java.util.concurrent.TimeUnit.SECONDS), "Worker timed out")
            assertEquals(expectedExit, worker.exitValue(), log.readText())
            return Json.parseToJsonElement(output.readText())
        } finally {
            if (worker.isAlive) worker.destroyForcibly()
        }
    }

    private fun runParser(jar: File, seconds: Int, vararg args: String, workerHome: File? = null,
                          force: Boolean = true, loaders: List<String> = listOf("revanced-modern", "revanced-modern"),
                          restarts: Int = 0, missingManifest: Boolean = false, runtimeJars: List<File> = emptyList(),
                          lastDependency: File? = null, unavailable: Set<Int> = emptySet()) {
        val root = jar.parentFile
        val config = File(root, "config/patcher-runtimes.json")
        config.parentFile.mkdirs()
        val runtimes = loaders.mapIndexed { index, loader ->
            RuntimeDefinition("test-$index", "ReVanced:v22", loader, "test:patcher:${2 - index}.0.0", emptyList())
        }
        config.writeText(buildJsonObject {
            put("worker", buildJsonObject {
                put("timeout_seconds", 12); put("bundle_timeout_seconds", seconds); put("restart_attempts", restarts)
            })
            put("runtimes", Json.encodeToJsonElement(runtimes))
        }.toString())
        val manifest = File(root, "manifest.json")
        if (!missingManifest) manifest.writeText(Json.encodeToString(runtimes.mapIndexed { index, runtime ->
            val files = listOfNotNull(runtimeJars.getOrElse(index) { jar }, lastDependency?.takeIf { index == runtimes.lastIndex })
            runtime.id to if (index in unavailable) InstalledRuntime()
                else InstalledRuntime(files.joinToString(File.pathSeparator) { it.absolutePath }, true)
        }.toMap()))
        val log = File(root, "parser.log")
        val process = ProcessBuilder(File(System.getProperty("java.home"), "bin/java").absolutePath,
            "-Dcatalog.runtime.config=$config", "-Dcatalog.runtime.manifest=$manifest",
            "-Dcatalog.worker.java_home=${workerHome ?: File(workerJavaHome())}",
            "-cp", File("build/install/bundle-parser/lib").absolutePath + File.separator + "*",
            "me.jman.parser.MainKt", *args).directory(root).restrictWorkerEnvironment().apply {
                environment()["CATALOG_FORCE"] = force.toString()
            }.redirectErrorStream(true).redirectOutput(log).start()
        try {
            assertTrue(process.waitFor(35, java.util.concurrent.TimeUnit.SECONDS), log.readText())
            assertEquals(0, process.exitValue(), log.readText())
        } finally {
            if (process.isAlive) {
                process.descendants().forEach { it.destroyForcibly() }
                process.destroyForcibly()
            }
        }
    }

    private fun countingRuntime(body: String, initializer: String = "", run: (File, File) -> Unit) = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java",
        """package app.revanced.patcher.patch;
           import java.nio.file.*;
           public class PatchKt {
             $initializer
             public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
               Path calls = Path.of("calls.txt");
               Files.writeString(calls, "x", StandardOpenOption.CREATE, StandardOpenOption.APPEND);
               $body
             }
           }""", run = run)

    private val resourceInitializer = """static {
        try { Files.readString(Path.of("resource.txt")); }
        catch (java.io.IOException e) { throw new java.io.UncheckedIOException(e); }
    }"""

    @Test fun facadeInitializationIoRetriesAfterRestoration() =
        countingRuntime("return java.util.List.of(new Patch());", resourceInitializer) { jar, artifact ->
            checkFacadeRetry(jar, artifact, "revanced-modern")
        }

    @Test fun v3InitializationIoRetriesAfterRestoration() = withRuntime(
        "app/revanced/patcher/PatchBundleLoader.java", """package app.revanced.patcher;
            import java.nio.file.*;
            public class PatchBundleLoader {
              public static class Jar extends java.util.ArrayList<Object> {
                $resourceInitializer
                public Jar(java.io.File[] files) throws Exception {
                  Files.writeString(Path.of("calls.txt"), "x", StandardOpenOption.CREATE, StandardOpenOption.APPEND);
                  add(new app.revanced.patcher.patch.Patch());
                }
              }
            }""") { jar, artifact -> checkFacadeRetry(jar, artifact, "revanced-v3") }

    private fun checkFacadeRetry(jar: File, artifact: File, loader: String) {
        val root = jar.parentFile
        val folder = File(root, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        val proof = File(folder, "demo-latest-extraction.json")
        File(folder, "demo-latest-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"${artifact.toURI()}"}""")
        fun refresh() = runParser(jar, 20, force = false, loaders = listOf(loader))
        refresh()
        val failed = assertNotNull(readExtractionRecord(proof))
        assertEquals(sha256(artifact), failed.file_hash)
        assertFalse(File(root, "calls.txt").exists())
        File(root, "resource.txt").writeText("restored")
        refresh()
        assertEquals("verified", readExtractionRecord(proof)?.status)
        assertFalse(failed.terminal)
        assertEquals("x", File(root, "calls.txt").readText())
    }

    @Test fun missingRuntimeJarRetriesAfterRestoration() = checkRuntimeRestoration(truncated = false)

    @Test fun truncatedRuntimeJarRetriesAfterRestoration() = checkRuntimeRestoration(truncated = true)

    @Test fun truncatedRuntimeFacadeRetriesAfterRestoration() = checkRuntimeRestoration(truncated = true, facade = true)

    @Test fun corruptRuntimeFacadeRetriesAfterRestoration() = checkRuntimeRestoration(truncated = false, facade = true)

    @Test fun malformedRuntimeFacadeRetriesAfterRestoration() =
        checkRuntimeRestoration(truncated = false, facade = true, invalidClass = true)

    @Test fun shortRuntimeFacadeRetriesAfterRestoration() =
        checkRuntimeRestoration(truncated = true, facade = true, invalidClass = true)

    @Test fun wrongNameRuntimeFacadeRetriesAfterRestoration() =
        checkRuntimeRestoration(truncated = false, facade = true, wrongName = true)

    private fun checkRuntimeRestoration(truncated: Boolean, facade: Boolean = false, invalidClass: Boolean = false,
                                        wrongName: Boolean = false) =
        countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        val proof = File(folder, "demo-latest-extraction.json")
        File(folder, "demo-latest-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"${artifact.toURI()}"}""")
        val saved = File(jar.parentFile, "saved.jar")
        assertTrue(jar.renameTo(saved))
        if (facade) {
            val name = "app/revanced/patcher/patch/PatchKt.class"
            JarFile(saved).use { source ->
                JarOutputStream(jar.outputStream()).use { out ->
                    for (entry in source.entries().asSequence().sortedBy { it.name != name }) {
                        out.putNextEntry(JarEntry(entry.name))
                        source.getInputStream(entry).use { input ->
                            if (wrongName && entry.name == name) {
                                source.getInputStream(source.getJarEntry(name.replace("PatchKt", "Patch"))).use { it.copyTo(out) }
                            } else if (invalidClass && entry.name == name) {
                                val bytes = input.readBytes().apply { this[0] = 0 }
                                out.write(bytes, 0, if (truncated) 4 else bytes.size)
                            } else input.copyTo(out)
                        }
                    }
                }
            }
            if (!invalidClass && !wrongName) damageFirstEntry(jar, name, truncated)
        } else if (truncated) jar.writeBytes(byteArrayOf())
        runParser(jar, 20, force = false)
        val failed = assertNotNull(readExtractionRecord(proof))
        assertFalse(failed.terminal, failed.toString())
        assertEquals(sha256(artifact), failed.file_hash)
        assertFalse(File(jar.parentFile, "calls.txt").exists())
        if (truncated || facade) assertTrue(jar.delete())
        assertTrue(saved.renameTo(jar))
        runParser(jar, 20, force = false)
        assertEquals("verified", readExtractionRecord(proof)?.status)
        assertEquals("x", File(jar.parentFile, "calls.txt").readText())
    }

    @Test fun incompleteRuntimeClasspathCannotVerifyOrPermanentlyReject() = checkRuntimeDependency(truncated = false)

    @Test fun truncatedRuntimeDependencyCannotVerifyOrPermanentlyReject() = checkRuntimeDependency(truncated = true)

    private fun checkRuntimeDependency(truncated: Boolean) =
        countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
            val missing = File(jar.parentFile, "missing.jar")
            if (truncated) missing.writeBytes(byteArrayOf())
            for (loader in listOf("morphe", "revanced-modern", "revanced-legacy", "revanced-v3")) {
                val runtime = RuntimeDefinition("one", "ReVanced:v22", loader, "test:patcher:1", emptyList())
                val installation = InstalledRuntime(jar.absolutePath + File.pathSeparator + missing.absolutePath, true)
                val result = extractWithRuntime(artifact, sha256(artifact), runtime, installation,
                    WorkerSettings(restart_attempts = 0), System.nanoTime() + 15_000_000_000L)
                assertFalse(result.terminal, "$loader: $result")
                assertNull(result.patches, loader)
            }
        }

    @Test fun duplicateAliasesKeepInitializationFailure() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        val records = listOf("latest", "stable").map { channel ->
            val url = artifact.copyTo(File(jar.parentFile, "$channel.rvp")).toURI()
            File(folder, "demo-$channel-patches-bundle.json").writeText("""{"version":"v1","download_url":"$url"}""")
            File(folder, "demo-$channel-extraction.json")
        }
        runParser(jar, 20, force = false, missingManifest = true)
        for (file in records) {
            val record = assertNotNull(readExtractionRecord(file))
            assertEquals(sha256(artifact), record.file_hash)
            assertFalse(record.terminal)
            assertEquals("runtime_initialization_failure", record.status)
        }
        runParser(jar, 20, force = false)
        for (file in records) assertEquals("verified", readExtractionRecord(file)?.status)
        assertEquals("x", File(jar.parentFile, "calls.txt").readText())
    }

    @Test fun failedBatchInspectionPreservesVerifiedSibling() =
        countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
            val root = jar.parentFile
            val dir = File(root, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
            fun add(channel: String): File {
                val url = artifact.copyTo(File(root, "$channel.rvp")).toURI()
                File(dir, "demo-$channel-patches-bundle.json").writeText("""{"version":"$channel","download_url":"$url"}""")
                return File(dir, "demo-$channel-extraction.json")
            }
            val stable = add("stable")
            runParser(jar, 20, force = false)
            val list = File(dir, "demo-stable-patches-list.json")
            val checksum = sha256(list)
            assertEquals(checksum, readExtractionRecord(stable)?.patch_list_hash)
            assertTrue(File(root, "manifest.json").delete())
            val latest = add("latest")
            runParser(jar, 20, force = false, missingManifest = true)
            val failure = assertNotNull(readExtractionRecord(latest))
            assertEquals("runtime_initialization_failure", failure.status)
            assertFalse(failure.terminal)
            val kept = assertNotNull(readExtractionRecord(stable))
            assertEquals("verified", kept.status)
            assertEquals(checksum, kept.patch_list_hash)
            assertEquals(checksum, sha256(list))
            assertEquals("x", File(root, "calls.txt").readText())
        }

    @Test fun sharedRejectionRespectsAnUnchangedSiblingPause() {
        val root = createTempDirectory("paused-sibling-").toFile()
        try {
            val dir = File(root, "demo-patch-bundles").apply { mkdir() }
            fun add(channel: String): File {
                val url = File(root, "$channel.rvp").apply { writeText("not an archive") }.toURI()
                File(dir, "demo-$channel-patches-bundle.json").writeText("""{"version":"$channel","download_url":"$url"}""")
                return File(dir, "demo-$channel-extraction.json")
            }
            val lookups = mutableListOf<String>()
            fun refresh() = ExtractionBatch().use { batch ->
                processBundle(dir, batch = batch, fallback = { _, version -> lookups += version; null })
            }
            val stable = add("stable")
            refresh()
            val original = assertNotNull(readExtractionRecord(stable))
            assertTrue(original.terminal)
            assertNotNull(original.attempted_at)
            val latest = add("latest")
            refresh()
            assertTrue(assertNotNull(readExtractionRecord(latest)).terminal)
            assertEquals(listOf("stable", "latest"), lookups)
            assertEquals(original, readExtractionRecord(stable))
        } finally { root.deleteRecursively() }
    }

    @Test fun exitFiveWithoutResponseRestartsTheRuntime() = checkWorkerExit("System.exit(5);", "verified", "xx")

    @Test fun exitThreeWithoutResponseRestartsTheRuntime() = checkWorkerExit("System.exit(3);", "verified", "xx")

    @Test fun exitTwoWithoutResponseRestartsTheRuntime() = checkWorkerExit("System.exit(2);", "verified", "xx")

    @Test fun invalidWorkerMetadataIsAnExplicitRejection() = checkWorkerExit("""
        return java.util.List.of(new Patch() {
            public String getDescription() { return String.valueOf((char)0xd800); }
        });
    """, "invalid_patch_metadata", "x", terminal = true)

    @Test fun explicitRetryableFailureDoesNotRestartTheRuntime() =
        checkWorkerExit("throw new java.io.EOFException();", "runtime_parsing_failure", "x")

    private fun checkWorkerExit(first: String, status: String, calls: String, terminal: Boolean = false) = countingRuntime("""
        if (Files.size(calls) == 1) { $first }
        return java.util.List.of(new Patch());
    """) { jar, artifact ->
        val output = File(jar.parentFile, "result.json")
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path,
            loaders = listOf("revanced-modern"), restarts = 1)
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        assertEquals(status, result.getValue("status").jsonPrimitive.content)
        assertEquals(terminal, result.getValue("terminal").jsonPrimitive.boolean)
        assertEquals(calls, File(jar.parentFile, "calls.txt").readText())
    }

    private fun malformedHybrid(artifact: File) {
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/BundleMarker.class")); it.write(fixtureJvmClass()); it.closeEntry()
            it.putNextEntry(JarEntry("classes.dex")); it.write(ByteArray(112) { 1 }); it.closeEntry()
            it.putNextEntry(JarEntry("patches.json"))
            it.write("""{"version":"v1","patches":[{"name":"Embedded"}]}""".toByteArray())
            it.closeEntry()
        }
    }

    private fun damageFirstEntry(artifact: File, name: String, truncated: Boolean) {
        // Damage only the first entry. Keep the directory and sibling entries readable.
        val data = java.nio.ByteBuffer.wrap(artifact.readBytes()).order(java.nio.ByteOrder.LITTLE_ENDIAN)
        val central = data.getInt(data.limit() - 22 + 16)
        assertEquals(0x02014b50, data.getInt(central))
        if (truncated) data.putInt(central + 20, 1)
        else data.put(30 + data.getShort(26) + data.getShort(28), 7) // Reserved deflate block type.
        artifact.writeBytes(data.array())
        java.util.jar.JarFile(artifact).use { input ->
            val error = assertFailsWith<java.io.IOException> {
                input.getInputStream(input.getJarEntry(name)).use { it.readNBytes(4) }
            }
            if (truncated) assertIs<java.io.EOFException>(error) else assertIs<java.util.zip.ZipException>(error)
        }
    }

    @Test fun truncatedJvmClassIsAnArchiveRejection() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        damageFirstEntry(artifact, "fixture/BundleMarker.class", truncated = true)
        val failure = runWorker(jar, artifact, "legacy-bytecode", expectedExit = 2)
        assertEquals("runtime_parsing_failure", failure.jsonObject.getValue("failure_kind").jsonPrimitive.content)
        val output = File(jar.parentFile, "rejection.json")
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path)
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        assertTrue(result.getValue("terminal").jsonPrimitive.boolean)
        assertEquals(2, result.getValue("attempts").jsonArray.size)
    }

    @Test fun truncatedClassReadByPatcherBeforeExportAuditIsTerminal() = countingRuntime("""
        try (var stream = loader.getResourceAsStream("fixture/BundleMarker.class")) {
          stream.readAllBytes();
        }
        return java.util.List.of(new Patch());
    """) { jar, artifact ->
        damageFirstEntry(artifact, "fixture/BundleMarker.class", truncated = true)
        val result = runWorker(jar, artifact, "revanced-modern", expectedExit = 2)
        assertContains(result.jsonObject.getValue("cause").jsonPrimitive.content, "EOFException")
        assertEquals("x", File(jar.parentFile, "calls.txt").readText())
    }

    @Test fun patcherEofRemainsRetryable() = countingRuntime("throw new java.io.EOFException();") { jar, artifact ->
        val failure = runWorker(jar, artifact, "revanced-modern", expectedExit = 5)
        assertContains(failure.jsonObject.getValue("cause").jsonPrimitive.content, "EOFException")
    }

    private fun corruptCompressedDex(hybrid: Boolean) = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("classes.dex")); it.write(ByteArray(112) { 1 }); it.closeEntry()
            if (hybrid) {
                it.putNextEntry(JarEntry("fixture/BundleMarker.class")); it.write(fixtureJvmClass()); it.closeEntry()
            }
            it.putNextEntry(JarEntry("patches.json"))
            it.write("""{"version":"v1","patches":[{"name":"Embedded"}]}""".toByteArray())
            it.closeEntry()
        }
        damageFirstEntry(artifact, "classes.dex", truncated = hybrid)
        val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        File(folder, "demo-latest-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"${artifact.toURI()}"}""")
        val proof = File(folder, "demo-latest-extraction.json")
        runParser(jar, 20, force = false)
        val result = assertNotNull(readExtractionRecord(proof))
        assertTrue(result.terminal, result.toString())
        assertEquals(sha256(artifact), result.file_hash)
        assertEquals(if (hybrid) "dex-conversion" else "artifact", result.runtime_attempts.single().runtime)
        assertEquals(1, result.fallback_patch_count)
        assertNull(result.patch_list_hash)
        assertTrue(File(folder, "demo-latest-patches-list.json").readText().contains("Embedded"))
        assertFalse(File(jar.parentFile, "calls.txt").exists())
        runParser(jar, 20, force = false)
        assertEquals(result, readExtractionRecord(proof))
    }

    @Test fun truncatedHybridDexIsRejectedWithoutRetry() = corruptCompressedDex(hybrid = true)

    @Test fun corruptDexOnlyRootStillRecoversEmbeddedMetadata() = corruptCompressedDex(hybrid = false)

    @Test fun artifactLockTimeoutStillRecoversEmbeddedMetadata() {
        val root = createTempDirectory("artifact-lock-").toFile()
        val property = "catalog.runtime.config"
        val previous = System.getProperty(property)
        val executor = java.util.concurrent.Executors.newSingleThreadExecutor()
        try {
            val config = File(root, "config.json").apply {
                writeText("""{"worker":{"bundle_timeout_seconds":1},"runtimes":[]}""")
            }
            System.setProperty(property, config.absolutePath)
            val artifact = File(root, "bundle.rvp").also(::malformedHybrid)
            val hash = sha256(artifact)
            val result = ExtractionCache.withArtifact("ReVanced:v22", hash) {
                executor.submit<RuntimeResult> {
                    extractWithRuntimes(artifact.toURI(), false, force = true, providerDigest = hash)
                }.get(10, java.util.concurrent.TimeUnit.SECONDS)
            }
            assertEquals("runtime_timeout", result.status)
            assertEquals(hash, result.hash)
            assertFalse(result.terminal)
            assertEquals(1, embeddedFallbackPatches(result.embeddedMetadata, "v1")?.size)
            assertNull(embeddedFallbackPatches(result.embeddedMetadata, "v2"))
        } finally {
            executor.shutdownNow()
            if (previous == null) System.clearProperty(property) else System.setProperty(property, previous)
            root.deleteRecursively()
        }
    }

    private fun dexFixture(root: File, body: String, name: String = "BundleMarker"): ByteArray {
        val source = File(root, "$name.smali").apply { writeText("""
            .class public Lfixture/$name;
            .super Ljava/lang/Object;
            $body
        """.trimIndent()) }
        val options = com.android.tools.smali.smali.SmaliOptions().apply {
            outputDexFile = File(root, "classes.dex").path
        }
        assertTrue(com.android.tools.smali.smali.Smali.assemble(options, source.path))
        return File(options.outputDexFile).readBytes()
    }

    @Test fun unsignedSwitchSizeIsAReaderLimitation() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        val dex = dexFixture(jar.parentFile, """
            .method public static choose(I)V
                .registers 1
                packed-switch p0, :table
                :done
                return-void
                :table
                .packed-switch 0x0
                    ${":done\n".repeat(0x8000)}
                .end packed-switch
            .end method
        """)
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("classes.dex")); it.write(dex)
        }
        val output = File(jar.parentFile, "result.json")
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, force = false)
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        val attempt = result.getValue("attempts").jsonArray.single().jsonObject
        assertEquals("dex-conversion", attempt.getValue("runtime").jsonPrimitive.content)
        assertContains(attempt.getValue("cause").jsonPrimitive.content, "NegativeArraySizeException")
        assertFalse(result.getValue("terminal").jsonPrimitive.boolean)
    }

    @Test fun unrepresentableDexConstantIsAConversionFailureNotAnArchiveRejection() =
        countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
            // DEX accepts a string that won't fit the JVM constant pool's u2 length.
            val dex = dexFixture(jar.parentFile, ".field public static final value:Ljava/lang/String; = \"${"x".repeat(65536)}\"")
            JarOutputStream(artifact.outputStream()).use {
                it.putNextEntry(JarEntry("classes.dex")); it.write(dex)
            }
            val output = File(jar.parentFile, "result.json")
            runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, force = false)
            val result = Json.parseToJsonElement(output.readText()).jsonObject
            val attempt = result.getValue("attempts").jsonArray.single().jsonObject
            assertEquals("dex-conversion", attempt.getValue("runtime").jsonPrimitive.content)
            assertContains(attempt.getValue("cause").jsonPrimitive.content, "IllegalArgumentException")
            assertFalse(result.getValue("terminal").jsonPrimitive.boolean)
            val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
            File(folder, "demo-latest-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"${artifact.toURI()}"}""")
            val logs = File(jar.parentFile, "internal/cache/extraction-diagnostics")
            fun conversions() = logs.listFiles().orEmpty().count { "dex-conversion" in it.name }
            val initial = conversions()
            repeat(2) { refresh ->
                runParser(jar, 20, force = false)
                val record = assertNotNull(readExtractionRecord(File(folder, "demo-latest-extraction.json")))
                assertFalse(record.terminal)
                assertEquals(sha256(artifact), record.file_hash)
                assertEquals("dex-conversion", record.runtime_attempts.single().runtime)
                assertEquals(initial + refresh + 1, conversions())
            }
            assertFalse(File(jar.parentFile, "calls.txt").exists())
        }

    @Test fun legacyReaderCannotVerifyOnlyTheAnnotatedHalfOfAHybrid() = checkHybridAnnotation("legacy-bytecode")

    @Test fun runtimeOwnedExportAndIndependentDexAnnotationBothSurvive() = checkHybridAnnotation("revanced-modern")

    @Test fun recreatedGetterAndIndependentDexAnnotationBothSurvive() = checkHybridAnnotation("revanced-modern", getter = true)

    @Test fun unrelatedRuntimeInstanceCannotStandInForHybridField() = checkHybridAnnotation("revanced-modern", unrelated = true)

    private fun checkHybridAnnotation(loader: String, getter: Boolean = false, unrelated: Boolean = false) = withRuntime(
        "fixture/Exports.java", """package fixture;
            import app.revanced.patcher.patch.Patch;
            public class Exports {
              ${if (getter) "public static Patch getNamed() { return new Patch(); }" else "public static final Patch named = new Patch();"}
            }""",
        extraSources = mapOf("app/revanced/patcher/patch/PatchKt.java" to """package app.revanced.patcher.patch;
            public class PatchKt {
              public static java.util.List<Object> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                Class<?> owner = loader.loadClass("fixture.Exports");
                return java.util.List.of(${when {
                    unrelated -> "new Patch()"
                    getter -> """owner.getMethod("getNamed").invoke(null)"""
                    else -> """owner.getField("named").get(null)"""
                }});
              }
            }""")
    ) { jar, artifact ->
        val dex = dexFixture(jar.parentFile, """
            .annotation runtime Lapp/revanced/patcher/patch/annotation/Patch;
                name = "Legacy"
            .end annotation
        """, "Annotated")
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/Exports.class")); it.write(File(jar.parentFile, "classes/fixture/Exports.class").readBytes())
            it.putNextEntry(JarEntry("classes.dex")); it.write(dex)
        }
        if (loader == "legacy-bytecode" || unrelated) {
            val failure = runWorker(jar, artifact, loader, expectedExit = 2)
            assertEquals("incomplete_patch_inventory", failure.jsonObject.getValue("failure_kind").jsonPrimitive.content)
        } else {
            val patches = runWorker(jar, artifact, loader).jsonArray
            assertEquals(listOf("Legacy", "Runtime patch"), patches.map { it.jsonObject.getValue("name").jsonPrimitive.content }.sorted())
        }
    }

    @Test fun v3EmptyResultCannotHideAnnotatedDexPatches() = checkV3Annotations("")

    @Test fun v3PartialClassListCannotHideAnnotatedDexPatches() = checkV3Annotations("first")

    @Test fun v3UnrelatedInstancesCannotReplaceAnnotatedDexPatches() =
        checkV3Annotations("new app.revanced.patcher.patch.Patch(), new app.revanced.patcher.patch.Patch()")

    @Test fun v3CompleteClassListVerifiesAnnotatedDexPatches() = checkV3Annotations("first, second", complete = true)

    @Test fun v3SelectedUnmarkedClassSurvivesAnnotationReconciliation() =
        checkV3Annotations("first", unmarked = true)

    private fun checkV3Annotations(returned: String, complete: Boolean = false, unmarked: Boolean = false) = withRuntime(
        "app/revanced/patcher/PatchBundleLoader.java",
        """package app.revanced.patcher;
           public class PatchBundleLoader {
             public static class Jar extends java.util.ArrayList<Object> {
               public Jar(java.io.File[] files) throws Exception {
                 ClassLoader loader = Thread.currentThread().getContextClassLoader();
                 Class<?> first = loader.loadClass("fixture.First"), second = loader.loadClass("fixture.Second");
                 addAll(java.util.List.of($returned));
               }
             }
           }"""
    ) { jar, artifact ->
        JarOutputStream(artifact.outputStream()).use { out ->
            for ((entry, name) in listOf("classes.dex" to "First", "classes2.dex" to "Second")) {
                out.putNextEntry(JarEntry(entry))
                val metadata = if (unmarked && name == "First") """
                    .annotation runtime Lapp/revanced/patcher/annotation/Description;
                        description = "First patch"
                    .end annotation
                """ else """
                    .annotation runtime Lapp/revanced/patcher/patch/annotation/Patch;
                        name = "$name"
                    .end annotation
                """
                out.write(dexFixture(jar.parentFile, metadata, name))
            }
        }
        val output = File(jar.parentFile, "result.json")
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, "--patch-names",
            loaders = listOf("revanced-v3", "legacy-bytecode"))
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        assertEquals("verified", result.getValue("status").jsonPrimitive.content, result.toString())
        assertEquals(2, result.getValue("patch_count").jsonPrimitive.int, result.toString())
        assertEquals(if (complete || unmarked) "test:patcher:2.0.0" else "test:patcher:1.0.0",
            result.getValue("runtime").jsonPrimitive.content, result.toString())
        assertEquals(setOf(if (unmarked) null else "First", "Second"),
            result.getValue("patch_names").jsonArray.map { it.jsonPrimitive.contentOrNull }.toSet())
    }

    @Test fun annotationReaderAcceptsRuntimeSubtypeSingleton() = checkLegacySingleton(false)

    @Test fun annotationReaderRejectsSeparateRuntimeSubtypeExport() = checkLegacySingleton(true)

    @Test fun v3OmittedSingletonCannotHideItsAnnotationName() = checkLegacySingleton(false, loadFirst = false)

    @Test fun v3UnnamedSingletonCannotHideItsAnnotationName() = checkLegacySingleton(false, loadFirst = true)

    @Test fun v3AnnotationRepairKeepsUnmarkedInstance() =
        checkLegacySingleton(false, loadFirst = true, unmarked = true)

    @Test fun v3MissingAnnotationKeepsUnmarkedInstance() =
        checkLegacySingleton(false, loadFirst = false, unmarked = true)

    @Test fun v3OmittedAnnotationKeepsReturnedSingletonMetadata() =
        checkLegacySingleton(false, loadFirst = true, omitSecond = true)

    @Test fun v3OmittedNamedSingletonRequiresCompleteLoader() =
        checkLegacySingleton(false, loadFirst = false, unmarked = true, named = true)

    @Test fun v3AnnotationCannotRenameRuntimePatch() =
        checkLegacySingleton(false, loadFirst = true, named = true, annotationName = "Other")

    @Test fun v3ReturnedSingletonKeepsDisabledAnnotation() =
        checkLegacySingleton(false, loadFirst = true, disabled = true)

    @Test fun v3NamedSingletonKeepsDisabledAnnotation() =
        checkLegacySingleton(false, loadFirst = true, named = true, annotationName = "Runtime patch", disabled = true)

    @Test fun v3ExplicitRuntimeUseOverridesAnnotation() =
        checkLegacySingleton(false, loadFirst = true, disabled = true, runtimeUse = true)

    @Test fun v3AnnotationFallbackCannotDropUnmarkedInstance() =
        checkLegacySingleton(false, loadFirst = false, unmarked = true, named = true, modernFallback = false)

    @Test fun v3AnnotationFallbackCannotSubstituteAnotherName() =
        checkLegacySingleton(false, loadFirst = false, unmarked = true, named = true,
            annotationName = "Other", modernFallback = false)

    @Test fun complementaryV3LoadersCannotVerifyAPartialList() = checkInstanceFallback("revanced-v3", "")

    @Test fun modernFallbackCannotDropAnUnmarkedInstance() = checkInstanceFallback("revanced-modern", "")

    @Test fun sameNameDifferentClassCannotReplaceAnObservedInstance() = checkInstanceFallback("revanced-v3", "Third")

    @Test fun completeV3FallbackPreservesObservedInstances() = checkInstanceFallback("revanced-v3", "Second")

    private fun checkInstanceFallback(fallback: String, other: String) {
        val second = if (other.isEmpty()) "" else """, loader.loadClass("fixture.$other").getConstructor().newInstance()"""
        val selection = """java.util.List.of(loader.loadClass("fixture.First").getField("INSTANCE").get(null)$second)"""
        withRuntime("app/revanced/patcher/PatchBundleLoader.java", """package app.revanced.patcher;
            public class PatchBundleLoader {
              public static class Jar extends java.util.ArrayList<Object> {
                public Jar(java.io.File[] files) throws Exception {
                  ClassLoader loader = Thread.currentThread().getContextClassLoader();
                  if (loader.getResource("app/revanced/patcher/patch/Child.class") != null)
                    add(loader.loadClass("fixture.Second").getConstructor().newInstance());
                  else addAll($selection);
                }
              }
            }""", extraSources = mapOf(
            "app/revanced/patcher/patch/Child.java" to "package app.revanced.patcher.patch; public class Child extends Patch {}",
            "app/revanced/patcher/patch/PatchKt.java" to """package app.revanced.patcher.patch;
                public class PatchKt {
                  public static java.util.List<Object> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                    return $selection;
                  }
                }""",
            "app/revanced/patcher/patch/annotation/Patch.java" to "package app.revanced.patcher.patch.annotation; public @interface Patch { String name(); }",
            "fixture/First.java" to """package fixture; @app.revanced.patcher.patch.annotation.Patch(name="First")
                public class First extends app.revanced.patcher.patch.Patch { public static final First INSTANCE = new First(); }"""
        ) + listOf("Second", "Third").associate { type ->
            "fixture/$type.java" to """package fixture; public class $type extends app.revanced.patcher.patch.Patch {
                public String getName() { return "Shared dependency"; }
            }"""
        }) { jar, artifact ->
            val output = File(jar.parentFile, "result.json")
            runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, "--patch-names",
                loaders = listOf("revanced-v3", fallback), runtimeJars = listOf(jar, withoutChild(jar)))
            val result = Json.parseToJsonElement(output.readText()).jsonObject
            val attempts = result.getValue("attempts").jsonArray
            assertEquals(2, attempts.size, result.toString())
            assertEquals("incomplete_patch_inventory", attempts.first().jsonObject.getValue("status").jsonPrimitive.content)
            if (other == "Second") {
                assertEquals("verified", result.getValue("status").jsonPrimitive.content)
                assertEquals(listOf("Runtime patch", "Shared dependency"),
                    result.getValue("patch_names").jsonArray.map { it.jsonPrimitive.content }.sorted())
            } else {
                assertEquals("incomplete_patch_inventory", result.getValue("status").jsonPrimitive.content)
                assertEquals("incomplete_patch_inventory", attempts.last().jsonObject.getValue("status").jsonPrimitive.content)
            }
        }
    }

    @Test fun annotatedInstanceCannotSatisfyAnUnrelatedNamedField() = checkAnnotatedDependency(includeField = true)

    @Test fun annotationDependencyUsesUnmarkedRuntimeName() = checkAnnotatedDependency(includeField = false)

    private fun checkAnnotatedDependency(includeField: Boolean) = withRuntime(
        "app/revanced/patcher/PatchBundleLoader.java", """package app.revanced.patcher;
            public class PatchBundleLoader {
              public static class Jar extends java.util.ArrayList<Object> {
                public Jar(java.io.File[] files) throws Exception {
                  ClassLoader loader = Thread.currentThread().getContextClassLoader();
                  add(loader.loadClass("fixture.First").getConstructor().newInstance());
                  add(loader.loadClass("fixture.Second").getConstructor().newInstance());
                }
              }
            }""", extraSources = mapOf(
            "app/revanced/patcher/patch/annotation/Patch.java" to """package app.revanced.patcher.patch.annotation;
                public @interface Patch { String name(); boolean use(); Class<?>[] dependencies(); }""",
            "fixture/First.java" to """package fixture; import app.revanced.patcher.patch.Patch;
                @app.revanced.patcher.patch.annotation.Patch(name="First", use=false, dependencies={Second.class})
                public class First extends Patch {
                  ${if (includeField) "public static final Patch named = new Patch();" else ""}
                }""",
            "fixture/Second.java" to """package fixture; public class Second extends app.revanced.patcher.patch.Patch {
                public String getName() { return "Shared dependency"; }
            }""")) { jar, artifact ->
        val result = runWorker(jar, artifact, "revanced-v3", expectedExit = if (includeField) 2 else 0)
        if (includeField) {
            assertEquals(JsonPrimitive("incomplete_patch_inventory"), result.jsonObject["failure_kind"])
        } else {
            val first = result.jsonArray.single { it.jsonObject["name"] == JsonPrimitive("Runtime patch") }.jsonObject
            assertEquals(JsonPrimitive(false), first["use"])
            assertEquals(JsonArray(listOf(JsonPrimitive("Shared dependency"))), first["dependencies"])
        }
    }

    private fun checkLegacySingleton(separate: Boolean, loadFirst: Boolean? = null, unmarked: Boolean = false,
                                     omitSecond: Boolean = false, named: Boolean = false,
                                     annotationName: String = if (named) "" else "First",
                                     disabled: Boolean = false, runtimeUse: Boolean? = null,
                                     modernFallback: Boolean = named && loadFirst == false) = withRuntime(
        "app/revanced/patcher/PatchBundleLoader.java", """package app.revanced.patcher;
            public class PatchBundleLoader {
              public static class Jar extends java.util.ArrayList<Object> {
                public Jar(java.io.File[] files) throws Exception {
                  ClassLoader loader = Thread.currentThread().getContextClassLoader();
                  ${if (loadFirst == null) "throw new NoSuchMethodError();" else ""}
                  ${if (loadFirst == true) """add(loader.loadClass("fixture.First").getField("INSTANCE").get(null));""" else ""}
                  ${if (unmarked) """add(loader.loadClass("fixture.Second").getConstructor().newInstance());""" else ""}
                }
              }
            }""",
        extraSources = mapOf(
            "app/revanced/patcher/patch/annotation/Patch.java" to """package app.revanced.patcher.patch.annotation;
                public @interface Patch { String name(); boolean use() default true; }""",
            "app/revanced/patcher/patch/Child.java" to "package app.revanced.patcher.patch; public class Child extends Patch {}",
            "fixture/First.java" to """package fixture; import app.revanced.patcher.patch.Child;
                @app.revanced.patcher.patch.annotation.Patch(name="$annotationName", use=${!disabled})
                public class First extends Child {
                  public static final First INSTANCE = new First();
                  ${if (loadFirst != null && !named) "public String getName() { return null; }" else ""}
                  ${if (runtimeUse != null) "public boolean getUse() { return $runtimeUse; }" else ""}
                  ${if (separate) "public static final Child extra = new Child();" else ""}
                }""") + (if (unmarked || omitSecond) mapOf(
                    "fixture/Second.java" to """package fixture; import app.revanced.patcher.patch.Child;
                        ${if (omitSecond) """@app.revanced.patcher.patch.annotation.Patch(name="Second")""" else ""}
                        public class Second extends Child { public String getName() { return "Second"; } }"""
                ) else emptyMap()) + if (modernFallback) mapOf(
                    "app/revanced/patcher/patch/PatchKt.java" to """package app.revanced.patcher.patch;
                        public class PatchKt {
                          public static java.util.List<Object> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                            return java.util.List.of(loader.loadClass("fixture.First").getField("INSTANCE").get(null),
                                loader.loadClass("fixture.Second").getConstructor().newInstance());
                          }
                        }"""
                ) else emptyMap()) { jar, artifact ->
        val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        File(folder, "demo-latest-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"${artifact.toURI()}"}""")
        runParser(jar, 20, loaders = listOf("revanced-v3", if (modernFallback) "revanced-modern" else "legacy-bytecode"))
        val result = assertNotNull(readExtractionRecord(File(folder, "demo-latest-extraction.json")))
        if (named && loadFirst == false && !modernFallback) {
            assertEquals("incomplete_patch_inventory", result.runtime_attempts.first().status)
            assertEquals("incomplete_patch_inventory", result.status)
            assertNull(result.patch_list_hash)
            assertFalse(File(folder, "demo-latest-patches-list.json").exists())
            return@withRuntime
        }
        assertEquals(if (separate) "incomplete_patch_inventory" else "verified", result.status)
        if (separate) return@withRuntime
        val bytes = File(folder, "demo-latest-patches-list.json").readBytes()
        assertEquals(sha256(bytes), result.patch_list_hash)
        val patches = assertNotNull(decodePatchList(bytes)).patches.map { it.jsonObject }
        val firstName = if (named) "Runtime patch" else "First"
        val names = if (unmarked || omitSecond) listOf(firstName, "Second") else listOf(firstName)
        assertEquals(names, patches.map { it.getValue("name").jsonPrimitive.content }.sorted())
        if (loadFirst == true || unmarked) {
            val first = patches.single { it["name"] == JsonPrimitive(firstName) }
            assertEquals(JsonPrimitive(runtimeUse ?: !disabled), first["use"])
            assertEquals(JsonPrimitive("Isolated runtime"), first["description"])
            assertEquals(Json.parseToJsonElement("""{"com.runtime.app":["1.0"]}"""), first["compatiblePackages"])
        }
        val preferred = !modernFallback && (loadFirst == true || unmarked)
        assertEquals(if (preferred) "test:patcher:2.0.0" else "test:patcher:1.0.0", result.runtime)
        if (modernFallback) assertEquals("incomplete_patch_inventory", result.runtime_attempts.first().status)
    }

    @Test fun hybridFallbackRequiresAllRecognizedSubtypes() = checkRequiredSubtypes(hybrid = true)

    @Test fun jvmFallbackRequiresAllRecognizedSubtypes() = checkRequiredSubtypes(hybrid = false)

    @Test fun corruptFallbackSubtypeDoesNotBlockPreferredRuntime() = checkRequiredSubtypes(true, corruptFirst = false)

    @Test fun corruptPreferredSubtypeDoesNotBlockFallbackRuntime() = checkRequiredSubtypes(true, corruptFirst = true)

    @Test fun incompleteInstallationCannotHideRuntimeSubtype() = checkRequiredSubtypes(false, restoreDependency = true)

    @Test fun olderCheckpointCannotReplaceFreshBatchInventory() = checkRequiredSubtypes(false, staleCheckpoint = true)

    @Test fun unavailableInstallationCannotHideRuntimeSubtype() = checkRequiredSubtypes(false, unavailable = true)

    @Test fun unavailableInstallationCannotHideHybridSubtype() = checkRequiredSubtypes(true, unavailable = true)

    @Test fun firstCheckpointCannotSuppressSubtypeAudit() = checkRequiredSubtypes(false, staleFirst = true)

    private fun checkRequiredSubtypes(hybrid: Boolean, corruptFirst: Boolean? = null,
                                      restoreDependency: Boolean = false, staleCheckpoint: Boolean = false,
                                      unavailable: Boolean = false, staleFirst: Boolean = false) = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java", """package app.revanced.patcher.patch;
            public class PatchKt {
              public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                Patch regular = (Patch)loader.loadClass("fixture.Regular").getField("named").get(null);
                try { loader.loadClass("app.revanced.patcher.patch.Child"); }
                catch (ClassNotFoundException absent) { return java.util.List.of(regular); }
                java.nio.file.Files.writeString(java.nio.file.Path.of("calls.txt"), "x",
                    java.nio.file.StandardOpenOption.CREATE, java.nio.file.StandardOpenOption.APPEND);
                return java.util.List.of(regular, (Patch)loader.loadClass("fixture.Special").getField("extra").get(null));
              }
            }""",
        extraSources = mapOf(
            "app/revanced/patcher/patch/Child.java" to """package app.revanced.patcher.patch;
                public class Child extends Patch { public String getName() { return "Child"; } }""",
            "fixture/Regular.java" to """package fixture; import app.revanced.patcher.patch.Patch;
                public class Regular { public static final Patch named = new Patch(); }""",
            "fixture/Special.java" to """package fixture; import app.revanced.patcher.patch.Child;
                public class Special { public static final Child extra = new Child(); }""")) { jar, artifact ->
        if (hybrid) JarOutputStream(artifact.outputStream()).use { out ->
            val dex = dexFixture(jar.parentFile, ".field public static extra:Lapp/revanced/patcher/patch/Child;", "Special")
            for (name in listOf("Regular", "Special")) {
                out.putNextEntry(JarEntry("fixture/$name.class"))
                out.write(File(jar.parentFile, "classes/fixture/$name.class").readBytes())
            }
            out.putNextEntry(JarEntry("classes.dex")); out.write(dex)
        }
        val other = withoutChild(jar, corrupt = corruptFirst != null)
        val output = File(jar.parentFile, "result.json")
        val jars = if (corruptFirst == false) listOf(jar, other) else listOf(other, jar)
        if (restoreDependency || staleCheckpoint || unavailable || staleFirst) {
            val root = jar.parentFile
            val dependency = File(root, "extra.jar").takeIf { restoreDependency }
            val channels = if (staleCheckpoint || staleFirst) listOf("bundles/demo/latest", "bundles/demo/stable", "history/old/stable")
                else listOf("bundles/demo/latest")
            val files = channels.mapIndexed { i, path ->
                val (queue, name, channel) = path.split('/')
                val dir = File(root, "internal/cache/$queue/$name-patch-bundles").apply { mkdirs() }
                val url = artifact.copyTo(File(root, "$i.rvp")).toURI().toString()
                File(dir, "$name-$channel-patches-bundle.json").writeText("""{"version":"v$i","download_url":"$url"}""")
                val proof = File(dir, "$name-$channel-extraction.json")
                val list = File(dir, "$name-$channel-patches-list.json")
                if (staleCheckpoint && i == 1 || staleFirst && i != 1) {
                    val partial = Json.parseToJsonElement("""[{"name":"Runtime patch"}]""").jsonArray
                    list.writeText(Json.encodeToString(LocalPatchesFile("v$i", partial, PATCH_METADATA_SCHEMA_VERSION)))
                    proof.writeText(Json.encodeToString(ExtractionRecord("v$i", url, "verified", sha256(artifact),
                        "test:patcher:2.0.0", sha256(list), bundle_type = "ReVanced:v22", completeness_version = 5)))
                }
                proof to list
            }
            fun refresh(missing: Set<Int> = emptySet()) = runParser(jar, 20, force = false, runtimeJars = jars,
                lastDependency = dependency, unavailable = missing)
            if (dependency != null || unavailable) {
                refresh(if (unavailable) setOf(1) else emptySet())
                val failure = assertNotNull(readExtractionRecord(files.single().first))
                assertNotEquals("verified", failure.status, failure.toString())
                assertFalse(failure.terminal)
                if (dependency != null) JarOutputStream(dependency.outputStream()).close()
            }
            refresh()
            for ((proof, list) in files) {
                val record = assertNotNull(readExtractionRecord(proof))
                assertEquals("verified", record.status, record.toString())
                assertEquals(sha256(list), record.patch_list_hash)
                assertEquals(setOf("Runtime patch", "Child"), assertNotNull(decodePatchList(list.readBytes())).patches
                    .map { it.jsonObject.getValue("name").jsonPrimitive.content }.toSet(), list.name)
            }
            assertEquals("x", File(root, "calls.txt").readText())
            return@withRuntime
        }
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, runtimeJars = jars)
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        assertEquals("verified", result.getValue("status").jsonPrimitive.content, result.toString())
        assertEquals(2, result.getValue("patch_count").jsonPrimitive.int, result.toString())
        assertEquals(if (corruptFirst == false) "test:patcher:2.0.0" else "test:patcher:1.0.0",
            result.getValue("runtime").jsonPrimitive.content)
        assertEquals(if (corruptFirst == false) 1 else 2, result.getValue("attempts").jsonArray.size)
    }

    private fun withoutChild(jar: File, corrupt: Boolean = false): File {
        val child = "app/revanced/patcher/patch/Child.class"
        val other = File(jar.parentFile, "older.jar")
        JarFile(jar).use { source ->
            JarOutputStream(other.outputStream()).use { out ->
                for (entry in source.entries().asSequence().sortedBy { it.name != child }) {
                    if (entry.name == child && !corrupt) continue
                    out.putNextEntry(JarEntry(entry.name))
                    source.getInputStream(entry).use { it.copyTo(out) }
                }
            }
        }
        if (corrupt) damageFirstEntry(other, child, truncated = false)
        return other
    }

    @Test fun hybridAuditRejectsExtraRuntimeSubtypeInSharedPreparation() = checkHybridRuntimeSubtype(shared = true)

    @Test fun hybridAuditRejectsExtraRuntimeSubtypeInDirectWorker() = checkHybridRuntimeSubtype(shared = false)

    @Test fun hybridAuditAcceptsMatchingRuntimeSubtypeAsOnlyExport() = checkHybridRuntimeSubtype(shared = true, childOnly = true)

    @Test fun hybridAuditKeepsSubtypeConflictAcrossFallback() = checkHybridRuntimeSubtype(shared = true, otherFirst = false)

    @Test fun hybridAuditKeepsSubtypeConflictAcrossRuntimeOrdering() = checkHybridRuntimeSubtype(shared = true, otherFirst = true)

    private fun checkHybridRuntimeSubtype(shared: Boolean, childOnly: Boolean = false, otherFirst: Boolean? = null) = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java", """package app.revanced.patcher.patch;
            public class PatchKt {
              public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                return java.util.List.of((Patch)loader.loadClass("fixture.Exports").getField("named").get(null));
              }
            }""",
        extraSources = mapOf(
            "app/revanced/patcher/patch/Child.java" to "package app.revanced.patcher.patch; public class Child extends Patch {}",
            "fixture/Exports.java" to """package fixture;
                import app.revanced.patcher.patch.*;
                public class Exports { public static final ${if (childOnly) "Child named = new Child()" else "Patch named = new Patch()"}; }""")) { jar, artifact ->
        val name = if (childOnly) "Exports" else "BundleMarker"
        val body = if (childOnly) ".field public static named:Lapp/revanced/patcher/patch/Child;"
            else ".field public static extra:Lapp/revanced/patcher/patch/Child;"
        val dex = dexFixture(jar.parentFile, body, name)
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/BundleMarker.class")); it.write(fixtureJvmClass())
            it.putNextEntry(JarEntry("fixture/Exports.class")); it.write(File(jar.parentFile, "classes/fixture/Exports.class").readBytes())
            it.putNextEntry(JarEntry("classes.dex")); it.write(dex)
        }
        if (shared) {
            val output = File(jar.parentFile, "result.json")
            val jars = if (otherFirst == null) listOf(jar) else {
                val other = withoutChild(jar)
                // The older patcher can read the ordinary JVM export without the extra type.
                assertEquals(1, runWorker(other, artifact, "revanced-modern").jsonArray.size)
                if (otherFirst) listOf(other, jar) else listOf(jar, other)
            }
            runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path,
                loaders = jars.map { "revanced-modern" }, runtimeJars = jars)
            val result = Json.parseToJsonElement(output.readText()).jsonObject
            assertEquals(if (childOnly) "verified" else "incomplete_patch_inventory", result.getValue("status").jsonPrimitive.content, result.toString())
            assertEquals(!childOnly, result.getValue("terminal").jsonPrimitive.boolean)
            assertEquals(if (childOnly) 1 else 0, result.getValue("patch_count").jsonPrimitive.int)
        } else {
            val failure = runWorker(jar, artifact, "revanced-modern", 2)
            assertEquals("incomplete_patch_inventory", failure.jsonObject.getValue("failure_kind").jsonPrimitive.content)
        }
    }

    @Test fun sharedDexPreparationPreservesEachLoadersExportChecks() = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java", """package app.revanced.patcher.patch;
            public class PatchKt {
              public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) throws Exception {
                return java.util.List.of((Patch)loader.loadClass("fixture.Exports").getField("named").get(null));
              }
            }""",
        extraSources = mapOf("fixture/Exports.java" to """package fixture;
            import app.revanced.patcher.patch.Patch;
            public class Exports { public static final Patch named = new Patch(); }""")
    ) { jar, artifact ->
        val dex = dexFixture(jar.parentFile, ".field public static extra:Lapp/morphe/patcher/patch/Patch;")
        JarOutputStream(artifact.outputStream()).use {
            it.putNextEntry(JarEntry("fixture/BundleMarker.class")); it.write(fixtureJvmClass())
            it.putNextEntry(JarEntry("fixture/Exports.class")); it.write(File(jar.parentFile, "classes/fixture/Exports.class").readBytes())
            it.putNextEntry(JarEntry("classes.dex")); it.write(dex)
        }
        val legacy = "revanced-legacy"
        val modern = "revanced-modern"
        assertEquals("incomplete_patch_inventory", runWorker(jar, artifact, legacy, 2).jsonObject.getValue("failure_kind").jsonPrimitive.content)
        assertEquals(1, runWorker(jar, artifact, modern).jsonArray.size)
        fun inspect(vararg loaders: String): JsonObject {
            val output = File(jar.parentFile, "result.json")
            runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path, loaders = loaders.toList())
            return Json.parseToJsonElement(output.readText()).jsonObject
        }
        val rejected = inspect(legacy)
        assertEquals("incomplete_patch_inventory", rejected.getValue("status").jsonPrimitive.content)
        assertTrue(rejected.getValue("terminal").jsonPrimitive.boolean)
        val recovered = inspect(legacy, modern)
        assertEquals("verified", recovered.getValue("status").jsonPrimitive.content)
        assertEquals("test:patcher:1.0.0", recovered.getValue("runtime").jsonPrimitive.content)
    }

    @Test fun dexRejectionDoesNotTryAnotherPatcher() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        malformedHybrid(artifact)
        val output = File(jar.parentFile, "result.json")
        runParser(jar, 20, "--extract-one", artifact.path, "modern", output.path)
        val result = Json.parseToJsonElement(output.readText()).jsonObject
        assertEquals("incomplete_patch_inventory", result.getValue("status").jsonPrimitive.content)
        assertTrue(result.getValue("terminal").jsonPrimitive.boolean)
        assertEquals(listOf("dex-conversion"), result.getValue("attempts").jsonArray.map {
            it.jsonObject.getValue("runtime").jsonPrimitive.content
        })
        assertFalse(File(jar.parentFile, "calls.txt").exists())
    }

    @Test fun dexStartupFailureKeepsEmbeddedMetadataAndRetries() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        malformedHybrid(artifact)
        val folder = File(jar.parentFile, "internal/cache/bundles/demo-patch-bundles").apply { mkdirs() }
        val proof = File(folder, "demo-latest-extraction.json")
        File(folder, "demo-latest-patches-bundle.json").writeText(
            """{"version":"v1","download_url":"${artifact.toURI()}"}""")
        runParser(jar, 20, workerHome = File(jar.parentFile, "missing-java"), force = false)
        val failed = assertNotNull(readExtractionRecord(proof))
        assertEquals("runtime_initialization_failure", failed.status)
        assertFalse(failed.terminal)
        assertEquals(listOf("dex-conversion"), failed.runtime_attempts.map { it.runtime })
        assertEquals(1, failed.fallback_patch_count)
        assertNull(failed.patch_list_hash)
        assertTrue(File(folder, "demo-latest-patches-list.json").readText().contains("Embedded"))
        runParser(jar, 20, force = false)
        assertEquals("incomplete_patch_inventory", readExtractionRecord(proof)?.status)
        assertFalse(File(jar.parentFile, "calls.txt").exists())
    }

    @Test fun lostDownloadDoesNotPauseMatchingReleases() {
        val root = createTempDirectory("lost-download-").toFile()
        try {
            val artifact = File(root, "bundle.rvp")
            JarOutputStream(artifact.outputStream()).use {
                it.putNextEntry(JarEntry("fixture/BundleMarker.class")); it.write(fixtureJvmClass()); it.closeEntry()
            }
            val hash = sha256(artifact)
            val copy = artifact.copyTo(File(root, "copy.rvp"))
            val family = "ReVanced:v22"
            val config = RuntimeConfiguration(WorkerSettings(), emptyList())
            fun inspect(file: File) = extractDownloadedArtifact(file, hash, family, config, ExtractionBudget().deadline)
            val folder = File(root, "demo-patch-bundles").apply { mkdir() }
            File(folder, "demo-stable-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"${copy.toURI()}"}""")
            ExtractionBatch().use { batch ->
                // Temporary storage is lost after hashing, before opening the JAR.
                assertTrue(artifact.delete())
                val failure = batch.inspect(family, hash) { inspect(artifact) }
                assertEquals("runtime_parsing_failure", failure.status)
                processBundle(folder, batch = batch, fallback = { _, _ -> null })
                val record = assertNotNull(readExtractionRecord(File(folder, "demo-stable-extraction.json")))
                assertEquals(hash, record.file_hash)
                assertEquals(failure.status, record.status)
                assertFalse(record.terminal)
                assertEquals(listOf(folder), historicalCandidates(root, 1, runtimeFingerprint()))
            }
            ExtractionBatch().use { retry ->
                assertEquals("missing_compatible_runtime", retry.inspect(family, hash) { inspect(copy) }.status)
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun lostDuplicateDuringEmbeddedLookupRetriesOnlyThatRelease() {
        val root = createTempDirectory("lost-duplicate-").toFile()
        try {
            val original = File(root, "bundle.rvp").also(::malformedHybrid)
            val copy = original.copyTo(File(root, "copy.rvp"))
            val hash = sha256(copy)
            val family = "ReVanced:v22"
            val rejection = RuntimeResult(null, "incomplete_patch_inventory", hash, terminal = true,
                attempts = listOf(RuntimeAttempt("dex-conversion", "incomplete_patch_inventory")))
            val folder = File(root, "demo-patch-bundles").apply { mkdir() }
            val proof = File(folder, "demo-stable-extraction.json")
            File(folder, "demo-stable-patches-bundle.json").writeText(
                """{"version":"v1","download_url":"${original.toURI()}"}""")
            ExtractionBatch().use { batch ->
                batch.inspect(family, hash) { rejection }
                fun duplicate(file: File) = batch.inspect(family, hash) { fail("duplicate extraction") }
                    .withEmbeddedMetadata(file)
                assertTrue(copy.delete())
                processBundle(folder, extract = { _, _ -> duplicate(copy) }, fallback = { _, _ -> null })
                val record = assertNotNull(readExtractionRecord(proof))
                assertEquals(hash, record.file_hash)
                assertEquals(rejection.attempts, record.runtime_attempts)
                assertFalse(record.terminal)
                assertEquals(listOf(folder), historicalCandidates(root, 1, runtimeFingerprint()))
                assertTrue(duplicate(original).terminal)
            }
            processBundle(folder, extract = { _, _ -> rejection.withEmbeddedMetadata(original) }, fallback = { _, _ -> null })
            val recovered = assertNotNull(readExtractionRecord(proof))
            assertTrue(recovered.terminal)
            assertEquals(1, recovered.fallback_patch_count)
            assertNull(recovered.patch_list_hash)
        } finally { root.deleteRecursively() }
    }

    @Test fun invalidSignedMetadataDoesNotReopenARejectedArchive() = damagedSignedArchive(false)

    @Test fun invalidSignedManifestDoesNotReopenARejectedArchive() = damagedSignedArchive(true)

    @Test fun signedDexWithAlteredManifestIsAnArchiveRejection() = damagedSignedArchive(false, dex = true)

    private fun damagedSignedArchive(malformedManifest: Boolean, dex: Boolean = false) {
        val root = createTempDirectory("signed-metadata-").toFile()
        try {
            fun tool(name: String, vararg args: String) {
                val log = File(root, "$name.log")
                val process = ProcessBuilder(File(System.getProperty("java.home"), "bin/$name").absolutePath,
                    "-keystore", "fixture.p12", "-storepass", "fixture-only", *args)
                    .directory(root).restrictWorkerEnvironment().redirectErrorStream(true).redirectOutput(log).start()
                try {
                    assertTrue(process.waitFor(30, java.util.concurrent.TimeUnit.SECONDS))
                    assertEquals(0, process.exitValue(), log.readText())
                } finally { if (process.isAlive) process.destroyForcibly() }
            }
            val signed = File(root, "signed.jar")
            JarOutputStream(signed.outputStream()).use {
                if (dex) {
                    it.putNextEntry(JarEntry("classes.dex")); it.write(dexFixture(root, "")); it.closeEntry()
                }
                it.putNextEntry(JarEntry("patches.json"))
                it.write("""[{"name":"Original"}]""".toByteArray())
            }
            tool("keytool", "-genkeypair", "-keyalg", "EC", "-alias", "fixture", "-dname", "CN=Test")
            tool("jarsigner", signed.name, "fixture")
            assertEquals(1, embeddedPatchMetadata(signed).size)
            val damaged = File(root, "damaged.rvp")
            java.util.jar.JarFile(signed).use { jar ->
                JarOutputStream(damaged.outputStream()).use { out ->
                    for (entry in jar.entries()) {
                        out.putNextEntry(JarEntry(entry.name))
                        when {
                            malformedManifest && entry.name == "META-INF/MANIFEST.MF" ->
                                out.write("invalid header\r\n\r\n".toByteArray())
                            dex && entry.name == "META-INF/MANIFEST.MF" -> {
                                val text = jar.getInputStream(entry).bufferedReader().use { it.readText() }
                                out.write(text.replaceFirst("\r\n", "\r\nX-Test: changed\r\n").toByteArray())
                            }
                            !dex && !malformedManifest && entry.name == "patches.json" ->
                                out.write("""[{"name":"Changed"}]""".toByteArray())
                            else -> jar.getInputStream(entry).use { it.copyTo(out) }
                        }
                        out.closeEntry()
                    }
                }
            }
            val error = assertFails {
                java.util.jar.JarFile(damaged).use { jar ->
                    val entry = jar.getJarEntry(if (dex) "classes.dex" else "patches.json")
                    jar.getInputStream(entry).use { it.readBytes() }
                }
            }
            if (malformedManifest) assertTrue(error is java.io.IOException || error is SecurityException)
            else assertIs<SecurityException>(error)
            val result = extractWithRuntimes(damaged.toURI(), false, force = true)
            assertEquals(if (malformedManifest || dex) "runtime_parsing_failure" else "incomplete_patch_inventory", result.status)
            if (dex) assertEquals("artifact", result.attempts.single().runtime)
            assertTrue(result.embeddedMetadata.isEmpty())
            assertTrue(result.terminal, error.javaClass.name)
        } finally { root.deleteRecursively() }
    }

    @Test fun malformedManifestRemainsAnArchiveRejection() {
        val root = createTempDirectory("bad-manifest-").toFile()
        try {
            val artifact = File(root, "bundle.rvp")
            JarOutputStream(artifact.outputStream()).use {
                it.putNextEntry(JarEntry("META-INF/MANIFEST.MF"))
                it.write("invalid header\r\n\r\n".toByteArray()); it.closeEntry()
                it.putNextEntry(JarEntry("patches.json"))
                it.write("""[{"name":"Unsigned"}]""".toByteArray()); it.closeEntry()
            }
            val result = extractWithRuntimes(artifact.toURI(), false, force = true)
            assertEquals("runtime_parsing_failure", result.status)
            assertTrue(result.terminal)
            assertEquals(1, result.embeddedMetadata.size)
            assertNull(result.patches)
        } finally { root.deleteRecursively() }
    }

    @Test fun unreadableInspectionCopyCanBeRetried() = countingRuntime("return java.util.List.of(new Patch());") { jar, artifact ->
        val missing = File(jar.parentFile, "inspection.jar")
        val failure = runWorker(jar, missing, "revanced-modern", expectedExit = 5)
        assertEquals("runtime_parsing_failure", failure.jsonObject.getValue("failure_kind").jsonPrimitive.content)
        val runtime = RuntimeDefinition("one", "ReVanced:v22", "revanced-modern", "test:patcher:1.0.0", emptyList())
        val property = "catalog.diagnostics.directory"
        val previous = System.setProperty(property, File(jar.parentFile, "diagnostics").absolutePath)
        try {
            val result = extractWithRuntime(missing, sha256(artifact), runtime, InstalledRuntime(jar.absolutePath, true),
                WorkerSettings(restart_attempts = 0), System.nanoTime() + 15_000_000_000L)
            assertEquals("runtime_parsing_failure", result.status)
            assertFalse(result.terminal)
        } finally {
            if (previous == null) System.clearProperty(property) else System.setProperty(property, previous)
        }
        artifact.copyTo(missing)
        assertEquals(1, runWorker(jar, missing, "revanced-modern").jsonArray.size)
        assertEquals("x", File(jar.parentFile, "calls.txt").readText())
    }

    @Test fun logAllocationFailureCleansOutputBeforeRetrying() {
        val root = createTempDirectory("allocation-").toFile()
        try {
            val runtime = RuntimeDefinition("one", "ReVanced:v22", "revanced-modern", "test:patcher:1.0.0", emptyList())
            var outputs = 0
            val result = extractWithRuntime(File(root, "unused"), "hash", runtime, InstalledRuntime(available = true),
                WorkerSettings(restart_attempts = 1), System.nanoTime() + 5_000_000_000L) { prefix, suffix ->
                if (suffix == ".log") throw java.io.IOException("log unavailable")
                assertTrue(root.listFiles()!!.isEmpty())
                outputs++
                File.createTempFile(prefix, suffix, root)
            }
            assertEquals(2, outputs)
            assertEquals("runtime_initialization_failure", result.status)
            assertFalse(result.terminal)
            assertTrue(root.listFiles()!!.isEmpty())
        } finally { root.deleteRecursively() }
    }

    @Test fun cooldownSurvivesAnUnavailableBatchDirectory() {
        val hash = "1".repeat(64)
        val cooldown = RuntimeResult(null, "provider_cooldown", hash, paused = true)
        for (beforeWrite in listOf(true, false)) {
            val directory = createTempDirectory("batch-unavailable-").toFile()
            ExtractionBatch(directory).use { batch ->
                if (beforeWrite) assertTrue(directory.delete())
                assertEquals(cooldown, batch.inspect("Morphe:V1", hash) { cooldown })
                if (!beforeWrite) assertTrue(directory.deleteRecursively())
                assertEquals(cooldown, batch.inspect("Morphe:V1", hash) { fail("duplicate extraction") })
            }
        }
    }

    private fun lostBatchStorage(beforeWrite: Boolean, verified: Boolean = false) {
        val root = createTempDirectory("lost-batch-").toFile()
        try {
            val artifact = File(root, "bundle.rvp").also(::malformedHybrid)
            val hash = sha256(artifact)
            val directory = File(root, "batch").apply { mkdir() }
            val rejection = RuntimeResult(null, "incomplete_patch_inventory", hash, terminal = true,
                attempts = listOf(RuntimeAttempt("dex-conversion", "incomplete_patch_inventory", "ZipException")))
            val initial = if (verified) RuntimeResult(JsonArray(emptyList()), "verified", hash, "test:patcher:1") else rejection
            ExtractionBatch(directory).use { batch ->
                if (beforeWrite) assertTrue(directory.delete())
                assertEquals(initial, batch.inspect("ReVanced:v22", hash) { initial })
                if (!beforeWrite) {
                    if (verified) directory.listFiles()!!.single().writeText("corrupt")
                    else assertTrue(directory.deleteRecursively())
                }
                val duplicate = extractWithRuntimes(artifact.toURI(), false, force = true, batch = batch)
                val expected = if (verified) RuntimeResult(null, "duplicate_extraction_deferred", hash) else rejection
                assertEquals(expected, duplicate.copy(embeddedMetadata = emptyList()))
                assertEquals(1, embeddedFallbackPatches(duplicate.embeddedMetadata, "v1")?.size)
                assertNull(embeddedFallbackPatches(duplicate.embeddedMetadata, "v2"))
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun rejectionSurvivesBatchWriteFailure() = lostBatchStorage(beforeWrite = true)

    @Test fun rejectionSurvivesBatchFileLoss() = lostBatchStorage(beforeWrite = false)

    @Test fun corruptBatchInventoryCannotSuppressEmbeddedMetadata() = lostBatchStorage(beforeWrite = false, verified = true)

    @Test fun duplicateSupportCooldownDefersEveryCopyForThisRefreshOnly() {
        val hash = "1".repeat(64)
        val cooldown = RuntimeResult(null, "provider_cooldown", hash, paused = true)
        ExtractionBatch().use { batch ->
            assertEquals(cooldown, batch.inspect("Morphe:V1", hash) { cooldown })
            assertEquals(cooldown, batch.inspect("Morphe:V1", hash) { fail("duplicate extraction") })
        }
        ExtractionBatch().use { batch ->
            val retry = RuntimeResult(null, "runtime_timeout", hash)
            assertEquals(retry, batch.inspect("Morphe:V1", hash) { retry })
        }
    }

    @Test fun workerLimitsIncludeFinalWritesAtExit() {
        val root = createTempDirectory("worker-limits-").toFile()
        try {
            val output = File(root, "result")
            val log = File(root, "log")
            for ((file, limit) in listOf(output to 32L * 1024 * 1024, log to 1024L * 1024)) {
                val worker = object : Process() {
                    override fun getOutputStream() = java.io.OutputStream.nullOutputStream()
                    override fun getInputStream() = java.io.InputStream.nullInputStream()
                    override fun getErrorStream() = java.io.InputStream.nullInputStream()
                    override fun waitFor() = 0
                    override fun exitValue() = 0
                    override fun destroy() = Unit
                    override fun isAlive(): Boolean {
                        java.io.RandomAccessFile(file, "rw").use { it.setLength(limit + 1) }
                        return false
                    }
                }
                val result = worker.waitForWorker(System.nanoTime() + 5_000_000_000L, output, log, "hash")
                assertEquals("runtime_output_limit", result?.status, file.name)
                assertTrue(file.delete())
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun cleanupErrorDoesNotReplaceTheWorkerOutcome() {
        fun inspect(result: RuntimeResult): RuntimeResult = try { result } finally {
            cleanupWorkerFiles { throw java.io.IOException("locked temporary file") }
        }
        for (status in listOf("verified", "incomplete_patch_inventory")) {
            val result = RuntimeResult(null, status)
            assertSame(result, inspect(result))
        }
    }

    @Test fun lockedLogDoesNotReplaceAnEarlyWorkerReturn() {
        fun inspect(failure: RuntimeResult?): RuntimeResult {
            try {
                failure?.let { return it }
                fail("expected a worker failure")
            } finally {
                cleanupWorkerFiles { throw java.nio.file.FileSystemException("worker.log") }
            }
        }
        for (status in listOf("runtime_timeout", "runtime_output_limit")) {
            val failure = RuntimeResult(null, status)
            assertSame(failure, inspect(failure))
        }
    }

    @Test fun runtimeCompatibilityFallbackSharesOneDeadline() = countingRuntime("""
        Thread.sleep(3000);
        if (Files.size(calls) == 1) throw new NoSuchMethodError();
        return java.util.List.of(new Patch());
    """) { jar, artifact ->
        val output = File(jar.parentFile, "result.json")
        val calls = File(jar.parentFile, "calls.txt")
        for ((seconds, expected) in listOf(20 to "verified", 5 to "runtime_timeout")) {
            calls.delete()
            runParser(jar, seconds, "--extract-one", artifact.path, "modern", output.path)
            val result = Json.parseToJsonElement(output.readText()).jsonObject
            assertEquals(expected, result.getValue("status").jsonPrimitive.content, result.toString())
            assertFalse(result.getValue("terminal").jsonPrimitive.boolean)
            if (expected == "verified") assertEquals("xx", calls.readText())
        }
    }

    private fun duplicateRefresh(body: String, success: Boolean) = countingRuntime(body) { jar, artifact ->
        val root = jar.parentFile
        val records = listOf("bundles/demo/latest", "bundles/demo/stable", "history/old/stable").mapIndexed { i, path ->
            val (queue, name, channel) = path.split('/')
            val dir = File(root, "internal/cache/$queue/$name-patch-bundles").apply { mkdirs() }
            val url = artifact.copyTo(File(root, "$i.rvp")).toURI()
            val version = "v${i + 1}"
            File(dir, "$name-$channel-patches-bundle.json").writeText("""{"version":"$version","download_url":"$url"}""")
            Triple(File(dir, "$name-$channel-extraction.json"), url.toString(), version)
        }
        repeat(2) { round ->
            if (round > 0) {
                val history = records.last().first
                val previous = assertNotNull(readExtractionRecord(history))
                history.writeText(Json.encodeToString(previous.copy(force_pending = true)))
            }
            runParser(jar, 20)
            for ((file, url, version) in records) {
                val record = assertNotNull(readExtractionRecord(file), file.path)
                assertFalse(record.force_pending)
                assertEquals(version, record.version)
                assertEquals(url, record.download_url)
                assertEquals(sha256(artifact), record.file_hash)
                assertEquals(success, record.status == "verified")
                if (!success) {
                    assertEquals("runtime_incompatible_api", record.status)
                    assertTrue(record.terminal)
                    assertEquals(listOf("test:patcher:2.0.0", "test:patcher:1.0.0"), record.runtime_attempts.map { it.runtime })
                }
            }
            assertEquals((if (success) "x" else "xx").repeat(round + 1), File(root, "calls.txt").readText())
        }
    }

    @Test fun forcedRefreshExtractsIdenticalBytesOnceAcrossQueues() =
        duplicateRefresh("return java.util.List.of(new Patch());", true)

    @Test fun failedExtractionRunsOncePerRefreshAndRetriesNextTime() =
        duplicateRefresh("throw new NoSuchMethodError();", false)

    @Test fun modernRuntimeNeedsNoPatcherInTheParentClassloader() = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java",
        """package app.revanced.patcher.patch;
           public class PatchKt {
             public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) {
               return java.util.List.of(new Patch());
             }
           }"""
    ) { jar, artifact ->
        System.setProperty("revanced.patcher22.classpath", jar.path)
        checkPatch(Json.parseToJsonElement(generatePatchesFromUrl(artifact.toURI())).jsonArray)
    }

    @Test fun v20AndV21FacadeNeedsNoModernBridgeOrSerializationLibrary() = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java",
        """package app.revanced.patcher.patch;
           public class PatchKt {
             public static java.util.List<Patch> loadPatchesFromJar(java.util.Set<java.io.File> files) {
               return java.util.List.of(new Patch());
             }
           }"""
    ) { jar, artifact ->
        System.clearProperty("revanced.patcher22.classpath")
        System.setProperty("revanced.patcher21.classpath", jar.path)
        checkPatch(Json.parseToJsonElement(generatePatchesFromUrlWithLegacyPatcher(artifact.toURI())).jsonArray)
    }

    @Test fun v14ToV19LoaderReadsObjectMetadata() = withRuntime(
        "app/revanced/patcher/PatchBundleLoader.java",
        """package app.revanced.patcher;
           public class PatchBundleLoader {
             public static class Jar implements Iterable<app.revanced.patcher.patch.Patch> {
               public Jar(java.io.File[] files) {}
               public java.util.Iterator<app.revanced.patcher.patch.Patch> iterator() {
                 return java.util.List.of(new app.revanced.patcher.patch.Patch()).iterator();
               }
             }
           }"""
    ) { jar, artifact ->
        System.setProperty("revanced.patcher21.classpath", jar.path)
        checkPatch(generateV3PatchList(artifact))
    }

    @Test fun v19OptionsWithoutNamesRetainTheirValueTypesAndMetadata() {
        class PatchOption<T>(
            val key: String, val valueType: String, val default: T, val title: String,
            val values: Map<String, T>? = null
        ) {
            val description = "Choose $title"
            val required = true
        }
        val patch = object {
            val options = mapOf(
                "versionCode" to PatchOption("versionCode", "String", "2147483647", "Version code",
                    mapOf("Highest" to "2147483647", "Lowest" to "1")),
                "enabled" to PatchOption("enabled", "Boolean", false, "Enabled"),
                "count" to PatchOption("count", "Int", 2, "Count")
            )
        }
        val options = convertRevancedPatch(patch).getValue("options").jsonArray.map { it.jsonObject }
        assertEquals(listOf("String", "Boolean", "Int"), options.map { it.getValue("type").jsonPrimitive.content })
        assertEquals(Json.parseToJsonElement("""{
            "name":"versionCode", "key":"versionCode", "title":"Version code", "type":"String",
            "description":"Choose Version code", "required":true, "default":"2147483647",
            "values":{"Highest":"2147483647", "Lowest":"1"}
        }"""), options.first())
    }

    @Test fun revancedOptionsPreferTypeAndKeepTheUnknownTypeFallback() {
        val patch = object {
            val options = listOf(
                object { val name = "count"; val type = "kotlin.Int?"; val valueType = "Int" },
                object { val name = "unknown" }
            )
        }
        val options = convertRevancedPatch(patch).getValue("options").jsonArray
        assertEquals(listOf("kotlin.Int?", "kotlin.Any"), options.map { it.jsonObject.getValue("type").jsonPrimitive.content })
    }

    @Test fun v6ToV13LoaderUsesArchivePathAndLoadPatches() = withRuntime(
        "app/revanced/patcher/util/patch/PatchBundle.java",
        """package app.revanced.patcher.util.patch;
           public class PatchBundle {
             public static class Jar {
               public Jar(String path) {}
               public java.util.List<app.revanced.patcher.patch.Patch> loadPatches() {
                 return java.util.List.of(new app.revanced.patcher.patch.Patch());
               }
             }
           }"""
    ) { jar, artifact ->
        System.setProperty("revanced.patcher21.classpath", jar.path)
        checkPatch(generateV3PatchList(artifact))
    }

    @Test fun nullableNamesRetainDescriptionsAndCompatibility() = withRuntime(
        "app/revanced/patcher/patch/PatchKt.java",
        """package app.revanced.patcher.patch;
           public class PatchKt {
             public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) {
               return java.util.Arrays.asList(null, new Patch() {
                 public String getName() { return null; }
               });
             }
           }"""
    ) { jar, artifact ->
        System.setProperty("revanced.patcher22.classpath", jar.path)
        val patches = Json.parseToJsonElement(generatePatchesFromUrl(artifact.toURI())).jsonArray
        val patch = patches.single().jsonObject
        assertEquals(JsonNull, patch["name"])
        assertEquals("Isolated runtime", patch["description"]?.jsonPrimitive?.content)
        assertEquals(listOf("1.0"), patch.getValue("compatiblePackages").jsonObject
            .getValue("com.runtime.app").jsonArray.map { it.jsonPrimitive.content })
    }

    @Test fun emptyCollectionIsSuccessfulButNullLoaderResultIsRejected() {
        for (body in listOf("java.util.List.of()", "null")) withRuntime(
            "app/revanced/patcher/patch/PatchKt.java",
            """package app.revanced.patcher.patch;
               public class PatchKt {
                 public static java.util.List<Patch> getPatches(java.util.List<String> names, ClassLoader loader) {
                   return $body;
                 }
               }"""
        ) { jar, artifact ->
            System.setProperty("revanced.patcher22.classpath", jar.path)
            if (body == "null") assertFails { generatePatchesFromUrl(artifact.toURI()) }
            else assertEquals(JsonArray(emptyList()),
                Json.parseToJsonElement(generatePatchesFromUrl(artifact.toURI())).jsonArray)
        }
    }

    @Test fun morpheRejectsMissingPublicNamesButAcceptsEmptyLists() {
        for (result in listOf("java.util.List.of()", """java.util.List.of(new app.revanced.patcher.patch.Patch() {
            public String getName() { return null; }
        })""")) withRuntime(
            "app/morphe/patcher/patch/PatchKt.java",
            """package app.morphe.patcher.patch;
               public class PatchKt {
                 public static java.util.List<app.revanced.patcher.patch.Patch> loadPatchesFromJar(java.util.Set files) {
                   return $result;
                 }
               }"""
        ) { jar, artifact ->
            System.setProperty("morphe.patcher.classpath", jar.path)
            if (result == "java.util.List.of()")
                assertTrue(assertNotNull(generateMorphePatchList(artifact.toURI())).isEmpty())
            else assertFailsWith<IncompletePatchInventory> { generateMorphePatchList(artifact.toURI()) }
        }
    }

    @Test fun morpheIterableCompatibilityPreservesNullEmptyAndAbsentDescriptions() {
        for (collection in listOf("List", "Set"))
            for (versions in listOf("null", "java.util.Set.of()", "java.util.Set.of(\"1.0\")"))
                withRuntime(
                    "app/morphe/patcher/patch/PatchKt.java",
                    """package app.morphe.patcher.patch;
                       public class PatchKt {
                         public static java.util.List<app.revanced.patcher.patch.Patch> loadPatchesFromJar(java.util.Set files) {
                           return java.util.List.of(new app.revanced.patcher.patch.Patch());
                         }
                       }""",
                    patchSource = """package app.revanced.patcher.patch;
                        public class Patch {
                          public String getName() { return "Nullable compatibility"; }
                          public String getDescription() { return null; }
                          public java.util.$collection<Compatible> getCompatiblePackages() {
                            return java.util.$collection.of(new Compatible());
                          }
                          public static class Compatible {
                            public String getName() { return "com.runtime.app"; }
                            public java.util.Set<String> getVersions() { return $versions; }
                          }
                        }"""
                ) { jar, artifact ->
                    System.setProperty("morphe.patcher.classpath", jar.path)
                    val patch = assertNotNull(generateMorphePatchList(artifact.toURI())).single().jsonObject
                    assertEquals(JsonNull, patch["description"])
                    val compatible = patch.getValue("compatiblePackages").jsonObject.getValue("com.runtime.app")
                    when (versions) {
                        "null" -> assertEquals(JsonNull, compatible)
                        "java.util.Set.of()" -> assertEquals(JsonArray(emptyList()), compatible)
                        else -> assertEquals(listOf("1.0"), compatible.jsonArray.map { it.jsonPrimitive.content })
                    }
                }
    }

    @Test fun repeatedCompatibilityRetainsVersionsAndUnrestrictedLinksAcrossRuntimes() {
        for (morphe in listOf(false, true)) for (unrestricted in listOf(false, true)) {
            val namespace = if (morphe) "app.morphe" else "app.revanced"
            val method = if (morphe) "loadPatchesFromJar(java.util.Set files)"
                else "getPatches(java.util.List<String> names, ClassLoader loader)"
            withRuntime(
                "${namespace.replace('.', '/')}/patcher/patch/PatchKt.java",
                """package $namespace.patcher.patch;
                   public class PatchKt {
                     public static java.util.List<app.revanced.patcher.patch.Patch> $method {
                       return java.util.List.of(new app.revanced.patcher.patch.Patch());
                     }
                   }""",
                patchSource = """package app.revanced.patcher.patch;
                    public class Patch {
                      public String getName() { return "Repeated compatibility"; }
                      public String getDescription() { return null; }
                      public java.util.List<Compatible> getCompatiblePackages() {
                        return java.util.List.of(
                          new Compatible(java.util.List.of("1.0", "1.0")),
                          new Compatible(java.util.List.of("2.0", "1.0")),
                          new Compatible(${if (unrestricted) "null" else "java.util.List.of()"}));
                      }
                      public static class Compatible {
                        private final java.util.List<String> versions;
                        Compatible(java.util.List<String> versions) { this.versions = versions; }
                        public String getName() { return "com.runtime.app"; }
                        public java.util.List<String> getVersions() { return versions; }
                      }
                    }"""
            ) { jar, artifact ->
                System.setProperty(if (morphe) "morphe.patcher.classpath" else "revanced.patcher22.classpath", jar.path)
                val patches = if (morphe) assertNotNull(generateMorphePatchList(artifact.toURI()))
                    else Json.parseToJsonElement(generatePatchesFromUrl(artifact.toURI())).jsonArray
                val compatible = patches.single().jsonObject.getValue("compatiblePackages")
                val restricted = if (unrestricted) {
                    val entries = compatible.jsonArray.map { it.jsonObject }
                    assertEquals(2, entries.size)
                    assertEquals(JsonNull, entries.first().getValue("versions"))
                    entries.last().getValue("versions")
                } else compatible.jsonObject.getValue("com.runtime.app")
                assertEquals(listOf("1.0", "2.0"), restricted.jsonArray.map { it.jsonPrimitive.content })
            }
        }
    }

    private fun checkPatch(patches: JsonArray) {
        val patch = patches.single().jsonObject
        assertEquals("Runtime patch", patch["name"]?.jsonPrimitive?.content)
        assertEquals(listOf("1.0"), patch.getValue("compatiblePackages").jsonObject
            .getValue("com.runtime.app").jsonArray.map { it.jsonPrimitive.content })
    }

    private fun withRuntime(
        path: String, facade: String, patchSource: String? = null,
        extraSources: Map<String, String> = emptyMap(), run: (File, File) -> Unit
    ) {
        val root = createTempDirectory("isolated-runtime-").toFile()
        val properties = listOf("revanced.patcher21.classpath", "revanced.patcher22.classpath", "morphe.patcher.classpath")
        val previous = properties.associateWith(System::getProperty)
        try {
            val sources = extraSources + mapOf(path to facade, "app/revanced/patcher/patch/Patch.java" to (patchSource ?: """
                package app.revanced.patcher.patch;
                public class Patch {
                  public String getName() { return "Runtime patch"; }
                  public String getDescription() { return "Isolated runtime"; }
                  public java.util.Set<Compatible> getCompatiblePackages() {
                    return java.util.Set.of(new Compatible());
                  }
                  public static class Compatible {
                    public String getName() { return "com.runtime.app"; }
                    public java.util.Set<String> getVersions() { return java.util.Set.of("1.0"); }
                  }
                }
            """))
            val files = sources.map { (name, text) ->
                File(root, name).apply { parentFile.mkdirs(); writeText(text) }
            }
            val classes = File(root, "classes").apply { mkdir() }
            assertEquals(0, ToolProvider.getSystemJavaCompiler().run(null, null, null,
                "-classpath", File(Unit::class.java.protectionDomain.codeSource.location.toURI()).path,
                "-d", classes.path, *files.map { it.path }.toTypedArray()))
            val (bundleClasses, runtimeClasses) = classes.walkTopDown().filter { it.isFile }
                .partition { it.startsWith(File(classes, "fixture")) }
            val jar = File(root, "runtime.jar")
            JarOutputStream(jar.outputStream()).use { output ->
                runtimeClasses.forEach {
                    output.putNextEntry(JarEntry(it.relativeTo(classes).invariantSeparatorsPath))
                    output.write(it.readBytes()); output.closeEntry()
                }
            }
            val artifact = File(root, "fixture.rvp")
            JarOutputStream(artifact.outputStream()).use {
                it.putNextEntry(JarEntry("fixture/BundleMarker.class"))
                it.write(fixtureJvmClass())
                it.closeEntry()
                it.putNextEntry(JarEntry("fixture/private.txt"))
                it.closeEntry()
                for (file in bundleClasses) {
                    it.putNextEntry(JarEntry(file.relativeTo(classes).invariantSeparatorsPath))
                    it.write(file.readBytes()); it.closeEntry()
                }
            }
            run(jar, artifact)
        } finally {
            previous.forEach { (key, value) ->
                if (value == null) System.clearProperty(key) else System.setProperty(key, value)
            }
            root.deleteRecursively()
        }
    }
}
