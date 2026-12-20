package me.jman.parser

import com.android.tools.smali.dexlib2.Opcode
import com.android.tools.smali.dexlib2.dexbacked.DexBackedDexFile
import com.android.tools.smali.dexlib2.iface.instruction.OffsetInstruction
import com.android.tools.smali.dexlib2.iface.instruction.SwitchPayload
import com.googlecode.d2j.CallSite
import com.googlecode.d2j.DexLabel
import com.googlecode.d2j.Method
import com.googlecode.d2j.Proto
import com.googlecode.d2j.dex.Dex2jar
import com.googlecode.d2j.dex.DexExceptionHandler
import com.googlecode.d2j.node.DexMethodNode
import com.googlecode.d2j.reader.BaseDexFileReader
import com.googlecode.d2j.reader.DexFileReader
import com.googlecode.d2j.reader.MultiDexFileReader
import com.googlecode.d2j.reader.Op
import com.googlecode.d2j.visitors.DexClassVisitor
import com.googlecode.d2j.visitors.DexCodeVisitor
import com.googlecode.d2j.visitors.DexFileVisitor
import com.googlecode.d2j.visitors.DexMethodVisitor
import java.io.File
import java.util.jar.JarEntry
import java.util.jar.JarFile
import java.util.jar.JarOutputStream
import org.objectweb.asm.*

private val rootDex = Regex("classes(?:[2-9]|[1-9][0-9]+)?\\.dex")
private const val MAX_DEX_BYTES = 32 * 1024 * 1024
private const val MAX_CONVERTED_BYTES = 32 * 1024 * 1024

/** Only root patch DEX files qualify; extensions/classes.dex is application code. */
internal fun hasRootPatchDex(file: File): Boolean = JarFile(file).use { jar ->
    jar.entries().asSequence().any { entry ->
        if (!rootDex.matches(entry.name) || entry.size !in 112..MAX_DEX_BYTES.toLong()) return@any false
        try {
            jar.getInputStream(entry).use { it.readNBytes(4).contentEquals(byteArrayOf(100, 101, 120, 10)) }
        } catch (_: SecurityException) {
            // Verification of this entry failed after the archive opened successfully.
            throw java.util.zip.ZipException("Invalid signed patch DEX")
        }
    }
}

// Invalid roots still require inspection: a broken hybrid must not pass as JVM-only.
internal fun hasRootDexEntry(file: File): Boolean = JarFile(file).use { jar ->
    jar.entries().asSequence().any { !it.isDirectory && rootDex.matches(it.name) }
}

// Validate instructions before translation so malformed input is distinct from
// a converter failure. Forward instructions only for classes missing on the JVM.
private class CheckedCodeVisitor(target: DexCodeVisitor?) : DexCodeVisitor(target) {
    private var registers = 0

    override fun visitRegister(total: Int) {
        registers = total
        super.visitRegister(total)
    }

    override fun visitStmt0R(op: Op) {
        // DexFileReader reports some errors, including bad indexes, as an opcode.
        if (op == Op.BAD_OP) throw IncompletePatchInventory("Invalid DEX instruction")
        super.visitStmt0R(op)
    }

    override fun visitPackedSwitchStmt(op: Op, register: Int, first: Int, labels: Array<out DexLabel?>) {
        checkSwitch(register, labels)
        super.visitPackedSwitchStmt(op, register, first, labels)
    }

    override fun visitSparseSwitchStmt(op: Op, register: Int, cases: IntArray, labels: Array<out DexLabel?>) {
        checkSwitch(register, labels)
        super.visitSparseSwitchStmt(op, register, cases, labels)
    }

    private fun checkSwitch(register: Int, labels: Array<out DexLabel?>) {
        // The reader scans the payload kind but decodes targets by opcode.
        if (register !in 0 until registers || labels.any { it == null })
            throw IncompletePatchInventory("Invalid DEX switch")
    }

    override fun visitMethodStmt(op: Op, args: IntArray, method: Method) {
        checkInvoke(args, method.proto, op != Op.INVOKE_STATIC && op != Op.INVOKE_STATIC_RANGE)
        super.visitMethodStmt(op, args, method)
    }

    override fun visitMethodStmt(op: Op, args: IntArray, callSite: CallSite) {
        checkInvoke(args, callSite.methodProto, false)
        super.visitMethodStmt(op, args, callSite)
    }

    override fun visitMethodStmt(op: Op, args: IntArray, method: Method, proto: Proto) {
        checkInvoke(args, proto, true)
        super.visitMethodStmt(op, args, method, proto)
    }

    private fun checkInvoke(args: IntArray, proto: Proto, receiver: Boolean) {
        var index = if (receiver) 1 else 0
        for (type in proto.parameterTypes) {
            if (type == "J" || type == "D") {
                if (index + 1 >= args.size || args[index + 1] != args[index] + 1)
                    throw IncompletePatchInventory("Invalid wide DEX invoke argument")
                index++
            }
            index++
        }
        if (index != args.size || args.any { it !in 0 until registers })
            throw IncompletePatchInventory("Invalid DEX invoke registers")
    }
}

// A converter limitation is not evidence that the publisher's DEX is invalid.
internal class DexTranslationFailure(cause: Exception) : Exception("Could not translate patch DEX", cause)

// dex2jar's labels alone cannot prove the payload matches the opcode. A sparse
// key can look like a valid packed target. Check offsets in code units per method.
private fun validateSwitchPayloads(bytes: ByteArray) {
    for (owner in DexBackedDexFile(null, bytes).classes) for (method in owner.methods) {
        val instructions = method.implementation?.instructions ?: continue
        var offset = 0
        var switches: MutableList<Pair<Int, Opcode>>? = null
        var payloads: MutableMap<Int, Opcode>? = null
        for (instruction in instructions) {
            when (val op = instruction.opcode) {
                Opcode.PACKED_SWITCH, Opcode.SPARSE_SWITCH -> {
                    val target = Math.addExact(offset, (instruction as OffsetInstruction).codeOffset)
                    if (switches == null) switches = mutableListOf()
                    switches += target to if (op == Opcode.PACKED_SWITCH) Opcode.PACKED_SWITCH_PAYLOAD
                        else Opcode.SPARSE_SWITCH_PAYLOAD
                }
                Opcode.PACKED_SWITCH_PAYLOAD, Opcode.SPARSE_SWITCH_PAYLOAD -> {
                    if (payloads == null) payloads = mutableMapOf()
                    payloads[offset] = op
                }
                else -> Unit
            }
            offset += instruction.codeUnits
        }
        if (switches?.any { (target, expected) -> target % 2 != 0 || payloads?.get(target) != expected } == true)
            throw IncompletePatchInventory("Mismatched DEX switch payload")
    }
}

// dex2jar scans switch sizes as unsigned shorts but allocates with a signed
// short. Check the affected method with dexlib2 only on an allocation failure.
private fun hasLargeSwitch(archive: File, method: Method): Boolean = JarFile(archive).use { jar ->
    for (entry in jar.entries()) {
        val bytes = jar.getInputStream(entry).use { it.readNBytes(MAX_DEX_BYTES) }
        val owner = DexBackedDexFile(null, bytes).classes.firstOrNull { it.type == method.owner } ?: continue
        val member = owner.methods.firstOrNull {
            it.name == method.name && it.returnType == method.returnType && it.parameterTypes == method.parameterTypes.asList()
        }
        return@use member?.implementation?.instructions?.any {
            it is SwitchPayload && it.switchElements.size > Short.MAX_VALUE
        } == true
    }
    false
}

/** The downloaded artifact and its proof hash stay unchanged. Only workers use the inspection copy. */
internal fun jvmInspectionArtifact(file: File, workspace: File, namespace: String? = null,
                                   runtimeAudit: ((DexExports) -> Unit)? = null): File {
    if (!hasRootDexEntry(file)) {
        requireJvmPatchClasses(file)
        return file
    }
    val exports = prepareDexArtifact(file, workspace, legacy = namespace == null)
    if (!exports.accepts(namespace, defer = runtimeAudit != null))
        throw IncompletePatchInventory("Missing or conflicting JVM/DEX patch exports")
    runtimeAudit?.invoke(exports)
    return File(workspace, "inspection.jar")
}

internal fun prepareDexArtifact(file: File, workspace: File, legacy: Boolean): DexExports {
    workspace.mkdirs()
    val expected = mutableSetOf<String>()
    // Supply dex2jar only the validated root DEX entries. Its ZIP reader also
    // recognizes names such as classes-extra.dex, which are not patch roots.
    val inspectedDex = File(workspace, "patch-dex.jar")
    val jvmClasses = mutableSetOf<String>()
    JarFile(file).use { jar ->
        val entries = mutableListOf<JarEntry>()
        for (entry in jar.entries()) {
            val name = entry.name
            if (!entry.isDirectory && name.endsWith(".class") && !name.startsWith("META-INF/")) {
                jvmClasses += name
            } else if (rootDex.matches(name)) {
                require(entries.size < 32) { "Too many patch DEX files" }
                entries += entry
            }
        }
        var total = 0
        JarOutputStream(inspectedDex.outputStream()).use { out ->
            for (entry in entries) {
                require(entry.size in 112..MAX_DEX_BYTES.toLong()) { "Patch DEX exceeds inspection budget" }
                val bytes = jar.getInputStream(entry).use { it.readNBytes(MAX_DEX_BYTES + 1) }
                if (!bytes.take(4).toByteArray().contentEquals(byteArrayOf(100, 101, 120, 10)))
                    throw IncompletePatchInventory("Patch DEX has an invalid header")
                total += bytes.size
                require(total <= MAX_DEX_BYTES) { "Patch DEX exceeds inspection budget" }
                for (name in DexFileReader(bytes).classNames) {
                    val path = name.removePrefix("L").removeSuffix(";") + ".class"
                    require(expected.add(path)) { "Duplicate class across patch DEX files" }
                }
                try {
                    validateSwitchPayloads(bytes)
                } catch (error: Exception) {
                    throw IncompletePatchInventory("Invalid patch DEX instructions").apply { initCause(error) }
                }
                out.putNextEntry(JarEntry(entry.name))
                out.write(bytes)
                out.closeEntry()
            }
        }
    }
    require(expected.isNotEmpty()) { "Patch DEX contains no classes" }
    val translated = File(workspace, "translated.jar")
    val reader = MultiDexFileReader.open(inspectedDex.readBytes())
    // dex2jar normally suppresses class-reader exceptions. A partially read
    // class still appears in its output, so checking class names cannot prove
    // that every patch export was inspected. Reject those errors instead.
    val strictReader = object : BaseDexFileReader by reader {
        override fun accept(visitor: DexFileVisitor, flags: Int) {
            // Overlapping classes are compared below, never loaded from translated.jar.
            // Decode their instructions strictly but don't build dex2jar IR for bodies
            // we would discard. Keep every declaration, annotation and DEX-only body.
            var readingCode: Method? = null
            val declarations = object : DexFileVisitor(visitor) {
                override fun visit(access: Int, name: String, parent: String?, interfaces: Array<out String>?): DexClassVisitor? {
                    val target = super.visit(access, name, parent, interfaces) ?: return null
                    val overlap = name.removePrefix("L").removeSuffix(";") + ".class" in jvmClasses
                    return object : DexClassVisitor(target) {
                        override fun visitMethod(access: Int, method: Method): DexMethodVisitor =
                            object : DexMethodVisitor(super.visitMethod(access, method)) {
                                override fun visitCode(): DexCodeVisitor {
                                    readingCode = method
                                    return CheckedCodeVisitor(if (overlap) null else super.visitCode())
                                }

                                override fun visitEnd() {
                                    readingCode = null
                                    super.visitEnd()
                                }
                            }
                    }
                }
            }
            try {
                reader.accept(declarations, flags and DexFileReader.IGNORE_READ_EXCEPTION.inv())
            } catch (error: Exception) {
                val method = readingCode
                if (method != null && generateSequence<Throwable>(error) { it.cause }.take(10)
                        .any { it is NegativeArraySizeException } && hasLargeSwitch(inspectedDex, method))
                    throw DexTranslationFailure(error)
                throw IncompletePatchInventory("Invalid patch DEX data").apply { initCause(error) }
            }
        }
    }
    try {
        Dex2jar.from(strictReader).dontSanitizeNames(true).computeFrames(true)
            .withExceptionHandler(object : DexExceptionHandler {
                override fun handleFileException(error: Exception) { throw error }
                override fun handleMethodTranslateException(method: Method, node: DexMethodNode,
                                                            visitor: MethodVisitor, error: Exception) { throw error }
            }).to(translated.toPath())
    } catch (invalid: IncompletePatchInventory) {
        throw invalid
    } catch (error: Exception) {
        throw DexTranslationFailure(error)
    }
    require(translated.length() <= MAX_CONVERTED_BYTES) { "Translated patches exceed inspection budget" }
    val converted = File(workspace, "inspection.jar")
    val overlaps = jvmClasses.intersect(expected)
    JarFile(translated).use { classes ->
        val actual = classes.entries().asSequence().filter { it.name.endsWith(".class") }
            .map { it.name }.toSet()
        if (!actual.containsAll(expected))
            throw DexTranslationFailure(IllegalStateException("DEX translation omitted patch classes"))
        JarFile(file).use { original ->
            // Hybrid Android/JVM releases can publish the same patch class in
            // both formats. The JVM class was the original loader's choice;
            // retain it and add only classes absent from the JVM archive.
            if (overlaps.isNotEmpty()) {
                val metadata = HybridAnnotations(original, classes)
                var comparedBytes = 0L
                for (path in overlaps) {
                    val jvm = readPatchClass(original, original.getJarEntry(path))
                    val dex = readPatchClass(classes, classes.getJarEntry(path))
                    comparedBytes += jvm.size.toLong() + dex.size
                    require(comparedBytes <= MAX_CONVERTED_BYTES.toLong() * 2) {
                        "Overlapping classes exceed inspection budget"
                    }
                    if (!equivalentHybridClassShape(jvm, dex))
                        throw IncompletePatchInventory("Conflicting JVM/DEX class hierarchy in $path")
                    if (patchMetadataSignature(jvm, metadata::isPatch) != patchMetadataSignature(dex, metadata::isPatch))
                        throw IncompletePatchInventory("Conflicting JVM/DEX patch annotations in $path")
                }
            }
            JarOutputStream(converted.outputStream()).use { out ->
                var total = 0
                val written = mutableSetOf<String>()
                for (entry in classes.entries().asSequence().filter {
                    !it.isDirectory && it.name.endsWith(".class") && it.name !in jvmClasses
                }) {
                    val bytes = classes.getInputStream(entry).use { it.readNBytes(MAX_CONVERTED_BYTES + 1) }
                    total += bytes.size
                    require(total <= MAX_CONVERTED_BYTES) { "Translated patches exceed inspection budget" }
                    require(written.add(entry.name)) { "Duplicate translated patch class" }
                    out.putNextEntry(JarEntry(entry.name))
                    val corrected = try { correctTranslatorFrames(bytes) } catch (error: Exception) {
                        throw DexTranslationFailure(error)
                    }
                    out.write(corrected)
                    out.closeEntry()
                }
                // Retain original resources, including extension DEX files that
                // are not patch roots. The inspection copy is never published.
                var resources = 0L
                val buffer = ByteArray(8192)
                for (entry in original.entries().asSequence().filter {
                    !it.isDirectory && !rootDex.matches(it.name) && !isJarSignature(it.name)
                }) {
                    require(entry.size >= 0 && entry.size <= 256L * 1024 * 1024 - resources) {
                        "Patch resources exceed inspection budget"
                    }
                    require(written.add(entry.name)) { "Duplicate class or resource in patch archive" }
                    out.putNextEntry(JarEntry(entry.name))
                    original.getInputStream(entry).use { input ->
                        while (true) {
                            val count = input.read(buffer)
                            if (count < 0) break
                            resources += count
                            require(resources <= 256L * 1024 * 1024) { "Patch resources exceed inspection budget" }
                            out.write(buffer, 0, count)
                        }
                    }
                    out.closeEntry()
                }
            }
        }
    }
    val exports = dexExports(converted, translated, overlaps)
    // Legacy readers also accept annotation-only bundles. A conflict in either
    // namespace still disqualifies the legacy reader, regardless of annotations.
    return if (legacy && exports.needsAnnotationCheck())
        exports.copy(annotated = parseLegacyPatchBundle(converted).isNotEmpty())
    else exports
}

/** Preserve the source JVM class only if its DEX counterpart has the same type shape. */
internal fun equivalentHybridClassShape(jvm: ByteArray, dex: ByteArray): Boolean {
    val a = ClassReader(jvm)
    val b = ClassReader(dex)
    val kindMask = Opcodes.ACC_INTERFACE or Opcodes.ACC_ANNOTATION or Opcodes.ACC_ENUM
    return a.className == b.className &&
        (a.access and kindMask) == (b.access and kindMask) &&
        a.superName == b.superName && a.interfaces.toSet() == b.interfaces.toSet()
}

// The legacy reader follows custom class annotations, even when the definition
// is in the other representation. Walk each definition once and allow cycles.
private class HybridAnnotations(private vararg val archives: JarFile) {
    private val edges = mutableMapOf<String, Set<String>>()
    private val resolved = mutableMapOf<String, Boolean>()
    private var remaining = 256L * 1024 * 1024

    private fun annotations(descriptor: String): Set<String> = edges.getOrPut(descriptor) {
        val path = descriptor.removePrefix("L").removeSuffix(";") + ".class"
        val result = mutableSetOf<String>()
        for (archive in archives) {
            val entry = archive.getJarEntry(path) ?: continue
            val bytes = readPatchClass(archive, entry)
            remaining -= bytes.size
            require(remaining >= 0) { "Annotation classes exceed inspection budget" }
            ClassReader(bytes).accept(object : ClassVisitor(Opcodes.ASM9) {
                override fun visitAnnotation(descriptor: String, visible: Boolean): AnnotationVisitor? {
                    result += descriptor
                    return null
                }
            }, ClassReader.SKIP_CODE or ClassReader.SKIP_DEBUG or ClassReader.SKIP_FRAMES)
        }
        result
    }

    fun isPatch(descriptor: String): Boolean = resolved.getOrPut(descriptor) {
        val pending = ArrayDeque<String>()
        val seen = mutableSetOf<String>()
        pending.add(descriptor)
        while (pending.isNotEmpty()) {
            val next = pending.removeFirst()
            if (!seen.add(next)) continue
            if (next in legacyPatchAnnotations || resolved[next] == true) return@getOrPut true
            if (next !in resolved) pending.addAll(annotations(next))
        }
        // Only an exhausted search proves that every visited node is unrelated.
        seen.forEach { resolved[it] = false }
        false
    }
}

/** Compare publisher patch annotations independent of bytecode and Kotlin compiler metadata. */
internal fun patchMetadataSignature(bytes: ByteArray, indirect: (String) -> Boolean = { false }): List<String> {
    val result = mutableListOf<String>()
    fun normalize(value: Any?): String = when (value) {
        is Type -> "type:${value.descriptor}"
        is ByteArray -> value.joinToString(",", "bytes:[", "]")
        is BooleanArray -> value.joinToString(",", "booleans:[", "]")
        is ShortArray -> value.joinToString(",", "shorts:[", "]")
        is IntArray -> value.joinToString(",", "ints:[", "]")
        is LongArray -> value.joinToString(",", "longs:[", "]")
        is CharArray -> value.joinToString(",", "chars:[", "]") { it.code.toString() }
        is FloatArray -> value.joinToString(",", "floats:[", "]") { it.toRawBits().toString() }
        is DoubleArray -> value.joinToString(",", "doubles:[", "]") { it.toRawBits().toString() }
        is Array<*> -> value.joinToString(",", "objects:[", "]") { normalize(it) }
        else -> "${value?.javaClass?.name}:${value.toString()}"
    }
    // Attribute order is immaterial, but dependencies and other annotation
    // arrays are positional. Include each element's index before sorting.
    fun visitor(path: String, array: Boolean = false): AnnotationVisitor = object : AnnotationVisitor(Opcodes.ASM9) {
        private var index = 0
        private fun location(name: String?): String =
            if (array) "$path[${index++}]" else "$path/${name.orEmpty()}"
        override fun visit(name: String?, value: Any?) {
            result += "${location(name)}=${normalize(value)}"
        }
        override fun visitEnum(name: String?, descriptor: String, value: String) {
            result += "${location(name)}=enum:$descriptor:$value"
        }
        override fun visitAnnotation(name: String?, descriptor: String): AnnotationVisitor {
            val location = location(name)
            result += "$location=annotation:$descriptor"
            return visitor(location)
        }
        override fun visitArray(name: String?): AnnotationVisitor {
            val location = location(name)
            result += "$location=array"
            return visitor(location, array = true)
        }
    }
    fun annotation(path: String, descriptor: String, visible: Boolean): AnnotationVisitor? {
        if (!descriptor.contains("/patcher/") && !(path == "class" && indirect(descriptor))) return null
        val marker = "$path:$descriptor:$visible"
        result += marker
        return visitor(marker)
    }
    ClassReader(bytes).accept(object : ClassVisitor(Opcodes.ASM9) {
        override fun visitAnnotation(descriptor: String, visible: Boolean): AnnotationVisitor? =
            annotation("class", descriptor, visible)
        override fun visitField(access: Int, name: String, descriptor: String, signature: String?,
                                value: Any?): FieldVisitor = object : FieldVisitor(Opcodes.ASM9) {
            override fun visitAnnotation(descriptor: String, visible: Boolean): AnnotationVisitor? =
                annotation("field:$name", descriptor, visible)
        }
        override fun visitMethod(access: Int, name: String, descriptor: String, signature: String?,
                                 exceptions: Array<out String>?): MethodVisitor = object : MethodVisitor(Opcodes.ASM9) {
            override fun visitAnnotation(descriptor: String, visible: Boolean): AnnotationVisitor? =
                annotation("method:$name$descriptor", descriptor, visible)
        }
    }, ClassReader.SKIP_CODE or ClassReader.SKIP_DEBUG or ClassReader.SKIP_FRAMES)
    return result.sorted()
}

/** Signatures cannot attest to the modified inspection JAR; the source hash is kept separately. */
internal fun isJarSignature(path: String): Boolean {
    if (!path.startsWith("META-INF/", ignoreCase = true)) return false
    val name = path.substringAfter('/').uppercase(java.util.Locale.ROOT)
    return name.endsWith(".SF") || name.endsWith(".RSA") || name.endsWith(".DSA") ||
        name.endsWith(".EC") || name.startsWith("SIG-")
}

/** Repair known dex2jar JVM metadata issues without changing patch logic. */
internal fun correctTranslatorFrames(bytes: ByteArray): ByteArray {
    val output = ClassWriter(0)
    ClassReader(bytes).accept(object : ClassVisitor(Opcodes.ASM9, output) {
        override fun visit(version: Int, access: Int, name: String, signature: String?,
                           superName: String?, interfaces: Array<out String>?) {
            // Older Android DEX can contain interface static/default methods, but
            // dex2jar emits a Java 6 interface version. Java 8 is required to
            // load those methods even when the translated bytecode is otherwise valid.
            val updatedVersion = if (access and Opcodes.ACC_INTERFACE != 0 && version < Opcodes.V1_8)
                Opcodes.V1_8 else version
            super.visit(updatedVersion, access, name, signature, superName, interfaces)
        }
        override fun visitMethod(access: Int, name: String, descriptor: String, signature: String?,
                                 exceptions: Array<out String>?): MethodVisitor =
            object : MethodVisitor(Opcodes.ASM9, super.visitMethod(access, name, descriptor, signature, exceptions)) {
                override fun visitFrame(type: Int, numLocal: Int, local: Array<out Any>?,
                                        numStack: Int, stack: Array<out Any>?) {
                    fun corrected(values: Array<out Any>?) =
                        values?.map { if (it == "java/util/Object") "java/lang/Object" else it }?.toTypedArray()
                    super.visitFrame(type, numLocal, corrected(local), numStack, corrected(stack))
                }
            }
    }, 0)
    return output.toByteArray()
}
