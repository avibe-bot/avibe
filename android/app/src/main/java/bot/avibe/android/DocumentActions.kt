package bot.avibe.android

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Process
import android.provider.DocumentsContract
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient.FileChooserParams
import android.widget.Toast
import java.net.HttpURLConnection
import java.net.URI
import java.util.concurrent.atomic.AtomicBoolean

/** Owns the system picker for one Activity. Selections are never restored into a new page. */
internal class DocumentActions(private val activity: Activity) {
    private class Selection(val owner: InstanceWebView, val callback: ValueCallback<Array<Uri>>) {
        var cancelled = false
    }

    private class Download(val owner: InstanceWebView, val target: DownloadTarget, val userAgent: String?) {
        val cancelled = AtomicBoolean(false)
    }

    private var selection: Selection? = null
    private var saving: Download? = null
    private var writing: Download? = null

    fun choose(owner: InstanceWebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams) {
        if (selection != null || saving != null || params.mode !in setOf(FileChooserParams.MODE_OPEN, FileChooserParams.MODE_OPEN_MULTIPLE)) {
            callback.onReceiveValue(null)
            return
        }
        val accepts = params.acceptTypes.flatMap { it.split(',') }.map { it.trim() }.filter(::isMimeType).distinct()
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).apply {
            type = accepts.singleOrNull() ?: "*/*"
            if (accepts.size > 1) putExtra(Intent.EXTRA_MIME_TYPES, accepts.toTypedArray())
            putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
        }
        selection = Selection(owner, callback)
        if (!launch(intent, OPEN_DOCUMENT)) finishSelection(null)
    }

    fun download(owner: InstanceWebView, origin: WebOrigin, url: String, agent: String?, disposition: String?, mime: String?) {
        if (selection != null || saving != null || writing != null) return
        val target = DownloadTarget.create(origin, url, mime, BuildConfig.LOCAL_FIXTURE) ?: run {
            toast(R.string.download_unavailable)
            return
        }
        val guessed = URLUtil.guessFileName(url, disposition, target.mime)
        val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).apply {
            type = target.mime
            putExtra(Intent.EXTRA_TITLE, safeDownloadName(guessed))
        }
        // The picker is the user's explicit approval to save the file. No second fetch happens before it.
        saving = Download(owner, target, agent)
        if (!launch(intent, CREATE_DOCUMENT)) {
            saving = null
            toast(R.string.document_picker_unavailable)
        }
    }

    fun cancel(owner: InstanceWebView) {
        selection?.takeIf { it.owner === owner && !it.cancelled }?.let {
            it.cancelled = true
            it.callback.onReceiveValue(null)
        }
        saving?.takeIf { it.owner === owner }?.cancelled?.set(true)
        writing?.takeIf { it.owner === owner }?.cancelled?.set(true)
    }

    fun onResult(requestCode: Int, resultCode: Int, data: Intent?) {
        when (requestCode) {
            OPEN_DOCUMENT -> {
                val result = if (resultCode == Activity.RESULT_OK && data != null) {
                    val clips = data.clipData
                    if (clips != null) (0 until clips.itemCount).mapNotNull { clips.getItemAt(it).uri }
                    else listOfNotNull(data.data)
                } else emptyList()
                finishSelection(result.distinct().takeIf { uris ->
                    uris.isNotEmpty() && uris.all { isPickedDocument(it, Intent.FLAG_GRANT_READ_URI_PERMISSION) }
                }?.toTypedArray())
            }
            CREATE_DOCUMENT -> {
                val download = saving ?: return
                saving = null
                val uri = data?.data?.takeIf { isPickedDocument(it, Intent.FLAG_GRANT_WRITE_URI_PERMISSION) }
                if (resultCode != Activity.RESULT_OK || uri == null) return
                if (download.cancelled.get()) {
                    discard(uri)
                    return
                }
                writing = download
                save(download, uri)
            }
        }
    }

    private fun finishSelection(result: Array<Uri>?) {
        val pending = selection ?: return
        selection = null
        if (!pending.cancelled) pending.callback.onReceiveValue(result)
    }

    private fun isPickedDocument(uri: Uri, grant: Int): Boolean = uri.scheme == "content" &&
        !uri.authority.isNullOrEmpty() && uri.authority?.startsWith(activity.packageName) != true &&
        activity.checkUriPermission(uri, Process.myPid(), Process.myUid(), grant) == PackageManager.PERMISSION_GRANTED &&
        DocumentsContract.isDocumentUri(activity, uri)

    @Suppress("DEPRECATION")
    private fun launch(intent: Intent, code: Int): Boolean = try {
        activity.startActivityForResult(intent, code)
        true
    } catch (_: ActivityNotFoundException) {
        false
    }

    private fun save(download: Download, destination: Uri) {
        val target = download.target
        // Keep the existing WebView session on its exact origin. It is never exposed to the picker or to page script.
        val cookies = CookieManager.getInstance().getCookie(target.url)
        Thread({
            var connection: HttpURLConnection? = null
            val success = runCatching {
                if (download.cancelled.get()) return@runCatching false
                connection = URI(target.url).toURL().openConnection() as HttpURLConnection
                val response = requireNotNull(connection)
                response.instanceFollowRedirects = false
                response.connectTimeout = 10_000
                response.readTimeout = 20_000
                if (cookies != null) response.setRequestProperty("Cookie", cookies)
                download.userAgent?.let { response.setRequestProperty("User-Agent", it) }
                if (response.responseCode != HttpURLConnection.HTTP_OK ||
                    response.contentType?.substringBefore(';')?.trim()?.equals(target.mime, ignoreCase = true) != true ||
                    response.contentLengthLong > MAX_DOWNLOAD_BYTES || download.cancelled.get()
                ) return@runCatching false
                response.inputStream.use { input ->
                    val output = activity.contentResolver.openOutputStream(destination, "w") ?: return@runCatching false
                    output.use {
                        val buffer = ByteArray(64 * 1024)
                        var written = 0L
                        while (!download.cancelled.get()) {
                            val count = input.read(buffer)
                            if (count < 0) return@runCatching !download.cancelled.get()
                            written += count
                            if (written > MAX_DOWNLOAD_BYTES) return@runCatching false
                            output.write(buffer, 0, count)
                        }
                    }
                }
                false
            }.getOrDefault(false)
            connection?.disconnect()
            if (!success) discard(destination)
            activity.runOnUiThread {
                if (writing === download) writing = null
                if (!download.cancelled.get() && !activity.isDestroyed) {
                    toast(if (success) R.string.document_saved else R.string.download_unavailable)
                }
            }
        }, "avibe-download").start()
    }

    private fun discard(uri: Uri) {
        runCatching { DocumentsContract.deleteDocument(activity.contentResolver, uri) }
    }

    private fun toast(message: Int) = Toast.makeText(activity, message, Toast.LENGTH_SHORT).show()

    private companion object {
        const val OPEN_DOCUMENT = 43
        const val CREATE_DOCUMENT = 44
        const val MAX_DOWNLOAD_BYTES = 256L * 1024 * 1024
    }
}
