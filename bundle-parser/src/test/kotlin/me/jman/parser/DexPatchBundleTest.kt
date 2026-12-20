package me.jman.parser

import com.android.tools.smali.smali.Smali
import com.android.tools.smali.smali.SmaliOptions
import java.io.File
import java.net.URLClassLoader
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.jar.JarEntry
import java.util.jar.JarFile
import java.util.jar.JarOutputStream
import kotlin.io.path.createTempDirectory
import kotlin.test.*
import kotlinx.serialization.json.*
import org.objectweb.asm.*

class DexPatchBundleTest {
    private fun dex(root: File, name: String, patch: Boolean, stringToken: Boolean = false,
                    annotation: String? = null): File {
        val source = File(root, "$name.smali").apply {
            writeText("""
                .class public Lfixture/$name;
                .super Ljava/lang/Object;
                ${if (annotation == null) "" else ".annotation runtime Lfixture/$annotation;\n.end annotation"}
                ${if (stringToken) ".field public static final token:Ljava/lang/String; = \"Ljava/util/Object;\"" else ""}
                ${if (patch) """
                .annotation runtime Lapp/revanced/patcher/patch/annotation/Patch;
                    name = "DEX patch"
                .end annotation
                """ else ""}
                .method public static name-impl(Ljava/lang/Object;)Ljava/lang/Object;
                    .registers 1
                    return-object p0
                .end method
            """.trimIndent())
        }
        val target = File(root, "$name.dex")
        assertTrue(Smali.assemble(SmaliOptions().apply { outputDexFile = target.path }, source.path))
        return target
    }
    private fun archive(file: File, entries: Map<String, ByteArray>): File = file.apply {
        JarOutputStream(outputStream()).use { jar ->
            entries.forEach { (name, bytes) ->
                jar.putNextEntry(JarEntry(name)); jar.write(bytes); jar.closeEntry()
            }
        }
    }

    private fun jvmClass(name: String): ByteArray = ClassWriter(0).apply {
        visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/$name", null, "java/lang/Object", null)
        visitEnd()
    }.toByteArray()

    private fun classWithPatchDependencies(dependencies: List<String>?, priorities: IntArray? = null): ByteArray = ClassWriter(0).apply {
        visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/Annotated", null, "java/lang/Object", null)
        val annotation = visitAnnotation("Lapp/revanced/patcher/patch/annotation/Patch;", true)
        annotation.visit("name", "Annotated")
        if (dependencies != null) {
            val array = annotation.visitArray("dependencies")
            dependencies.forEach { array.visit(null, Type.getObjectType(it)) }
            array.visitEnd()
        }
        priorities?.let { annotation.visit("priorities", it) }
        annotation.visitEnd()
        visitEnd()
    }.toByteArray()

    @Test fun annotationArraysAreComparedInTheirOriginalOrder() {
        val first = classWithPatchDependencies(listOf("fixture/A", "fixture/B"))
        val reordered = classWithPatchDependencies(listOf("fixture/B", "fixture/A"))
        assertNotEquals(patchMetadataSignature(first), patchMetadataSignature(reordered))
        assertEquals(patchMetadataSignature(first), patchMetadataSignature(first.copyOf()))
        assertNotEquals(patchMetadataSignature(classWithPatchDependencies(null)),
            patchMetadataSignature(classWithPatchDependencies(emptyList())))
        assertEquals(patchMetadataSignature(classWithPatchDependencies(emptyList(), intArrayOf(1, 2))),
            patchMetadataSignature(classWithPatchDependencies(emptyList(), intArrayOf(1, 2))))
        assertNotEquals(patchMetadataSignature(classWithPatchDependencies(emptyList(), intArrayOf(1, 2))),
            patchMetadataSignature(classWithPatchDependencies(emptyList(), intArrayOf(2, 1))))
    }

    @Test fun hybridJvmOnlyIndirectAnnotationIsAConflict() = checkHybridAnnotation("Alias", null)

    @Test fun hybridDexOnlyIndirectAnnotationIsAConflict() = checkHybridAnnotation(null, "Alias")

    @Test fun hybridMatchingIndirectAnnotationsAreAccepted() = checkHybridAnnotation("Alias", "Alias")

    @Test fun hybridUnrelatedAnnotationsDoNotAffectTheInventory() = checkHybridAnnotation("Helper", null)

    @Test fun hybridUnrelatedPatcherMetadataIsNotAPatch() = checkHybridAnnotation("BuildHelper", null)

    private fun checkHybridAnnotation(jvm: String?, dexAlias: String?) {
        val root = createTempDirectory("hybrid-annotation-").toFile()
        fun definition(name: String, vararg annotations: String) = ClassWriter(0).apply {
            val flags = if (name == "Overlap") 0 else Opcodes.ACC_ANNOTATION or Opcodes.ACC_INTERFACE or Opcodes.ACC_ABSTRACT
            visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC or flags, "fixture/$name", null, "java/lang/Object", null)
            for (descriptor in annotations) visitAnnotation(descriptor, true).apply {
                if (descriptor.endsWith("/Name;")) visit("name", "Indirect patch")
                visitEnd()
            }
            visitEnd()
        }.toByteArray()
        try {
            val file = archive(File(root, "hybrid.jar"), mapOf(
                "fixture/Metadata.class" to definition("Metadata", "Lfixture/Alias;", "Lapp/revanced/patcher/annotation/Name;"),
                "fixture/Alias.class" to definition("Alias", "Lfixture/Metadata;"),
                "fixture/Helper.class" to definition("Helper", "Lfixture/Helper;"),
                "fixture/BuildHelper.class" to definition("BuildHelper", "Lvendor/patcher/BuildInfo;"),
                "fixture/Overlap.class" to definition("Overlap", *listOfNotNull(jvm?.let { "Lfixture/$it;" }).toTypedArray()),
                "classes.dex" to dex(root, "Overlap", false, annotation = dexAlias).readBytes(),
                "classes2.dex" to dex(root, "Independent", true).readBytes()))
            fun inspect() = jvmInspectionArtifact(file, File(root, "out"))
            if ((jvm == "Alias") != (dexAlias == "Alias")) {
                assertFailsWith<IncompletePatchInventory> { inspect() }
            } else {
                val names = parseLegacyPatchBundle(inspect()).map { it.jsonObject.getValue("name").jsonPrimitive.content }
                assertEquals(if (jvm == "Alias") listOf("DEX patch", "Indirect patch") else listOf("DEX patch"), names.sorted())
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun overlappingJvmAndDexClassShapesMustMatch() {
        fun defined(superName: String, interfaces: Array<String> = emptyArray()): ByteArray = ClassWriter(0).apply {
            visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/Shape", null, superName, interfaces)
            visitEnd()
        }.toByteArray()
        val original = defined("java/lang/Object")
        assertTrue(equivalentHybridClassShape(original, defined("java/lang/Object")))
        assertFalse(equivalentHybridClassShape(original, defined("fixture/Other")))
        assertFalse(equivalentHybridClassShape(original, defined("java/lang/Object", arrayOf("java/io/Serializable"))))
    }

    @Test fun patchExportSignaturesIncludeFullReturnTypes() {
        val root = createTempDirectory("patch-typed-exports-").toFile()
        fun patchSubclass(name: String): ByteArray = ClassWriter(0).apply {
            visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/$name", null,
                "app/revanced/patcher/patch/Patch", null)
            visitEnd()
        }.toByteArray()
        fun owner(returnType: String): ByteArray = ClassWriter(0).apply {
            visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/Owner", null, "java/lang/Object", null)
            visitMethod(Opcodes.ACC_PUBLIC or Opcodes.ACC_STATIC, "getPatch", "()Lfixture/$returnType;", null, null)
                .apply { visitCode(); visitInsn(Opcodes.ACONST_NULL); visitInsn(Opcodes.ARETURN); visitMaxs(1, 0); visitEnd() }
            visitEnd()
        }.toByteArray()
        try {
            val shared = mapOf("fixture/BytecodePatch.class" to patchSubclass("BytecodePatch"),
                "fixture/ResourcePatch.class" to patchSubclass("ResourcePatch"))
            val jvm = archive(File(root, "jvm.jar"), shared +
                ("fixture/Owner.class" to owner("BytecodePatch")))
            val dex = archive(File(root, "dex.jar"), shared +
                ("fixture/Owner.class" to owner("ResourcePatch")))
            val namespace = "app/revanced/patcher"
            val overlaps = setOf("fixture/Owner.class")
            assertEquals(1, declaredPatchExportCount(jvm, namespace))
            assertEquals(1, declaredPatchExportCount(dex, namespace))
            assertTrue(dexExports(jvm, jvm, overlaps).accepts(namespace))
            assertFalse(dexExports(jvm, dex, overlaps).accepts(namespace))
            assertFalse(dexExports(dex, jvm, overlaps).accepts(namespace))
        } finally { root.deleteRecursively() }
    }

    @Test fun malformedClassDataCannotPassAsAnIncompleteTranslation() {
        val root = createTempDirectory("malformed-dex-class-").toFile()
        try {
            val bytes = dex(root, "Broken", true).readBytes()
            val data = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
            val classDefinitions = data.getInt(100)
            // Keep the class identity/annotations intact, but point its method
            // data beyond EOF. dex2jar's default reader logs and suppresses this.
            data.putInt(classDefinitions + 24, bytes.size + 16)
            val input = archive(File(root, "broken.mpp"), mapOf("classes.dex" to bytes))
            assertFailsWith<IncompletePatchInventory> {
                jvmInspectionArtifact(input, File(root, "work"))
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun malformedDexStringIsAnArchiveRejection() {
        val root = createTempDirectory("dex-encoding-").toFile()
        try {
            val bytes = dex(root, "Broken", true).readBytes()
            val name = "Lfixture/Broken;".encodeToByteArray()
            val offset = (0..bytes.size - name.size).first { bytes.copyOfRange(it, it + name.size).contentEquals(name) }
            bytes[offset] = 0xff.toByte()
            val input = archive(File(root, "broken.mpp"), mapOf("classes.dex" to bytes))
            val output = File(root, "failure.json")
            val worker = ProcessBuilder(File(System.getProperty("java.home"), "bin/java").absolutePath,
                "-cp", File("build/install/bundle-parser/lib/*").absolutePath, "me.jman.parser.MainKt",
                "--prepare-dex", "Morphe:V1", input.path, output.path)
                .restrictWorkerEnvironment().redirectErrorStream(true).redirectOutput(File(root, "worker.log")).start()
            try {
                assertTrue(worker.waitFor(30, java.util.concurrent.TimeUnit.SECONDS))
                assertContains(output.readText(), "UTFDataFormatException")
                assertEquals(2, worker.exitValue())
            } finally { if (worker.isAlive) worker.destroyForcibly() }
        } finally { root.deleteRecursively() }
    }

    @Test fun overlappingMethodsStillRequireValidInvokeRegisters() = checkInvokes(overlap = true)

    @Test fun translatedMethodsRequireValidInvokeRegisters() = checkInvokes(overlap = false)

    @Test fun overlappingMethodsRejectInvalidMethodIndexes() = checkInvokes(overlap = true, badIndex = true)

    @Test fun translatedMethodsRejectInvalidMethodIndexes() = checkInvokes(overlap = false, badIndex = true)

    @Test fun overlappingSwitchRequiresValidTargets() = checkSwitch(overlap = true)

    @Test fun translatedSwitchRequiresValidTargets() = checkSwitch(overlap = false)

    @Test fun overlappingSwitchRequiresMatchingPayload() = checkSwitch(overlap = true, secondKey = 3)

    @Test fun translatedSwitchRequiresMatchingPayload() = checkSwitch(overlap = false, secondKey = 3)

    private fun checkSwitch(overlap: Boolean, secondKey: Int = 2) {
        val root = createTempDirectory("dex-switch-").toFile()
        try {
            val source = File(root, "Helper.smali").apply { writeText("""
                .class public Lfixture/Helper;
                .super Ljava/lang/Object;
                .method public static choose(I)V
                    .registers 1
                    sparse-switch p0, :table
                    :done
                    return-void
                    :table
                    .sparse-switch
                        0x1 -> :done
                        0x$secondKey -> :done
                    .end sparse-switch
                .end method
            """.trimIndent()) }
            val target = File(root, "helper.dex")
            assertTrue(Smali.assemble(SmaliOptions().apply { outputDexFile = target.path }, source.path))
            val bytes = target.readBytes()
            val entries = mutableMapOf("classes.dex" to dex(root, "Patch", true).readBytes(), "classes2.dex" to bytes)
            if (overlap) entries["fixture/Helper.class"] = jvmClass("Helper")
            fun inspect(name: String) = jvmInspectionArtifact(archive(File(root, "$name.mpp"), entries), File(root, name))
            inspect("valid")
            // Keep the sparse payload but change the opcode to packed-switch.
            // With key 3 even the wrongly decoded targets point to a valid label.
            val data = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
            val offset = (0..bytes.size - 10 step 2).single {
                data.getShort(it).toInt() == 0x2c && data.getInt(it + 2) == 4 && data.getShort(it + 8).toInt() == 0x200
            }
            bytes[offset] = 0x2b
            assertFailsWith<IncompletePatchInventory> { inspect("broken") }
        } finally { root.deleteRecursively() }
    }

    private fun checkInvokes(overlap: Boolean, badIndex: Boolean = false) {
        val root = createTempDirectory("dex-invoke-").toFile()
        try {
            val patch = dex(root, "Patch", true).readBytes()
            fun inspect(name: String, invocation: String) {
                val source = File(root, "Helper.smali").apply { writeText("""
                    .class public Lfixture/Helper;
                    .super Ljava/lang/Object;
                    .method public static example(J)V
                        .registers 2
                        $invocation
                        return-void
                    .end method
                """.trimIndent()) }
                val target = File(root, "$name.dex")
                assertTrue(Smali.assemble(SmaliOptions().apply { outputDexFile = target.path }, source.path))
                val bytes = target.readBytes()
                if (name == "bad-index") {
                    // invoke-static/range {v0 .. v1}, method@BBBB followed by return-void.
                    val code = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
                    val offset = (0..bytes.size - 8 step 2).single {
                        code.getShort(it).toInt() == 0x0277 && code.getInt(it + 4) == 0x000e0000
                    }
                    code.putShort(offset + 2, -1)
                }
                val entries = mutableMapOf("classes.dex" to patch, "classes2.dex" to bytes)
                if (overlap) entries["fixture/Helper.class"] = jvmClass("Helper")
                val input = archive(File(root, "$name.mpp"), entries)
                jvmInspectionArtifact(input, File(root, name))
            }
            val wide = "invoke-static/range {p0 .. p1}, Ljava/lang/Long;->toString(J)Ljava/lang/String;"
            inspect("valid", wide)
            if (badIndex) {
                assertFailsWith<IncompletePatchInventory> { inspect("bad-index", wide) }
                return
            }
            assertFailsWith<IncompletePatchInventory> {
                inspect("missing", "invoke-static {}, Ljava/lang/Integer;->toString(I)Ljava/lang/String;")
            }
            assertFailsWith<IncompletePatchInventory> {
                inspect("short", "invoke-static {p0}, Ljava/lang/Long;->toString(J)Ljava/lang/String;")
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun multidexPreservesInventoryResourcesAndKotlinMethodNames() {
        val root = createTempDirectory("dex-patch-").toFile()
        try {
            val first = dex(root, "First", true).readBytes()
            val second = dex(root, "Second", false).readBytes()
            val large = ByteArray(16387) { it.toByte() }
            val input = archive(File(root, "patches.mpp"), mapOf(
                "classes.dex" to first, "classes2.dex" to second,
                "fixture/large.bin" to large, "fixture/empty.bin" to byteArrayOf(),
                "fixture/resource.txt" to "preserved".toByteArray()))
            val originalHash = sha256(input)
            val converted = jvmInspectionArtifact(input, File(root, "work"))
            assertEquals(originalHash, sha256(input))
            assertNotEquals(input, converted)
            assertFailsWith<IncompletePatchInventory> {
                jvmInspectionArtifact(input, File(root, "wrong-family"), "app/morphe/patcher")
            }
            JarFile(converted).use {
                assertNotNull(it.getJarEntry("fixture/First.class"))
                assertNotNull(it.getJarEntry("fixture/Second.class"))
                kotlin.test.assertContentEquals(large, it.getInputStream(it.getJarEntry("fixture/large.bin")).readBytes())
                assertEquals(0L, it.getJarEntry("fixture/empty.bin").size)
                assertEquals("preserved", it.getInputStream(it.getJarEntry("fixture/resource.txt")).reader().readText())
            }
            assertEquals("DEX patch", parseLegacyPatchBundle(converted)[0].jsonObject["name"]!!.jsonPrimitive.content)
            URLClassLoader(arrayOf(converted.toURI().toURL()), javaClass.classLoader).use {
                for (name in listOf("First", "Second")) {
                    val method = it.loadClass("fixture.$name").getMethod("name-impl", Any::class.java)
                    assertEquals("value", method.invoke(null, "value"))
                }
            }
            val duplicate = archive(File(root, "duplicate.mpp"),
                mapOf("classes.dex" to first, "classes2.dex" to first))
            assertFailsWith<IllegalArgumentException> { jvmInspectionArtifact(duplicate, File(root, "duplicate")) }
            val helpers = archive(File(root, "helpers.mpp"), mapOf("classes.dex" to second))
            assertFailsWith<IncompletePatchInventory> { jvmInspectionArtifact(helpers, File(root, "helpers")) }
            val extension = archive(File(root, "extension.mpp"), mapOf("extensions/classes.dex" to first))
            assertFalse(hasRootPatchDex(extension))
            assertFailsWith<IncompletePatchInventory> { jvmInspectionArtifact(extension, File(root, "extension")) }
        } finally { root.deleteRecursively() }
    }

    @Test fun mixedJvmAndDexBundlesIncludeBothWithoutTranslatingUnapprovedDexEntries() {
        val root = createTempDirectory("mixed-dex-patch-").toFile()
        try {
            val patchDex = dex(root, "Patch", true).readBytes()
            val unrelatedDex = dex(root, "Unapproved", true).readBytes()
            val input = archive(File(root, "mixed.mpp"), mapOf(
                "fixture/Helper.class" to jvmClass("Helper"),
                "classes.dex" to patchDex,
                "classes2.dex" to dex(root, "Helper", false).readBytes(),
                "classes-extra.dex" to unrelatedDex,
                "extensions/classes.dex" to unrelatedDex))
            val hash = sha256(input)
            val converted = jvmInspectionArtifact(input, File(root, "converted"))
            assertEquals(hash, sha256(input))
            // Only classes without JVM originals need executable DEX bodies.
            JarFile(File(root, "converted/translated.jar")).use { jar ->
                fun hasCode(name: String): Boolean {
                    var code = false
                    ClassReader(jar.getInputStream(jar.getJarEntry("fixture/$name.class"))).accept(
                        object : ClassVisitor(Opcodes.ASM9) {
                            override fun visitMethod(access: Int, name: String, descriptor: String,
                                                     signature: String?, exceptions: Array<out String>?) =
                                object : MethodVisitor(Opcodes.ASM9) {
                                    override fun visitCode() { code = true }
                                }
                        }, 0)
                    return code
                }
                assertTrue(hasCode("Patch"))
                assertFalse(hasCode("Helper"))
            }
            JarFile(converted).use { jar ->
                assertContentEquals(jvmClass("Helper"), jar.getInputStream(jar.getJarEntry("fixture/Helper.class")).readBytes())
                assertNotNull(jar.getJarEntry("fixture/Patch.class"))
                assertNull(jar.getJarEntry("fixture/Unapproved.class"))
                assertContentEquals(unrelatedDex,
                    jar.getInputStream(jar.getJarEntry("extensions/classes.dex")).readBytes())
            }
            assertEquals(1, parseLegacyPatchBundle(converted).size)
            val collision = archive(File(root, "collision.mpp"), mapOf(
                "classes.dex" to patchDex, "classes2.dex" to unrelatedDex,
                "fixture/Patch.class" to jvmClass("Patch"),
                "META-INF/EXAMPLE.SF" to "old signature".toByteArray(),
                "META-INF/EXAMPLE.RSA" to "old certificate".toByteArray()))
            assertFailsWith<IncompletePatchInventory> {
                jvmInspectionArtifact(collision, File(root, "collision"))
            }
            val signedResources = archive(File(root, "signed-resources.mpp"), mapOf(
                "classes.dex" to patchDex,
                "META-INF/EXAMPLE.SF" to "old signature".toByteArray(),
                "META-INF/EXAMPLE.RSA" to "old certificate".toByteArray()))
            val unsigned = jvmInspectionArtifact(signedResources, File(root, "signed"))
            JarFile(unsigned).use { jar ->
                assertNull(jar.getJarEntry("META-INF/EXAMPLE.SF"))
                assertNull(jar.getJarEntry("META-INF/EXAMPLE.RSA"))
            }
            val malformed = archive(File(root, "malformed.mpp"), mapOf(
                "fixture/Helper.class" to jvmClass("Helper"),
                "classes.dex" to ByteArray(112) { 1 }))
            assertFailsWith<IncompletePatchInventory> {
                jvmInspectionArtifact(malformed, File(root, "malformed"))
            }
            val compressedOversize = archive(File(root, "expanded.mpp"), mapOf(
                "classes.dex" to patchDex,
                "fixture/Patch.class" to ByteArray(MAX_PATCH_CLASS_BYTES + 1)))
            assertTrue(compressedOversize.length() < 100_000)
            assertFailsWith<IllegalArgumentException> {
                jvmInspectionArtifact(compressedOversize, File(root, "expanded"))
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun productionHybridBundleRetainsJvmClassesAndDexOnlyHelpers() {
        val fixtures = System.getenv("CATALOG_NON_JVM_AUDIT") ?: return
        val source = File(fixtures, "ang3lo043.mpp")
        assertTrue(source.isFile, "Missing ang3lo043.mpp production audit fixture")
        val root = createTempDirectory("production-hybrid-").toFile()
        try {
            val converted = jvmInspectionArtifact(source, File(root, "converted"), "app/morphe/patcher")
            JarFile(source).use { original ->
                JarFile(converted).use { hybrid ->
                    val overlap = "app/template/patches/aaad/premium/AAADPremiumPatchKt.class"
                    assertContentEquals(original.getInputStream(original.getJarEntry(overlap)).readBytes(),
                        hybrid.getInputStream(hybrid.getJarEntry(overlap)).readBytes())
                    assertNotNull(hybrid.getJarEntry("app/template/patches/aaad/premium/AAADPremiumPatchKt\$0.class"))
                    assertTrue(hybrid.entries().asSequence().count { it.name.endsWith(".class") } >
                        original.entries().asSequence().count { it.name.endsWith(".class") })
                }
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun validDexStringConstantCannotBeMistakenForAnInvalidType() {
        val root = createTempDirectory("dex-string-").toFile()
        try {
            val input = archive(File(root, "string.mpp"), mapOf(
                "classes.dex" to dex(root, "Literal", true, stringToken = true).readBytes()))
            val converted = jvmInspectionArtifact(input, File(root, "converted"))
            assertEquals(1, parseLegacyPatchBundle(converted).size)
        } finally { root.deleteRecursively() }
    }

    @Test fun productionDexClassesHaveValidJvmClassFileStructure() {
        val fixtures = System.getenv("CATALOG_NON_JVM_AUDIT") ?: return
        val root = createTempDirectory("production-dex-").toFile()
        try {
            for (version in listOf("pixel100", "pixel101")) {
                val source = File(fixtures, "$version.mpp")
                assertTrue(source.isFile)
                val converted = jvmInspectionArtifact(source, File(root, version))
                URLClassLoader(arrayOf(converted.toURI().toURL()), javaClass.classLoader).use { loader ->
                    JarFile(converted).use { jar ->
                        for (entry in jar.entries().asSequence().filter { it.name.endsWith(".class") }) {
                            try {
                                loader.loadClass(entry.name.removeSuffix(".class").replace('/', '.'))
                            } catch (error: ClassFormatError) {
                                fail("Invalid $version class ${entry.name}: ${error.message}")
                            } catch (_: NoClassDefFoundError) {
                                // Android and patcher dependencies are supplied by the runtime worker.
                            }
                        }
                    }
                }
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun translatorFallbackFramesUseTheRealObjectType() {
        val writer = ClassWriter(0)
        writer.visit(Opcodes.V1_8, Opcodes.ACC_PUBLIC, "fixture/Frames", null, "java/lang/Object", null)
        val method = writer.visitMethod(Opcodes.ACC_PUBLIC or Opcodes.ACC_STATIC, "identity",
            "(Ljava/lang/Object;)Ljava/lang/Object;", null, null)
        method.visitCode()
        val branch = Label()
        method.visitVarInsn(Opcodes.ALOAD, 0); method.visitJumpInsn(Opcodes.IFNONNULL, branch)
        method.visitInsn(Opcodes.ACONST_NULL); method.visitInsn(Opcodes.ARETURN)
        method.visitLabel(branch)
        method.visitFrame(Opcodes.F_FULL, 1, arrayOf("java/util/Object"), 0, emptyArray())
        method.visitVarInsn(Opcodes.ALOAD, 0); method.visitInsn(Opcodes.ARETURN)
        method.visitMaxs(1, 1); method.visitEnd(); writer.visitEnd()
        val fixed = correctTranslatorFrames(writer.toByteArray())
        val loader = object : ClassLoader(javaClass.classLoader) {
            fun load() = defineClass("fixture.Frames", fixed, 0, fixed.size)
        }
        assertEquals("value", loader.load().getMethod("identity", Any::class.java).invoke(null, "value"))
    }

    @Test fun translatedLegacyInterfaceStaticMethodsRequireJava8ClassVersion() {
        val writer = ClassWriter(0)
        writer.visit(Opcodes.V1_6, Opcodes.ACC_PUBLIC or Opcodes.ACC_INTERFACE or Opcodes.ACC_ABSTRACT,
            "fixture/LegacyInterface", null, "java/lang/Object", null)
        val method = writer.visitMethod(
            Opcodes.ACC_PUBLIC or Opcodes.ACC_STATIC or Opcodes.ACC_SYNTHETIC, "value", "()I", null, null)
        method.visitCode()
        method.visitInsn(Opcodes.ICONST_1)
        method.visitInsn(Opcodes.IRETURN)
        method.visitMaxs(1, 0)
        method.visitEnd()
        writer.visitEnd()
        val fixed = correctTranslatorFrames(writer.toByteArray())
        assertEquals(Opcodes.V1_8, ClassReader(fixed).readShort(6).toInt())
        val loader = object : ClassLoader(javaClass.classLoader) {
            fun load() = defineClass("fixture.LegacyInterface", fixed, 0, fixed.size)
        }
        assertEquals(1, (loader.load().getMethod("value").invoke(null) as Number).toInt())
    }
}
