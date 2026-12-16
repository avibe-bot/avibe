package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Test

class MobileInstanceOrderTest {
    @Test
    fun prioritizesCurrentThenRecentThenServerOrder() {
        val server = listOf("unvisited-shared", "older", "current", "unvisited-owner", "recent")
        val recent = listOf("recent", "removed", "older", "current")
        assertEquals(
            listOf("current", "recent", "older", "unvisited-shared", "unvisited-owner"),
            orderInstances(server, { it }, "current", recent),
        )
        assertEquals(server, orderInstances(server, { it }, null, emptyList()))
    }
}
