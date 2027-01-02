package bot.avibe.android.push

import java.io.File
import java.io.IOException
import java.nio.channels.FileChannel
import java.nio.channels.OverlappingFileLockException
import java.nio.file.Path
import java.nio.file.StandardOpenOption

/** A process death releases its lock. Never persist a foreground bit across a crash. */
internal class PushForeground(file: File) {
    private val path = file.toPath().toAbsolutePath().normalize()
    private var requested = false

    private fun channel() = FileChannel.open(path, StandardOpenOption.CREATE, StandardOpenOption.READ, StandardOpenOption.WRITE)

    fun set(active: Boolean): Unit = synchronized(leases) {
        if (active) {
            val lease = leases.getOrPut(path, ::Lease)
            if (!requested) lease.owners++
            requested = true
            if (lease.channel == null) lease.channel = acquire()
        } else if (requested) {
            requested = false
            val lease = leases.getValue(path)
            if (--lease.owners == 0) {
                leases.remove(path)
                quietIo { lease.channel?.close() }
            }
        }
    }

    fun active(): Boolean = synchronized(leases) {
        // Closing a second descriptor for the same file can release this process's OS lock.
        if (path in leases) return@synchronized true
        // A failed probe is not evidence that the user has seen the message.
        quietIo { channel().use { it.tryLock() == null } } ?: false
    }

    private fun acquire(): FileChannel? = quietIo {
        val next = channel()
        var acquired = false
        try {
            // Foreground processes can coexist. Only an exclusive receiver probe can delay us.
            repeat(ATTEMPTS) { index ->
                if (next.tryLock(0, Long.MAX_VALUE, true) != null) {
                    acquired = true
                    return@quietIo next
                }
                if (index < ATTEMPTS - 1) {
                    try {
                        Thread.sleep(RETRY_MS)
                    } catch (_: InterruptedException) {
                        Thread.currentThread().interrupt()
                        return@quietIo null
                    }
                }
            }
            null
        } finally {
            if (!acquired) next.close()
        }
    }

    private inline fun <T> quietIo(block: () -> T): T? = try {
        block()
    } catch (_: IOException) {
        null
    } catch (_: OverlappingFileLockException) {
        null
    } catch (_: SecurityException) {
        null
    }

    private class Lease(var owners: Int = 0, var channel: FileChannel? = null)

    private companion object {
        const val ATTEMPTS = 5
        const val RETRY_MS = 4L
        val leases = mutableMapOf<Path, Lease>()
    }
}
