package bot.avibe.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Base64
import java.util.concurrent.atomic.AtomicBoolean
import org.json.JSONObject

internal class VoiceCapture(
    private val activity: Activity,
    private val canRecord: () -> Boolean,
    private val requestPermission: ((Boolean) -> Unit) -> Unit,
    private val emit: (String, JSONObject) -> Unit,
) {
    private class Take(val id: String, val deadline: Long) {
        val running = AtomicBoolean(true)
        var reason: String? = null
        var invalidated = false
    }

    private val main = Handler(Looper.getMainLooper())
    private var awaitingPermission: Take? = null
    private var recording: Take? = null

    fun permission(): String = when {
        hasPermission() -> "granted"
        activity.shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO) -> "denied"
        else -> "prompt"
    }

    fun start(id: String, answer: (JSONObject?, String?) -> Unit) {
        if (!canRecord()) {
            answer(null, "gone")
            return
        }
        if (recording != null || awaitingPermission != null) {
            answer(null, "busy")
            return
        }
        val take = Take(id, SystemClock.elapsedRealtime() + 8_000)
        if (hasPermission()) {
            record(take, answer)
        } else {
            awaitingPermission = take
            main.postDelayed({
                if (awaitingPermission === take) {
                    awaitingPermission = null
                    answer(null, "permission")
                }
            }, 8_000)
            requestPermission { granted ->
                if (awaitingPermission === take) {
                    awaitingPermission = null
                    if (granted && canRecord() && SystemClock.elapsedRealtime() < take.deadline) {
                        record(take, answer)
                    } else {
                        answer(null, "permission")
                    }
                }
            }
        }
    }

    fun stop(id: String? = null, reason: String? = null) {
        if (awaitingPermission?.let { id == null || it.id == id } == true) awaitingPermission = null
        val take = recording ?: return
        if (id != null && take.id != id) return
        take.reason = reason
        take.running.set(false)
    }

    fun stopRecordingForBackground() {
        val take = recording ?: return
        take.reason = "background"
        take.running.set(false)
    }

    fun invalidate() {
        awaitingPermission = null
        recording?.let { it.invalidated = true; it.running.set(false) }
    }

    fun isSupported(): Boolean = runCatching {
        activity.packageManager.hasSystemFeature(PackageManager.FEATURE_MICROPHONE) && minimumBuffer() > 0
    }.getOrDefault(false)

    private fun hasPermission() = activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun minimumBuffer(): Int = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)

    @SuppressLint("MissingPermission") // Permission was checked immediately before launching the recorder.
    private fun record(take: Take, answer: (JSONObject?, String?) -> Unit) {
        recording = take
        Thread({
            var audio: AudioRecord? = null
            var started = false
            var interrupted = false
            var tail: String? = null
            try {
                val bufferSize = minimumBuffer()
                check(bufferSize > 0 && take.running.get())
                audio = AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE, AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT, maxOf(bufferSize, BYTES_PER_CHUNK * 2))
                check(audio.state == AudioRecord.STATE_INITIALIZED && take.running.get())
                audio.startRecording()
                check(audio.recordingState == AudioRecord.RECORDSTATE_RECORDING)
                started = true
                main.post {
                    if (recording === take && take.running.get() && canRecord() && SystemClock.elapsedRealtime() < take.deadline) {
                        answer(JSONObject().put("sampleRate", RATE), null)
                    } else {
                        take.running.set(false)
                        answer(null, "gone")
                    }
                }
                val buffer = ShortArray(BYTES_PER_CHUNK / 2)
                var filled = 0
                while (take.running.get()) {
                    val read = audio.read(buffer, filled, buffer.size - filled, AudioRecord.READ_NON_BLOCKING)
                    if (read < 0) {
                        interrupted = true
                        break
                    }
                    filled += read
                    if (filled == buffer.size) {
                        val pcm = Base64.encodeToString(pcm16LittleEndian(buffer, filled), Base64.NO_WRAP)
                        main.post {
                            if (recording === take && !take.invalidated && canRecord()) {
                                emitPcm(take, pcm)
                            }
                        }
                        filled = 0
                    }
                    if (read == 0) Thread.sleep(10)
                }
                if (!interrupted && filled > 0) {
                    tail = Base64.encodeToString(pcm16LittleEndian(buffer, filled), Base64.NO_WRAP)
                }
            } catch (_: Exception) {
                interrupted = true
            } finally {
                if (started) runCatching { audio?.stop() }
                audio?.release()
                val failed = interrupted
                main.post {
                    if (recording === take) recording = null
                    if (!started) answer(null, "gone")
                    if (started && !take.invalidated) {
                        if (take.reason == null && canRecord()) tail?.let { emitPcm(take, it) }
                        val event = JSONObject().put("take", take.id).put("ended", true)
                        (take.reason ?: "interrupted".takeIf { failed })?.let { event.put("reason", it) }
                        emit("voice.capture", event)
                    }
                }
            }
        }, "avibe-voice").start()
    }

    private fun emitPcm(take: Take, pcm: String) {
        emit("voice.capture", JSONObject().put("take", take.id).put("pcm", pcm))
    }

    private companion object {
        const val RATE = 16_000
        const val BYTES_PER_CHUNK = 3_200
    }
}

internal fun pcm16LittleEndian(samples: ShortArray, count: Int): ByteArray {
    val bytes = ByteArray(count * 2)
    for (index in 0 until count) {
        val sample = samples[index].toInt()
        bytes[index * 2] = sample.toByte()
        bytes[index * 2 + 1] = (sample shr 8).toByte()
    }
    return bytes
}
