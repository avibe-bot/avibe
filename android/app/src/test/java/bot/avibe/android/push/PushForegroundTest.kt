package bot.avibe.android.push

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.concurrent.TimeUnit

class PushForegroundTest {
    @get:Rule val folder = TemporaryFolder()

    @Test fun twoOwnersInOneProcessKeepTheLeaseUntilBothLeave() {
        val file = folder.newFile()
        val first = PushForeground(file)
        val second = PushForeground(file)
        val receiver = PushForeground(file)
        first.set(true)
        try {
            second.set(true)
            first.set(false)
            assertTrue(receiver.active())
        } finally {
            second.set(false)
            first.set(false)
        }
        assertFalse(receiver.active())
    }

    @Test fun aForegroundProcessCanJoinAnotherProcessAndOutlastIt() {
        val file = folder.newFile()
        val ready = File(folder.root, "ready")
        val source = folder.newFile("HoldLease.java")
        source.writeText("""
            import java.nio.channels.FileChannel;
            import java.nio.file.Files;
            import java.nio.file.Path;
            import java.nio.file.StandardOpenOption;
            public class HoldLease {
                public static void main(String[] args) throws Exception {
                    try (var channel = FileChannel.open(Path.of(args[0]), StandardOpenOption.READ, StandardOpenOption.WRITE)) {
                        if (args.length == 1) {
                            try (var probe = channel.tryLock()) {
                                System.out.println(probe == null ? "foreground" : "background");
                            }
                        } else {
                            try (var lease = channel.lock(0, Long.MAX_VALUE, true)) {
                                Files.createFile(Path.of(args[1]));
                                System.in.read();
                            }
                        }
                    }
                }
            }
        """.trimIndent())
        val java = File(System.getProperty("java.home"), "bin/java").absolutePath
        fun start(vararg args: String) = ProcessBuilder(java, source.absolutePath, file.absolutePath, *args)
            .redirectErrorStream(true).start()
        val process = start(ready.absolutePath)
        val owner = PushForeground(file)
        val receiver = PushForeground(file)
        try {
            val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5)
            while (!ready.exists() && process.isAlive && System.nanoTime() < deadline) Thread.sleep(5)
            assertTrue("The other process acquired a lease", ready.exists())
            assertTrue(receiver.active())
            owner.set(true)
            process.outputStream.close()
            assertTrue(process.waitFor(5, TimeUnit.SECONDS))
            assertEquals(0, process.exitValue())

            val probe = start()
            try {
                assertTrue(probe.waitFor(5, TimeUnit.SECONDS))
                assertEquals(0, probe.exitValue())
                assertEquals("foreground", probe.inputStream.bufferedReader().use { it.readLine() })
            } finally {
                probe.destroyForcibly()
            }
        } finally {
            owner.set(false)
            process.destroyForcibly()
            process.waitFor(5, TimeUnit.SECONDS)
        }
        assertFalse(receiver.active())
    }
}
