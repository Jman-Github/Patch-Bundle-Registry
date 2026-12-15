package me.jman.parser

import java.io.File
import java.nio.file.AccessDeniedException
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardCopyOption

internal fun atomicWriteText(output: File, text: String) =
    atomicWrite(output) { Files.writeString(it, text) }

internal fun atomicWriteBytes(output: File, bytes: ByteArray) =
    atomicWrite(output) { Files.write(it, bytes) }

/** Readers see either the previous complete file or the new complete file. */
private inline fun atomicWrite(output: File, write: (Path) -> Unit) {
    val target = output.toPath().toAbsolutePath()
    val temporary = Files.createTempFile(target.parent, output.name, ".tmp")
    try {
        write(temporary)
        var attempt = 0
        while (true) {
            try {
                try {
                    Files.move(temporary, target, StandardCopyOption.REPLACE_EXISTING,
                        StandardCopyOption.ATOMIC_MOVE)
                } catch (_: AtomicMoveNotSupportedException) {
                    Files.move(temporary, target, StandardCopyOption.REPLACE_EXISTING)
                }
                break
            } catch (denied: AccessDeniedException) {
                if (++attempt >= 5) throw denied
                try {
                    Thread.sleep(20L * attempt)
                } catch (interrupted: InterruptedException) {
                    Thread.currentThread().interrupt()
                    throw denied.apply { addSuppressed(interrupted) }
                }
            }
        }
    } finally {
        Files.deleteIfExists(temporary)
    }
}
