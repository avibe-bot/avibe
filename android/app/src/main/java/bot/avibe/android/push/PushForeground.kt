package bot.avibe.android.push

import java.io.File
import java.nio.channels.FileChannel
import java.nio.channels.OverlappingFileLockException
import java.nio.file.StandardOpenOption

/** A process death releases its lock. Never persist a foreground bit across a crash. */
internal class PushForeground(private val file: File) {
    private var held: FileChannel? = null

    private fun channel() = FileChannel.open(file.toPath(), StandardOpenOption.CREATE, StandardOpenOption.WRITE)

    @Synchronized fun set(active: Boolean) {
        if (!active) {
            held?.close()
            held = null
        } else if (held == null) {
            val next = channel()
            try {
                if (next.tryLock() != null) held = next
            } finally {
                if (held !== next) next.close()
            }
        }
    }

    @Synchronized fun active(): Boolean {
        if (held != null) return true
        return try {
            channel().use { it.tryLock() == null }
        } catch (_: OverlappingFileLockException) {
            true
        }
    }
}
