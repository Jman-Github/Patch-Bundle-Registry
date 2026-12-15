package me.jman.parser

import java.net.URLClassLoader
import org.objectweb.asm.ClassReader
import org.objectweb.asm.ClassVisitor
import org.objectweb.asm.ClassWriter
import org.objectweb.asm.MethodVisitor
import org.objectweb.asm.Opcodes

private const val ITERABLE_CTOR = "(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Iterable;Ljava/lang/String;)V"
private const val LIST_CTOR = "(Ljava/lang/String;Ljava/lang/String;Ljava/util/List;Ljava/lang/String;)V"

// Older Smali exposes Guava descriptors that a replacement class cannot reproduce.
// Keep its constructors and covariant getters, and delegate the newer List overload to Iterable.
internal fun URLClassLoader.legacyMethodReferenceBytes(name: String): ByteArray? {
    if (name != "com.android.tools.smali.dexlib2.immutable.reference.ImmutableMethodReference") return null
    val path = name.replace('.', '/') + ".class"
    // Only runtimes without this class need the parser's standalone implementation.
    val resource = findResource(path) ?: return parent.getResourceAsStream(path)?.use { it.readBytes() }
    val reader = resource.openConnection().apply { useCaches = false }.getInputStream().use { ClassReader(it) }
    val writer = ClassWriter(reader, ClassWriter.COMPUTE_MAXS)
    var changed = false
    reader.accept(object : ClassVisitor(Opcodes.ASM9, writer) {
        private var hasIterable = false
        private var hasList = false

        override fun visitMethod(access: Int, name: String, descriptor: String, signature: String?,
                                 exceptions: Array<out String>?): MethodVisitor {
            if (name == "<init>") {
                if (descriptor == ITERABLE_CTOR && access and Opcodes.ACC_PUBLIC != 0) hasIterable = true
                if (descriptor == LIST_CTOR) hasList = true
            }
            return super.visitMethod(access, name, descriptor, signature, exceptions)
        }

        override fun visitEnd() {
            if (hasIterable && !hasList) {
                writer.visitMethod(Opcodes.ACC_PUBLIC, "<init>", LIST_CTOR, null, null).apply {
                    visitCode()
                    for (slot in 0..4) visitVarInsn(Opcodes.ALOAD, slot)
                    visitMethodInsn(Opcodes.INVOKESPECIAL, reader.className, "<init>", ITERABLE_CTOR, false)
                    visitInsn(Opcodes.RETURN)
                    visitMaxs(0, 0)
                    visitEnd()
                }
                changed = true
            }
            super.visitEnd()
        }
    }, 0)
    return if (changed) writer.toByteArray() else null
}
