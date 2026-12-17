package bot.avibe.android

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.provider.DocumentsContract
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient.FileChooserParams
import android.widget.Toast
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URI
import java.util.concurrent.atomic.AtomicBoolean

/** Owns the system picker for one Activity. Selections are never restored into a new page. */
internal class DocumentActions(private val activity: Activity) {
    private class Selection(val owner: InstanceWebView, val callback: ValueCallback<Array<Uri>>) {
        var cancelled = false
    }

    private sealed interface Source {
        class Remote(val target: DownloadTarget, val userAgent: String?) : Source
        class Generated(val file: GeneratedDownload) : Source
    }

    private class Download(val owner: InstanceWebView, var source: Source?) {
        val cancelled = AtomicBoolean(false)

        fun cancel() {
            cancelled.set(true)
            source = null
        }
    }

    private class Staging(val owner: InstanceWebView, val file: GeneratedDownload)

    private var selection: Selection? = null
    private var saving: Download? = null
    private var writing: Download? = null
    private var staging: Staging? = null
    private val handler = Handler(Looper.getMainLooper())
    private val expireStaging = Runnable { staging = null }

    fun choose(owner: InstanceWebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams) {
        if (selection != null || saving != null || staging != null ||
            params.mode !in setOf(FileChooserParams.MODE_OPEN, FileChooserParams.MODE_OPEN_MULTIPLE)
        ) {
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
        if (busy()) return
        val target = DownloadTarget.create(origin, url, mime, BuildConfig.LOCAL_FIXTURE) ?: run {
            toast(R.string.download_unavailable)
            return
        }
        val guessed = URLUtil.guessFileName(url, disposition, target.mime)
        if (!pickDestination(Download(owner, Source.Remote(target, agent)), safeDownloadName(guessed), target.mime)) {
            toast(R.string.document_picker_unavailable)
        }
    }

    fun generated(owner: InstanceWebView, method: String, params: JSONObject): Boolean {
        val id = params.opt("transfer") as? String ?: return false
        if (method == "documentSave.begin") {
            if (busy() || params.length() != 4) return false
            val name = params.opt("filename") as? String ?: return false
            val mime = params.opt("mime") as? String ?: return false
            val size = params.opt("size") as? Int ?: return false
            val file = GeneratedDownload.begin(id, name, mime, size) ?: return false
            staging = Staging(owner, file)
            renewStaging()
            return true
        }
        val pending = staging?.takeIf { it.owner === owner && it.file.id == id }
        if (method == "documentSave.cancel") {
            if (params.length() != 1) return false
            if (pending != null) clearStaging()
            listOfNotNull(saving, writing).filter { it.owner === owner && it.generatedId() == id }.forEach(Download::cancel)
            return true
        }
        val file = pending?.file ?: return false
        return when (method) {
            "documentSave.append" -> {
                val offset = params.opt("offset") as? Int
                val base64 = params.opt("base64") as? String
                if (params.length() == 3 && offset != null && base64 != null && file.append(offset, base64)) {
                    renewStaging()
                    true
                } else {
                    clearStaging()
                    false
                }
            }
            "documentSave.finish" -> {
                clearStaging()
                params.length() == 1 && file.complete &&
                    pickDestination(Download(owner, Source.Generated(file)), file.name, file.mime)
            }
            else -> false
        }
    }

    private fun Download.generatedId() = (source as? Source.Generated)?.file?.id

    private fun busy() = selection != null || saving != null || writing != null || staging != null

    private fun pickDestination(download: Download, name: String, mime: String): Boolean {
        val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).apply {
            type = mime
            putExtra(Intent.EXTRA_TITLE, name)
        }
        // Only metadata enters the chooser. It must return a writable document before we fetch or write.
        saving = download
        if (launch(intent, CREATE_DOCUMENT)) return true
        saving = null
        return false
    }

    private fun renewStaging() {
        handler.removeCallbacks(expireStaging)
        handler.postDelayed(expireStaging, 15_000)
    }

    private fun clearStaging() {
        staging = null
        handler.removeCallbacks(expireStaging)
    }

    fun cancelGenerated(owner: InstanceWebView, includePicker: Boolean = true) {
        if (staging?.owner === owner) clearStaging()
        if (includePicker) {
            listOfNotNull(saving, writing).filter { it.owner === owner && it.generatedId() != null }.forEach(Download::cancel)
        }
    }

    fun cancel(owner: InstanceWebView) {
        if (staging?.owner === owner) clearStaging()
        selection?.takeIf { it.owner === owner && !it.cancelled }?.let {
            it.cancelled = true
            it.callback.onReceiveValue(null)
        }
        saving?.takeIf { it.owner === owner }?.cancel()
        writing?.takeIf { it.owner === owner }?.cancel()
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
                val source = download.source
                if (download.cancelled.get() || source == null) {
                    discard(uri)
                    return
                }
                writing = download
                save(download, source, uri)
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

    private fun save(download: Download, source: Source, destination: Uri) {
        val remote = source as? Source.Remote
        // Keep the existing WebView session on its exact origin. It is never exposed to the picker or to page script.
        val cookies = remote?.let { download.owner.cookies.getCookie(it.target.url) }
        Thread({
            var connection: HttpURLConnection? = null
            val success = runCatching {
                if (download.cancelled.get()) return@runCatching false
                if (source is Source.Generated) {
                    val output = activity.contentResolver.openOutputStream(destination, "w") ?: return@runCatching false
                    output.use {
                        var offset = 0
                        val bytes = source.file.bytes
                        while (offset < bytes.size && !download.cancelled.get()) {
                            val length = minOf(bytes.size - offset, 64 * 1024)
                            it.write(bytes, offset, length)
                            offset += length
                        }
                    }
                    return@runCatching !download.cancelled.get()
                }
                val target = requireNotNull(remote).target
                connection = URI(target.url).toURL().openConnection() as HttpURLConnection
                val response = requireNotNull(connection)
                response.instanceFollowRedirects = false
                response.connectTimeout = 10_000
                response.readTimeout = 20_000
                if (cookies != null) response.setRequestProperty("Cookie", cookies)
                remote.userAgent?.let { response.setRequestProperty("User-Agent", it) }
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
