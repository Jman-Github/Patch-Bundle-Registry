package me.jman.parser

import java.net.URLClassLoader
import org.objectweb.asm.ClassReader
import org.objectweb.asm.ClassVisitor
import org.objectweb.asm.ClassWriter
import org.objectweb.asm.MethodVisitor
import org.objectweb.asm.Opcodes

private val jarLoaderOwners = setOf(
    "app.revanced.patcher.patch.PatchLoader\$Jar",
    "app.morphe.patcher.patch.PatchLoader\$Jar",
    "app.revanced.patcher.PatchBundleLoader\$Jar",
    "app.revanced.patcher.util.patch.PatchBundle\$Jar",
    "app.revanced.patcher.patch.PatchKt",
    "app.morphe.patcher.patch.PatchKt",
    "app.revanced.patcher.patch.Patch_jvmKt"
)

// These patchers create their own URLClassLoader without accepting a parent. Keep their
// discovery and filtering intact, but delegate to the same loader that inspects exports.
// Only read classes from the selected runtime, never from the bundle or the system loader.
internal fun URLClassLoader.patcherJarLoaderBytes(name: String): ByteArray? {
    if (name !in jarLoaderOwners) return null
    val resource = findResource(name.replace('.', '/') + ".class") ?: return null
    val reader = resource.openConnection().apply { useCaches = false }.getInputStream().use { ClassReader(it) }
    val writer = ClassWriter(reader, ClassWriter.COMPUTE_MAXS)
    var changed = false
    reader.accept(object : ClassVisitor(Opcodes.ASM9, writer) {
        override fun visitMethod(access: Int, name: String, descriptor: String, signature: String?,
                                 exceptions: Array<out String>?): MethodVisitor {
            val method = super.visitMethod(access, name, descriptor, signature, exceptions)
            return object : MethodVisitor(Opcodes.ASM9, method) {
                override fun visitMethodInsn(opcode: Int, owner: String, name: String, descriptor: String,
                                             isInterface: Boolean) {
                    if (opcode == Opcodes.INVOKESPECIAL && owner == "java/net/URLClassLoader" &&
                        name == "<init>" && descriptor == "([Ljava/net/URL;)V") {
                        changed = true
                        super.visitMethodInsn(Opcodes.INVOKESTATIC, "java/lang/Thread", "currentThread",
                            "()Ljava/lang/Thread;", false)
                        super.visitMethodInsn(Opcodes.INVOKEVIRTUAL, "java/lang/Thread", "getContextClassLoader",
                            "()Ljava/lang/ClassLoader;", false)
                        super.visitMethodInsn(opcode, owner, name, "([Ljava/net/URL;Ljava/lang/ClassLoader;)V", false)
                    } else super.visitMethodInsn(opcode, owner, name, descriptor, isInterface)
                }
            }
        }
    }, 0)
    return if (changed) writer.toByteArray() else null
}
