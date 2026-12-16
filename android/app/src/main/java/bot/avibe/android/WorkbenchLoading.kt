package bot.avibe.android

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.view.View
import android.widget.ProgressBar

/** Mirrors the native iOS open state while the instance document itself is blank. */
internal class WorkbenchLoading(context: Context) {
    val progress = ProgressBar(context, null, android.R.attr.progressBarStyleHorizontal).apply {
        isIndeterminate = true
        indeterminateTintList = ColorStateList.valueOf(Color.rgb(16, 185, 129))
        contentDescription = context.getString(R.string.loading_workbench)
    }
    val skeleton: View = WorkbenchSkeleton(context)

    fun documentVisible() { skeleton.visibility = View.GONE }
    fun documentFinished() { progress.visibility = View.GONE }
}

private class WorkbenchSkeleton(context: Context) : View(context) {
    private val fill = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = context.getColor(R.color.workbench_skeleton_fill) }
    private val density = resources.displayMetrics.density

    init {
        setBackgroundColor(context.getColor(R.color.page_background))
        isClickable = true
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        canvas.save()
        canvas.scale(density, density)
        val width = width / density
        val height = height / density
        fun circle(x: Float, y: Float, radius: Float) = canvas.drawCircle(x, y, radius, fill)
        fun bar(x: Float, y: Float, w: Float, h: Float) {
            canvas.drawRoundRect(x, y, x + w, y + h, 5f, 5f, fill)
        }

        circle(36f, 22f, 16f)
        bar(64f, 15f, 44f, 14f)
        for (row in 0..6) {
            val y = 72f + row * 62f
            if (y + 40f > height - 64f) break
            circle(40f, y + 20f, 20f)
            bar(72f, y + 2f, minOf(width - 92f, if (row % 2 == 0) 150f else 110f), 12f)
            bar(72f, y + 22f, minOf(width - 92f, if (row % 3 == 0) 220f else 260f), 10f)
        }
        if (height >= 72f) {
            repeat(4) { tab -> bar(width * (tab + 0.5f) / 4 - 14f, height - 50f, 28f, 28f) }
        }
        canvas.restore()
    }
}
