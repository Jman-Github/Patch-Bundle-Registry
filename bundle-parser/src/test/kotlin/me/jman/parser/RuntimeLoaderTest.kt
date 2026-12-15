package me.jman.parser

import java.io.File
import java.util.jar.JarEntry
import java.util.jar.JarOutputStream
import javax.tools.ToolProvider
import kotlin.io.path.createTempDirectory
import kotlin.test.*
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
        ).restrictWorkerEnvironment().redirectErrorStream(true).redirectOutput(log).start()
        try {
            assertTrue(worker.waitFor(30, java.util.concurrent.TimeUnit.SECONDS), "Worker timed out")
            assertEquals(expectedExit, worker.exitValue(), log.readText())
            return Json.parseToJsonElement(output.readText())
        } finally {
            if (worker.isAlive) worker.destroyForcibly()
        }
    }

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
