package me.jman.parser

import java.io.File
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
        try {
            Files.move(temporary, target, StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE)
        } catch (_: AtomicMoveNotSupportedException) {
            Files.move(temporary, target, StandardCopyOption.REPLACE_EXISTING)
        }
    } finally {
        Files.deleteIfExists(temporary)
    }
}
