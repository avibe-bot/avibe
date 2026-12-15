package bot.avibe.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.res.Configuration
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.webkit.WebView
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import android.window.OnBackInvokedDispatcher
import androidx.webkit.WebViewCompat

class MainActivity : Activity() {
    private lateinit var root: FrameLayout
    private var runtime: InstanceWebView? = null
    private var activeOrigin: WebOrigin? = null
    private var isForeground = false
    private var sawInstanceBadge = false
    private var permissionResult: ((Boolean) -> Unit)? = null
    private val documents = DocumentActions(this)
    private val unreadNotifications = UnreadNotifications(this)
    private val preferences by lazy { getSharedPreferences("instances", MODE_PRIVATE) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        root = FrameLayout(this)
        if (Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false)
            root.setOnApplyWindowInsetsListener { view, insets ->
                val padding = insets.getInsets(
                    WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime(),
                )
                view.setPadding(padding.left, padding.top, padding.right, padding.bottom)
                WindowInsets.CONSUMED
            }
        }
        setContentView(root)
        if (Build.VERSION.SDK_INT >= 30) {
            val light = resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK != Configuration.UI_MODE_NIGHT_YES
            val bars = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or
                WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
            window.insetsController?.setSystemBarsAppearance(if (light) bars else 0, bars)
        }
        if (Build.VERSION.SDK_INT >= 33) {
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT, ::back)
        }
        val restored = savedInstanceState?.getString(STATE_INSTANCE)
        val initial = trustedInstances().firstOrNull { it.url == restored }
        if (initial == null) showInstances() else openInstance(initial, savedInstanceState?.getString(STATE_ROUTE))
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        activeOrigin?.let { outState.putString(STATE_INSTANCE, it.url) }
        runtime?.restorableRoute()?.let { outState.putString(STATE_ROUTE, it) }
    }

    override fun onResume() {
        super.onResume()
        isForeground = true
        unreadNotifications.clear()
        runtime?.foreground()
        maybeRequestNotificationPermission()
    }

    override fun onPause() {
        isForeground = false
        runtime?.background()
        super.onPause()
    }

    private fun setUnreadCount(count: Int) {
        sawInstanceBadge = true
        unreadNotifications.set(count, isForeground)
        maybeRequestNotificationPermission()
    }

    private fun maybeRequestNotificationPermission() {
        if (Build.VERSION.SDK_INT < 33 || !isForeground || !sawInstanceBadge || permissionResult != null ||
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED ||
            preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false)
        ) return
        // The first authoritative Workbench badge arrives after instance entry.
        preferences.edit().putBoolean(NOTIFICATION_PERMISSION_ASKED, true).apply()
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFICATION_PERMISSION)
    }

    private fun resetUnreadCount() {
        sawInstanceBadge = false
        unreadNotifications.reset()
    }

    private fun requestRecordingPermission(result: (Boolean) -> Unit) {
        if (permissionResult != null || !isForeground) {
            result(false)
            return
        }
        permissionResult = result
        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), RECORDING_PERMISSION)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == RECORDING_PERMISSION) {
            val result = permissionResult
            permissionResult = null
            root.post { result?.invoke(grantResults.singleOrNull() == PackageManager.PERMISSION_GRANTED) }
        }
    }

    @Deprecated("Uses the platform document picker result.")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        documents.onResult(requestCode, resultCode, data)
    }

    override fun onDestroy() {
        permissionResult = null
        closeRuntime()
        super.onDestroy()
    }

    @Deprecated("Uses the platform back dispatcher on Android 13 and later.")
    override fun onBackPressed() = back()

    private fun back() {
        val current = runtime
        if (current != null) {
            current.back { if (runtime === current) showInstances() }
        } else if (activeOrigin != null) {
            showInstances()
        } else {
            finish()
        }
    }

    private fun showInstances() {
        closeRuntime()
        activeOrigin = null
        val content = screen(R.string.instances)
        val instances = trustedInstances()
        if (instances.isEmpty()) content.addView(body(getString(R.string.empty_instances)))
        for (origin in instances) {
            val label = when {
                BuildConfig.LOCAL_FIXTURE && origin == fixtureBrowserMode -> getString(R.string.fixture_browser_mode)
                BuildConfig.LOCAL_FIXTURE -> getString(R.string.fixture_instance)
                else -> origin.url
            }
            content.addView(Button(this).apply {
                text = label
                isAllCaps = false
                setOnClickListener { openInstance(origin) }
                if (!BuildConfig.LOCAL_FIXTURE) setOnLongClickListener { confirmRemoval(origin); true }
            })
        }
        if (!BuildConfig.LOCAL_FIXTURE) content.addView(button(R.string.add_instance, ::promptForAddress))
    }

    private fun openInstance(origin: WebOrigin, route: String? = null) {
        closeRuntime()
        activeOrigin = origin
        val provider = WebViewCompat.getCurrentWebViewPackage(this)
        if (provider == null) {
            showFailure(R.string.webview_unavailable)
            return
        }
        val auth = if (BuildConfig.LOCAL_FIXTURE) setOf(fixtureAuth) else NavigationPolicy.productionAuthentication
        val browser = InstanceWebView(
            this, origin, NavigationPolicy(origin, auth),
            enableBridge = !BuildConfig.LOCAL_FIXTURE || origin != fixtureBrowserMode,
            openExternal = ::openExternal,
            showUnsupportedSignIn = { toast(R.string.sign_in_with_email) },
            showLoadFailure = { if (activeOrigin == origin) showFailure(R.string.cannot_open_instance) },
            isActivityForeground = { isForeground },
            requestRecordingPermission = ::requestRecordingPermission,
            documents = documents,
            setUnreadCount = ::setUnreadCount,
            resetUnreadCount = ::resetUnreadCount,
        )
        runtime = browser
        val column = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        if (!browser.bridgeInstalled) {
            column.addView(Button(this).apply {
                text = getString(R.string.browser_mode, provider.versionName ?: getString(R.string.unknown_version))
                isAllCaps = false
                setOnClickListener {
                    AlertDialog.Builder(this@MainActivity).setMessage(R.string.browser_mode_details)
                        .setPositiveButton(android.R.string.ok, null).show()
                }
            })
        }
        column.addView(browser.view, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        root.addView(column)
        browser.load(route)
    }

    private fun showFailure(message: Int) {
        val origin = activeOrigin ?: return
        closeRuntime()
        val content = screen(R.string.app_name)
        content.addView(body(getString(message)))
        content.addView(button(R.string.try_again) { openInstance(origin) })
        content.addView(button(R.string.instances, ::showInstances))
    }

    private fun closeRuntime() {
        resetUnreadCount()
        val browser = runtime
        runtime = null
        if (browser != null) (browser.view.parent as? ViewGroup)?.removeView(browser.view)
        root.removeAllViews()
        browser?.close()
    }

    private fun openExternal(url: String): Boolean {
        if (BuildConfig.LOCAL_FIXTURE && WebOrigin.fromUrl(url) != fixtureExternal) return false
        val uri = Uri.parse(url).normalizeScheme()
        val intent = when (uri.scheme) {
            "mailto" -> Intent(Intent.ACTION_SENDTO, uri)
            "tel" -> Intent(Intent.ACTION_DIAL, uri)
            else -> Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE)
        }
        return try {
            startActivity(intent)
            true
        } catch (_: ActivityNotFoundException) {
            toast(R.string.no_browser)
            false
        }
    }

    private fun promptForAddress() {
        val input = EditText(this).apply {
            setSingleLine()
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            hint = "https://"
        }
        val dialog = AlertDialog.Builder(this).setTitle(R.string.instance_address)
            .setView(FrameLayout(this).apply {
                setPadding(dp(24), dp(12), dp(24), 0)
                addView(input)
            })
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(android.R.string.ok, null)
            .create()
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val origin = WebOrigin.configured(input.text.toString())
                if (origin == null || origin in NavigationPolicy.productionAuthentication) {
                    input.error = getString(R.string.invalid_address)
                } else {
                    dialog.dismiss()
                    if (origin in trustedInstances()) openInstance(origin) else confirmTrust(origin)
                }
            }
        }
        dialog.show()
    }

    private fun confirmTrust(origin: WebOrigin) {
        AlertDialog.Builder(this).setTitle(R.string.trust_instance)
            .setMessage(getString(R.string.trust_description, origin.url))
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.trust_and_open) { _, _ ->
                saveInstances(trustedInstances() + origin)
                openInstance(origin)
            }.show()
    }

    private fun confirmRemoval(origin: WebOrigin) {
        AlertDialog.Builder(this).setTitle(R.string.remove_instance)
            .setMessage(getString(R.string.remove_instance_message, origin.url))
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.remove) { _, _ ->
                saveInstances(trustedInstances() - origin)
                showInstances()
            }.show()
    }

    private fun trustedInstances(): List<WebOrigin> = if (BuildConfig.LOCAL_FIXTURE) {
        listOf(fixtureInstance, fixtureBrowserMode)
    } else {
        preferences.getStringSet(STATE_INSTANCE, emptySet()).orEmpty().sorted()
            .mapNotNull(WebOrigin::configured).filterNot { it in NavigationPolicy.productionAuthentication }
    }

    private fun saveInstances(instances: List<WebOrigin>) {
        preferences.edit().putStringSet(STATE_INSTANCE, instances.mapTo(mutableSetOf()) { it.url }).apply()
    }

    private fun screen(title: Int): LinearLayout {
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(24), dp(36), dp(24), dp(24))
            addView(TextView(this@MainActivity).apply {
                setText(title)
                textSize = 30f
                typeface = android.graphics.Typeface.create("sans-serif-medium", android.graphics.Typeface.NORMAL)
                accessibilityHeadingCompat()
                setPadding(0, 0, 0, dp(16))
            })
        }
        val scroll = ScrollView(this).apply { addView(content) }
        root.addView(scroll, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.TOP))
        return content
    }

    private fun TextView.accessibilityHeadingCompat() {
        if (Build.VERSION.SDK_INT >= 28) isAccessibilityHeading = true
    }

    private fun body(label: String) = TextView(this).apply {
        text = label
        textSize = 16f
        setPadding(0, 0, 0, dp(16))
    }

    private fun button(label: Int, action: () -> Unit) = Button(this).apply {
        setText(label)
        isAllCaps = false
        setOnClickListener { action() }
    }

    private fun toast(text: Int) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()

    private fun dp(value: Int) = (value * resources.displayMetrics.density + 0.5f).toInt()

    private companion object {
        const val STATE_INSTANCE = "instance_origins"
        const val STATE_ROUTE = "workbench_route"
        const val RECORDING_PERMISSION = 41
        const val NOTIFICATION_PERMISSION = 42
        const val NOTIFICATION_PERMISSION_ASKED = "notification_permission_asked"
        val fixtureInstance = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48651"))
        val fixtureAuth = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48652"))
        val fixtureExternal = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48653"))
        val fixtureBrowserMode = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48654"))
    }
}
