package bot.avibe.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.content.res.Resources
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.graphics.drawable.InsetDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.Choreographer
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.webkit.WebSettings
import android.webkit.WebView
import android.widget.Button
import android.widget.FrameLayout
import android.widget.ImageButton
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import android.window.OnBackInvokedDispatcher
import androidx.webkit.WebViewCompat
import bot.avibe.android.direct.AndroidLanDirect
import bot.avibe.android.push.AndroidTray
import bot.avibe.android.push.PushBridge
import bot.avibe.android.push.PushScope
import bot.avibe.android.push.push
import org.json.JSONObject

open class MainActivity : Activity() {
    private lateinit var root: FrameLayout
    private lateinit var statusBarBackdrop: View
    private var runtime: InstanceWebView? = null
    private var directRuntime: AndroidLanDirect? = null
    private var runtimeContainer: View? = null
    private var onboarding: MobileOnboardingView? = null
    private var account: MobileAccountSession? = null
    private var selected: InstanceSelection? = null
    // The claimed ID survives discovery and page loading until the trusted document acknowledges it.
    private var pendingTapId: String? = null
    private var accountSettled = false
    private var enableForAccount: String? = null
    private fun InstanceSelection.scope() = PushScope(accountId, id, origin.url)
    private var returnRoute: String? = null
    private var returnOrigin: String? = null
    private var returnAccount: String? = null
    private var directFixture = false
    private var waitingForCompatibility = false
    private var compatibilityScope: String? = null
    private lateinit var webFeatures: AccountWebViewFeatures
    private val isolatedProcess get() = this is CompatibilityActivity
    private var activeOrigin: WebOrigin? = null
    private var isForeground = false
    private var notificationPermissionNeeded = false
    private var notificationPermissionRequestInFlight = false
    private var notificationPermissionResult: ((Boolean) -> Unit)? = null
    private var permissionResult: ((Boolean) -> Unit)? = null
    private var accountPageResult: (() -> Unit)? = null
    private val documents = DocumentActions(this)
    private val unreadNotifications = UnreadNotifications(this, ::notificationLaunchIntent)
    private val preferences by lazy { getSharedPreferences("instances", MODE_PRIVATE) }
    private val webViewSupportPreferences by lazy { getSharedPreferences("webview_support", MODE_PRIVATE) }
    private val webViewSupportNoticeKey by lazy {
        webViewNoticeKey(webViewUserAgent())
    }
    @Suppress("DEPRECATION") // The compatibility Workbench writes the choice in its own process; the launcher has to read it anew.
    private val appearance get() = getSharedPreferences("appearance", MODE_PRIVATE or MODE_MULTI_PROCESS)
    private var chosenTheme = ChosenTheme.SYSTEM
    /** For every view and colour of the App's own: this Activity in the chosen theme. */
    private var themed: Context = this
    private val initialPageColor get() = themed.getColor(R.color.page_background)

    @Suppress("DEPRECATION") // Android 14 and earlier need explicit status bar transparency.
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        readChosenTheme()
        root = FrameLayout(this)
        val restored = savedInstanceState != null || intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0
        val requestedTap = if (savedInstanceState != null) savedInstanceState.getString("pushTap") else tapId(intent)
        pendingTapId = requestedTap?.let { push.take(it, fresh = !restored)?.id }
        if (isolatedProcess && savedInstanceState == null && intent.action == UnreadNotifications.OPEN_REPLY) {
            // The notification refers to a live Workbench in this process. If
            // Android recreated it, let the launcher restore the account normally.
            startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP))
            finish()
            return
        }
        statusBarBackdrop = View(this).apply { importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO }
        val windowContent = FrameLayout(this).apply {
            addView(root, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(statusBarBackdrop, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, Gravity.TOP))
        }
        if (Build.VERSION.SDK_INT < 35) {
            window.statusBarColor = if (Build.VERSION.SDK_INT >= 30) Color.TRANSPARENT else initialPageColor
        }
        if (Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false)
            window.setStatusBarContrastEnforced(false)
            windowContent.setOnApplyWindowInsetsListener { _, insets ->
                val padding = insets.getInsets(
                    WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime(),
                )
                root.setPadding(padding.left, padding.top, padding.right, padding.bottom)
                val strip = statusBarBackdrop.layoutParams
                if (strip.height != padding.top) {
                    strip.height = padding.top
                    statusBarBackdrop.layoutParams = strip
                }
                WindowInsets.CONSUMED
            }
        }
        setContentView(windowContent)
        showThemeOnWindow()
        setStatusBarBackdrop(initialPageColor)
        if (Build.VERSION.SDK_INT >= 33) {
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT, ::back)
        }
        directFixture = BuildConfig.LOCAL_FIXTURE && intent.getBooleanExtra("fixture_picker", false)
        if (this is CompatibilityActivity && !CompatibilityWebView.prepare(this, intent.getStringExtra(COMPATIBILITY_SCOPE))) {
            showCouldNotOpen()
            return
        }
        webFeatures = AccountWebViewFeatures(forceCompatibility())
        // Asking for the version starts Chromium, so only the process that needs it anyway asks. WebViews with profiles are newer.
        if (isolatedProcess && webViewCannotSignIn(webViewUserAgent())) {
            showWebViewTooOld()
            return
        }
        if (!directFixture && !isolatedProcess) {
            if (!prepareLauncherStorage()) {
                showStorageUnavailable()
                return
            }
            if (webFeatures.storage == AccountStorage.PROCESS) {
                waitingForCompatibility = savedInstanceState?.getBoolean(STATE_WAITING_FOR_COMPATIBILITY) == true
                if (!waitingForCompatibility) launchCompatibility()
                return
            }
        }
        if (WebViewCompat.getCurrentWebViewPackage(this) != null) WebView.setWebContentsDebuggingEnabled(BuildConfig.LOCAL_FIXTURE)
        if (directFixture) {
            val initial = fixtureInstances.firstOrNull { it.url == savedInstanceState?.getString(STATE_INSTANCE) }
            if (initial == null) showFixtureInstances() else openInstance(initial, savedInstanceState?.getString(STATE_ROUTE))
        } else {
            returnOrigin = savedInstanceState?.getString(STATE_INSTANCE)
            returnRoute = savedInstanceState?.getString(STATE_ROUTE)
            returnAccount = savedInstanceState?.getString(STATE_ACCOUNT)
            showOnboarding(restore = true)
        }
    }

    private fun readChosenTheme() {
        chosenTheme = ChosenTheme.of(appearance.getString(CHOSEN_THEME, null))
        themed = chosenTheme.wrap(this)
    }

    private fun showThemeOnWindow() {
        window.setBackgroundDrawable(ColorDrawable(initialPageColor))
        if (Build.VERSION.SDK_INT >= 30) {
            val light = themed.resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK != Configuration.UI_MODE_NIGHT_YES
            val navigation = WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
            window.insetsController?.setSystemBarsAppearance(if (light) navigation else 0, navigation)
        }
    }

    /** The Workbench says which theme was chosen in it; kept for the next start, which begins before any page is there. */
    private fun useTheme(chosen: ChosenTheme) {
        if (chosen == chosenTheme) return
        chosenTheme = chosen
        themed = chosen.wrap(this)
        appearance.edit().putString(CHOSEN_THEME, chosen.value).apply()
        if (Build.VERSION.SDK_INT >= 31) splashScreen.setSplashScreenTheme(when (chosen) {
            ChosenTheme.SYSTEM -> Resources.ID_NULL
            ChosenTheme.LIGHT -> R.style.AvibeTheme_Light
            ChosenTheme.DARK -> R.style.AvibeTheme_Dark
        })
        showThemeOnWindow()
    }

    @Suppress("DEPRECATION") // Status bar color and icon flags remain the API 26–29 path.
    private fun setStatusBarBackdrop(color: Int) {
        statusBarBackdrop.setBackgroundColor(color)
        val darkIcons = Color.luminance(color) > 0.179
        if (Build.VERSION.SDK_INT >= 30) {
            val status = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
            window.insetsController?.setSystemBarsAppearance(if (darkIcons) status else 0, status)
        } else {
            window.statusBarColor = color
            val status = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
            val flags = window.decorView.systemUiVisibility
            window.decorView.systemUiVisibility = if (darkIcons) flags or status else flags and status.inv()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString("pushTap", pendingTapId)
        outState.putBoolean(STATE_WAITING_FOR_COMPATIBILITY, waitingForCompatibility)
        activeOrigin?.let { outState.putString(STATE_INSTANCE, it.url) }
        selected?.accountId?.let { outState.putString(STATE_ACCOUNT, it) }
        runtime?.restorableRoute()?.let { outState.putString(STATE_ROUTE, it) }
    }

    override fun onResume() {
        super.onResume()
        isForeground = true
        push.foreground.set(true)
        updatePushConsent()
        unreadNotifications.clear()
        recheckPush()
        if (onboarding == null) {
            if (runtime?.directNavigationEligible == true) directRuntime?.foreground()
            runtime?.foreground()
        }
        if (pendingTapId != null) openPushTap()
        maybeRequestNotificationPermission()
    }

    override fun onPause() {
        isForeground = false
        push.foreground.set(false)
        directRuntime?.background()
        runtime?.background()
        super.onPause()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) maybeRequestNotificationPermission()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        val tap = tapId(intent)
        if (tap != null) {
            push.take(tap) ?: return
            abandonTap(except = tap)
            pendingTapId = tap
            if (!isolatedProcess && webFeatures.storage == AccountStorage.PROCESS) launchCompatibility()
            else if (isForeground) openPushTap()
            return
        }
        val route = unreadNotifications.consumeRoute(intent) ?: return
        val browser = runtime ?: return
        closeOnboarding()
        runtimeContainer?.visibility = View.VISIBLE
        setStatusBarBackdrop(browser.statusBarColor ?: initialPageColor)
        browser.openNotificationRoute(route)
    }

    private fun tapId(intent: Intent): String? = intent.data?.schemeSpecificPart?.takeIf {
        intent.action == AndroidTray.OPEN_PUSH && intent.data?.scheme == "avibe-push" && it.length == 36
    }

    private fun notificationStatusChanged() {
        runtime?.emit("localNotifications.changed", JSONObject())
    }

    private fun recheckPush() {
        val id = selected?.accountId ?: return
        if (push.supported && push.enabled(id)) account?.recheckPush(id, ::notificationStatusChanged)
    }

    private fun abandonTap(except: String? = null) {
        val id = pendingTapId
        if (id != null && id != except) push.release(id)
        pendingTapId = null
    }

    private fun openPushTap() {
        // A cold launch must finish the account page bootstrap before discovering a tap target.
        if (onboarding != null && !accountSettled) return
        val session = account ?: return
        val id = pendingTapId ?: return
        val tap = push.take(id, fresh = false) ?: run { pendingTapId = null; return }
        if (!isForeground || !session.confirmsAccount(tap.scope.account)) return
        val browser = runtime
        if (browser != null && selected?.scope() == tap.scope && onboarding == null) {
            browser.emit("push.opened", JSONObject().put("id", id).put("url", tap.route))
            return
        }
        session.openPush(tap) { target ->
            if (pendingTapId != id || target == null || !isForeground || isDestroyed || isFinishing ||
                !session.confirmsAccount(target.accountId) || push.take(id, fresh = false)?.scope != tap.scope) return@openPush
            // A second discovery can finish after the first one has already opened the intended page.
            if (runtime != null && selected?.scope() == tap.scope && onboarding == null) return@openPush
            selected = target
            openInstance(target.origin)
        }
    }

    private fun useLocalAlerts(): Boolean = localNotificationsEnabled() &&
        (!push.supported || selected?.let { !push.ownsDisplay(it.scope()) } != false)

    private fun setUnreadCount(count: Int) {
        val enabled = useLocalAlerts()
        notificationPermissionNeeded =
            unreadNotifications.set(count, isForeground, enabled) || notificationPermissionNeeded
        if (!enabled) return
        maybeRequestNotificationPermission()
    }

    private fun setUnreadSessions(counts: Map<String, Int>) {
        val enabled = useLocalAlerts()
        notificationPermissionNeeded =
            unreadNotifications.setSessions(counts, isForeground, enabled) || notificationPermissionNeeded
        if (!enabled) return
        maybeRequestNotificationPermission()
    }

    private fun maybeRequestNotificationPermission() {
        if (Build.VERSION.SDK_INT < 33 || !isForeground || !hasWindowFocus() ||
            !localNotificationsEnabled() || !notificationPermissionNeeded ||
            notificationPermissionRequestInFlight || permissionResult != null ||
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED ||
            preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false)
        ) return
        // If the first new reply arrived in the background, ask on return.
        preferences.edit().putBoolean(NOTIFICATION_PERMISSION_ASKED, true).apply()
        notificationPermissionRequestInFlight = true
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFICATION_PERMISSION)
    }

    private fun resetUnreadCount() {
        notificationPermissionNeeded = false
        unreadNotifications.reset()
    }

    private fun localNotificationsEnabled() =
        preferences.getBoolean(LOCAL_NOTIFICATIONS_ENABLED, true)

    private fun localStatus() = localNotificationStatus(
        localNotificationsEnabled(),
        unreadNotifications.permission(preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false)),
    )

    private fun setup(status: LocalNotificationStatus) = pushSetup(
        status, Build.VERSION.SDK_INT >= 33,
        preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false),
        if (preferences.contains(PUSH_CONSENT)) preferences.getBoolean(PUSH_CONSENT, false) else null,
    )

    private fun updatePushConsent() {
        val id = selected?.accountId ?: return
        if (!isForeground) return
        val status = localStatus()
        if (status.state != "on") {
            if (push.enabled(id) || push.storageUnavailable) push.retire(id)
            return
        }
        if (!push.canRegister || (enableForAccount != id && setup(status) != PushSetup.AUTO)) return
        enableForAccount = null
        if (push.consent(id) && !preferences.getBoolean(PUSH_CONSENT, false)) {
            preferences.edit().putBoolean(PUSH_CONSENT, true).commit()
        }
    }

    private fun localNotificationStatus(): LocalNotificationStatus {
        val status = localStatus()
        val target = selected
        val optIn = push.canRegister && target != null && !push.enabled(target.accountId) && !push.storageUnavailable
        return status.copy(
            googleServices = push.googleServices,
            googleServicesMissing = push.googleServicesMissing,
            pushOptInRequired = optIn,
            pushSetupRequired = optIn && setup(status) == PushSetup.CARD,
            pushFailure = if (status.state == "on" && !optIn) target?.let { push.failure(it.scope()) } else null,
        )
    }

    private fun dismissPushSetup(): LocalNotificationStatus {
        preferences.edit().putBoolean(PUSH_CONSENT, false).apply()
        return localNotificationStatus()
    }

    private fun enableLocalNotifications(result: (LocalNotificationStatus) -> Unit) {
        if (!isForeground || permissionResult != null || notificationPermissionResult != null) {
            result(localNotificationStatus())
            return
        }
        preferences.edit().putBoolean(LOCAL_NOTIFICATIONS_ENABLED, true).apply()
        enableForAccount = selected?.accountId
        val complete: (Boolean) -> Unit = { granted ->
            if (granted) updatePushConsent()
            enableForAccount = null
            result(localNotificationStatus())
        }
        if (notificationPermissionRequestInFlight) {
            notificationPermissionResult = complete
            return
        }
        val permission = unreadNotifications.permission(
            preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false),
        )
        if (permission == LocalNotificationPermission.GRANTED) {
            complete(true)
            return
        }
        if (Build.VERSION.SDK_INT < 33 ||
            preferences.getBoolean(NOTIFICATION_PERMISSION_ASKED, false)
        ) {
            startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
            })
            result(localNotificationStatus())
            return
        }
        preferences.edit().putBoolean(NOTIFICATION_PERMISSION_ASKED, true).apply()
        notificationPermissionRequestInFlight = true
        notificationPermissionResult = complete
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFICATION_PERMISSION)
    }

    private fun testLocalNotifications(): LocalNotificationTestResult {
        val status = localNotificationStatus()
        val posted = status.state == "on" && unreadNotifications.test()
        return LocalNotificationTestResult(localNotificationStatus(), posted)
    }

    private fun disableLocalNotifications(): LocalNotificationStatus {
        preferences.edit().putBoolean(LOCAL_NOTIFICATIONS_ENABLED, false).putBoolean(PUSH_CONSENT, false).apply()
        notificationPermissionNeeded = false
        enableForAccount = null
        pendingTapId = null
        push.retire()
        unreadNotifications.clearAll()
        return localNotificationStatus()
    }

    private fun requestRecordingPermission(result: (Boolean) -> Unit) {
        if (permissionResult != null || notificationPermissionRequestInFlight || !isForeground) {
            result(false)
            return
        }
        permissionResult = result
        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), RECORDING_PERMISSION)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == NOTIFICATION_PERMISSION) {
            notificationPermissionRequestInFlight = false
            val result = notificationPermissionResult
            notificationPermissionResult = null
            root.post {
                val granted = grantResults.singleOrNull() == PackageManager.PERMISSION_GRANTED
                if (!granted) preferences.edit().putBoolean(PUSH_CONSENT, false).apply()
                result?.invoke(granted)
                updatePushConsent()
                notificationStatusChanged()
            }
        } else if (requestCode == RECORDING_PERMISSION) {
            val result = permissionResult
            permissionResult = null
            root.post { result?.invoke(grantResults.singleOrNull() == PackageManager.PERMISSION_GRANTED) }
        }
    }

    @Deprecated("Uses platform results for the document picker and browser.")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == COMPATIBILITY_ACTIVITY) {
            push.start()
            waitingForCompatibility = false
            if (resultCode == RESULT_FIRST_USER) {
                // The choice may have changed in the other process while this Activity stood behind it.
                readChosenTheme()
                showThemeOnWindow()
                setStatusBarBackdrop(initialPageColor)
                CompatibilityWebView.afterProcessExit(this) { ready ->
                    if (!isDestroyed && !isFinishing) {
                        if (ready) launchCompatibility() else showCouldNotOpen()
                    }
                }
            } else finish()
        } else if (requestCode == ACCOUNT_PAGE) {
            val complete = accountPageResult
            accountPageResult = null
            complete?.invoke()
        } else {
            documents.onResult(requestCode, resultCode, data)
        }
    }

    override fun onDestroy() {
        notificationPermissionRequestInFlight = false
        notificationPermissionResult = null
        permissionResult = null
        accountPageResult = null
        closeOnboarding()
        closeRuntime()
        super.onDestroy()
    }

    @Deprecated("Uses the platform back dispatcher on Android 13 and later.")
    override fun onBackPressed() = back()

    private fun back() {
        val accountPage = onboarding
        val current = runtime
        when {
            accountPage != null -> accountPage.back()
            current != null -> current.back { if (runtime === current) showInstances() }
            activeOrigin != null -> showInstances()
            else -> finish()
        }
    }

    private fun showInstances() {
        abandonTap()
        if (directFixture) showFixtureInstances() else showOnboarding("instances")
    }

    private fun showFixtureInstances() {
        closeRuntime()
        activeOrigin = null
        val content = screen(R.string.instances)
        for (origin in fixtureInstances) {
            val label = if (origin == fixtureBrowserMode) R.string.fixture_browser_mode else R.string.fixture_instance
            content.addView(button(label) { openInstance(origin) })
        }
    }

    private fun forceCompatibility() = BuildConfig.LOCAL_FIXTURE && intent.getBooleanExtra(FORCE_COMPATIBILITY, false)

    private fun notificationLaunchIntent() = Intent(this, javaClass).apply {
        if (isolatedProcess) {
            intent.getStringExtra(COMPATIBILITY_SCOPE)?.let { putExtra(COMPATIBILITY_SCOPE, it) }
            if (forceCompatibility()) putExtra(FORCE_COMPATIBILITY, true)
        }
    }

    private fun prepareLauncherStorage(): Boolean {
        val state = getSharedPreferences("account_launcher", MODE_PRIVATE)
        val scope = state.getString(COMPATIBILITY_SCOPE, null)
        when (webFeatures.storage) {
            AccountStorage.PROCESS -> {
                compatibilityScope = scope ?: CompatibilityWebView.newGeneration()
                return scope != null || state.edit().putString(COMPATIBILITY_SCOPE, compatibilityScope).commit()
            }
            AccountStorage.PROFILE -> if (scope != null) {
                // A change of storage mechanism requires a fresh sign-in. Never reopen the previous profile.
                push.retire()
                val account = getSharedPreferences("mobile_account", MODE_PRIVATE)
                return account.edit().remove("profile").remove("account").commit() &&
                    state.edit().remove(COMPATIBILITY_SCOPE).commit()
            }
            AccountStorage.UNAVAILABLE -> return false
        }
        return true
    }

    @Suppress("DEPRECATION")
    private fun launchCompatibility() {
        waitingForCompatibility = true
        push.start()
        val activity = Intent(this, CompatibilityActivity::class.java).putExtra(COMPATIBILITY_SCOPE, compatibilityScope)
        pendingTapId?.let { activity.action = AndroidTray.OPEN_PUSH; activity.data = Uri.fromParts("avibe-push", it, null) }
        pendingTapId = null
        if (forceCompatibility()) activity.putExtra(FORCE_COMPATIBILITY, true)
        startActivityForResult(activity, COMPATIBILITY_ACTIVITY)
    }

    private fun webViewUserAgent() = runCatching { WebSettings.getDefaultUserAgent(this) }.getOrNull()

    private fun showCouldNotOpen() {
        screen(R.string.app_name).addView(body(getString(R.string.could_not_open)))
    }

    /** Only a missing WebView feature is mended by an update; saving or switching the storage is not. */
    private fun showStorageUnavailable() {
        if (webFeatures.storage == AccountStorage.UNAVAILABLE) showWebViewTooOld() else showCouldNotOpen()
    }

    private fun showWebViewTooOld() {
        val content = screen(R.string.app_name)
        content.addView(body(getString(R.string.account_webview_required)))
        webViewStorePage()?.let { page ->
            content.addView(
                primaryButton(R.string.update_webview) { runCatching { startActivity(page) } },
                LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(8) },
            )
        }
    }

    /**
     * Google Play's page of the component that is this phone's WebView, often Chrome. Null unless Google Play came with
     * the phone: any other store that takes the link may offer something else (Honor's shows eight other apps, ticked,
     * and "install"), and an installed stand-in for Google Play, such as microG's, hands the link on to that store.
     */
    private fun webViewStorePage(): Intent? {
        val provider = WebViewCompat.getCurrentWebViewPackage(this)?.packageName ?: return null
        val page = Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=$provider")).setPackage("com.android.vending")
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        val store = packageManager.resolveActivity(page, PackageManager.MATCH_DEFAULT_ONLY)?.activityInfo?.applicationInfo
        return page.takeIf { store != null && store.flags and ApplicationInfo.FLAG_SYSTEM != 0 }
    }

    internal fun closeAccountForRestart() {
        closeOnboarding()
        retireCoveredRuntime()
    }

    private fun showOnboarding(fragment: String = "", restore: Boolean = false, coverRuntime: Boolean = false) {
        closeOnboarding()
        setStatusBarBackdrop(initialPageColor)
        if (coverRuntime) {
            directRuntime?.background()
            runtime?.background()
            runtimeContainer?.visibility = View.INVISIBLE
        } else {
            closeRuntime()
            activeOrigin = null
        }
        val expectedStorage = if (isolatedProcess) AccountStorage.PROCESS else AccountStorage.PROFILE
        if (webFeatures.storage != expectedStorage || (isolatedProcess && CompatibilityWebView.retired)) {
            showStorageUnavailable()
            return
        }
        val session = account ?: MobileAccountSession.get(this, isolatedProcess).also { account = it }
        accountSettled = false
        val browser = MobileOnboardingView(this, session, restore && pendingTapId == null, webFeatures.documentStart, { selection ->
            if (session.confirmsAccount(selection.accountId)) {
                // An explicit selection supersedes discovery started by an earlier notification.
                abandonTap()
                val currentSelection = selected
                if (runtime != null && currentSelection?.accountId == selection.accountId &&
                    currentSelection.id == selection.id && currentSelection.origin == selection.origin
                ) {
                    closeOnboarding()
                    runtimeContainer?.visibility = View.VISIBLE
                    setStatusBarBackdrop(runtime?.statusBarColor ?: initialPageColor)
                    if (isForeground) {
                        if (runtime?.directNavigationEligible == true) directRuntime?.foreground()
                        runtime?.foreground()
                    }
                    return@MobileOnboardingView
                }
                selected = selection
                val route = returnRoute.takeIf { selection.origin.url == returnOrigin && selection.accountId == returnAccount }
                returnOrigin = null
                returnRoute = null
                returnAccount = null
                openInstance(selection.origin, route)
            }
        }, ::openExternal,
            openPage = ::openAccountPage,
            returnToRuntime = coverRuntime,
            onAccountSettled = { answer ->
                accountSettled = answer.optString("status") == "signedIn"
                if (accountSettled) openPushTap()
                val covered = selected
                val listed = answer.optJSONArray("instances")
                val stillListed = covered != null && listed != null && (0 until listed.length()).any { i ->
                    val row = listed.optJSONObject(i)
                    row?.optString("id") == covered.id && row.optString("url") == covered.origin.url
                }
                if (runtime != null && (!stillListed || answer.optJSONObject("account")?.optString("id") != covered?.accountId)) {
                    retireCoveredRuntime()
                }
            },
            beforeLogout = {
                abandonTap()
                retireCoveredRuntime()
            },
            leaveOnboarding = ::finish,
            showInstances = { showOnboarding("instances") },
            onStatusBarColor = ::setStatusBarBackdrop,
            theme = chosenTheme,
        )
        onboarding = browser
        root.addView(browser.view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        browser.open(fragment)
    }

    private fun closeOnboarding() {
        val browser = onboarding ?: return
        onboarding = null
        root.removeView(browser.view)
        browser.close()
        if (isDestroyed || isFinishing) return browser.destroy()
        // Its last picture stands until the next frame, which opening an instance can hold up. A view destroyed
        // before that turns white there, whatever the theme. The posted step runs after that frame is drawn.
        Choreographer.getInstance().postFrameCallback { Handler(Looper.getMainLooper()).post(browser::destroy) }
    }

    private fun showAccountFromRuntime(fragment: String): Boolean {
        // A second tap already on its way when the sheet opened asks for what is there. Older pages sign out on a refusal.
        if (onboarding != null) return true
        if (account == null || selected == null || !isForeground) return false
        abandonTap()
        returnOrigin = activeOrigin?.url
        returnAccount = selected?.accountId
        returnRoute = runtime?.restorableRoute()
        root.post {
            if (!isDestroyed && activeOrigin != null && onboarding == null) {
                showOnboarding(fragment, coverRuntime = true)
            }
        }
        return true
    }

    private fun openInstance(origin: WebOrigin, route: String? = null) {
        closeOnboarding()
        closeRuntime()
        setStatusBarBackdrop(initialPageColor)
        activeOrigin = origin
        val provider = WebViewCompat.getCurrentWebViewPackage(this)
        if (provider == null) {
            showFailure(R.string.webview_unavailable)
            return
        }
        val auth = if (BuildConfig.LOCAL_FIXTURE) setOf(fixtureAuth) else NavigationPolicy.productionAuthentication
        val compatibilityChrome = selected != null && (isolatedProcess || !webFeatures.documentStart)
        val loading = if (compatibilityChrome) WorkbenchLoading(themed) else null
        val avatar = if (compatibilityChrome) compatibilityAvatar(selected?.accountInitial) else null
        var brandHeaderVisible = false
        var webAccountActionAvailable = false
        fun updateCompatibilityAvatar() {
            avatar?.visibility = if (brandHeaderVisible && !webAccountActionAvailable) View.VISIBLE else View.GONE
        }
        val accountBar = selected?.takeUnless { compatibilityChrome }?.let {
            LinearLayout(this).apply {
                addView(button(R.string.account) { showAccountFromRuntime("sheet-account") })
                addView(button(R.string.switch_instance) { showAccountFromRuntime("sheet-instances") })
            }
        }
        val browser = InstanceWebView(
            this, origin, NavigationPolicy(origin, auth),
            enableBridge = !directFixture || origin != fixtureBrowserMode,
            openExternal = ::openExternal,
            showUnsupportedSignIn = { toast(R.string.sign_in_with_email) },
            showLoadFailure = {
                if (activeOrigin == origin) {
                    if (onboarding == null) showFailure(R.string.cannot_open_instance) else retireCoveredRuntime()
                }
            },
            isActivityForeground = { isForeground && onboarding == null },
            requestRecordingPermission = ::requestRecordingPermission,
            documents = documents,
            setUnreadCount = ::setUnreadCount,
            setUnreadSessions = ::setUnreadSessions,
            resetUnreadCount = ::resetUnreadCount,
            localNotificationStatus = ::localNotificationStatus,
            enableLocalNotifications = ::enableLocalNotifications,
            testLocalNotifications = ::testLocalNotifications,
            disableLocalNotifications = ::disableLocalNotifications,
            dismissPushSetup = ::dismissPushSetup,
            profileName = account?.instanceProfileName(),
            showAccount = if (account != null) ::showAccountFromRuntime else null,
            setAccountActionAvailable = { available ->
                accountBar?.visibility = if (available) View.GONE else View.VISIBLE
                webAccountActionAvailable = available
                updateCompatibilityAvatar()
            },
            instanceName = selected?.name,
            push = selected?.takeIf { push.canRegister }?.let { target ->
                PushBridge(push, checkNotNull(account), target.scope(),
                    allowed = { push.supported && localStatus().state == "on" && selected?.scope() == target.scope() },
                    changed = ::notificationStatusChanged,
                    opened = { pendingTapId?.let { push.take(it, fresh = false) } },
                    acknowledge = { id ->
                        if (pendingTapId == id) {
                            push.delivery.acknowledge(id)
                            pendingTapId = null
                        }
                    })
            },
            loading = loading,
            onBrandHeader = { visible ->
                brandHeaderVisible = visible
                updateCompatibilityAvatar()
            },
            onDirectNavigation = { eligible ->
                if (!eligible) directRuntime?.authenticationEnded()
                else if (isForeground && onboarding == null) directRuntime?.foreground()
            },
            compatibility = compatibilityChrome,
            onStatusBarColor = { color -> if (onboarding == null) setStatusBarBackdrop(color) },
            onTheme = ::useTheme,
        )
        browser.view.setBackgroundColor(initialPageColor)
        if (compatibilityChrome) {
            // On the compatibility path, hardware composition can retain stale
            // tiles after a Workbench frame changes. Keep this fallback local to
            // the instance WebView.
            browser.view.setLayerType(View.LAYER_TYPE_SOFTWARE, null)
        }
        runtime = browser
        updatePushConsent()
        recheckPush()
        val column = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        addWebViewSupportNotice(column)
        if (!browser.bridgeInstalled && !compatibilityChrome) {
            column.addView(Button(themed).apply {
                text = getString(R.string.browser_mode, provider.versionName ?: getString(R.string.unknown_version))
                isAllCaps = false
                setOnClickListener {
                    AlertDialog.Builder(themed).setMessage(R.string.browser_mode_details)
                        .setPositiveButton(android.R.string.ok, null).show()
                }
            })
        }
        accountBar?.let(column::addView)
        val page = if (!compatibilityChrome) browser.view else FrameLayout(this).apply {
            addView(browser.view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            loading?.let {
                addView(it.skeleton, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
                addView(it.progress, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(3), Gravity.TOP))
            }
            avatar?.let {
                val position = FrameLayout.LayoutParams(dp(44), dp(44), Gravity.TOP or Gravity.END).apply {
                    marginEnd = dp(16)
                }
                addView(it, position)
            }
        }
        column.addView(page, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        runtimeContainer = column
        root.addView(column)
        val direct = AndroidLanDirect.create(this, selected, browser)
        directRuntime = direct
        if (direct == null) {
            browser.load(route)
        } else {
            direct.start {
                if (runtime === browser) browser.load(route)
            }
            if (isForeground) direct.foreground()
        }
    }

    private fun addWebViewSupportNotice(column: LinearLayout) {
        val key = webViewSupportNoticeKey ?: return
        if (webViewSupportPreferences.getBoolean(key, false)) return

        val notice = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(initialPageColor)
            setPadding(dp(16), dp(4), dp(16), dp(4))
        }
        notice.addView(TextView(themed).apply {
            setText(R.string.webview_support_notice_message)
            textSize = 14f
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
            marginEnd = dp(8)
        })
        notice.addView(button(R.string.webview_support_notice_acknowledge) {
            webViewSupportPreferences.edit().putBoolean(key, true).apply()
            column.removeView(notice)
        }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        column.addView(notice)
    }

    private fun compatibilityAvatar(initial: String?): View {
        val avatar = if (initial == null) {
            ImageButton(this).apply { setImageResource(R.drawable.account_avatar) }
        } else {
            Button(themed).apply {
                text = initial
                gravity = Gravity.CENTER
                textSize = 11f
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                setTextColor(0xFF007F9A.toInt())
                setPadding(0, 0, 0, 0)
            }
        }
        return avatar.apply {
            visibility = View.GONE
            stateListAnimator = null
            val circle = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                if (initial == null) {
                    setColor(0xFFF0F2F6.toInt())
                } else {
                    setColor(0xFFE4F2F6.toInt())
                    setStroke(dp(1), 0xFF99D3E0.toInt())
                }
            }
            background = InsetDrawable(circle, dp(8))
            contentDescription = getString(R.string.account)
            setOnClickListener { showAccountFromRuntime("sheet-account") }
        }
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
        directRuntime?.close()
        directRuntime = null
        val browser = runtime
        runtime = null
        if (browser != null) (browser.view.parent as? ViewGroup)?.removeView(browser.view)
        runtimeContainer?.let(root::removeView)
        runtimeContainer = null
        browser?.close()
        if (onboarding == null) root.removeAllViews()
    }

    private fun retireCoveredRuntime() {
        closeRuntime()
        activeOrigin = null
        selected = null
        pendingTapId = null
        enableForAccount = null
        returnOrigin = null
        returnRoute = null
        returnAccount = null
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

    @Suppress("DEPRECATION")
    private fun openAccountPage(page: String, complete: () -> Unit): Boolean {
        val origin = if (BuildConfig.LOCAL_FIXTURE) fixtureAuth.url else "https://avibe.bot"
        val language = resources.configuration.locales.takeIf { !it.isEmpty }?.get(0)?.language
        val url = accountPageUrl(origin, page, language) ?: return false
        if (!isForeground || accountPageResult != null) return false
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
            addCategory(Intent.CATEGORY_BROWSABLE)
            // An empty session requests a Custom Tab without binding to a specific browser.
            putExtras(Bundle().apply { putBinder("android.support.customtabs.extra.SESSION", null) })
        }
        accountPageResult = complete
        return try {
            startActivityForResult(intent, ACCOUNT_PAGE)
            true
        } catch (_: ActivityNotFoundException) {
            accountPageResult = null
            toast(R.string.no_browser)
            false
        }
    }

    private fun screen(title: Int): LinearLayout {
        setStatusBarBackdrop(initialPageColor)
        root.setBackgroundColor(initialPageColor)
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(24), dp(36), dp(24), dp(24))
            addView(TextView(themed).apply {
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

    private fun body(label: String) = TextView(themed).apply {
        text = label
        textSize = 16f
        setPadding(0, 0, 0, dp(16))
    }

    private fun button(label: Int, action: () -> Unit) = Button(themed).apply {
        setText(label)
        isAllCaps = false
        setOnClickListener { action() }
    }

    private fun primaryButton(label: Int, action: () -> Unit) = button(label, action).apply {
        textSize = 16f
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        minHeight = dp(48)
        setTextColor(themed.getColor(R.color.primary_foreground))
        stateListAnimator = null
        val shape = GradientDrawable().apply {
            cornerRadius = dp(24).toFloat()
            setColor(themed.getColor(R.color.primary))
        }
        background = RippleDrawable(ColorStateList.valueOf(0x33000000), shape, null)
    }

    private fun toast(text: Int) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()

    private fun dp(value: Int) = (value * resources.displayMetrics.density + 0.5f).toInt()

    internal companion object {
        /** Keep a live compatibility Workbench on top instead of clearing it back to its launcher. */
        fun pushLaunchIntent(context: Context): Intent {
            val compat = context.getSystemService(android.app.ActivityManager::class.java).appTasks.any {
                it.taskInfo.topActivity?.className == CompatibilityActivity::class.java.name
            }
            val scope = if (compat) context.getSharedPreferences("account_launcher", MODE_PRIVATE)
                .getString(COMPATIBILITY_SCOPE, null) else null
            return if (scope == null) Intent(context, MainActivity::class.java)
                else Intent(context, CompatibilityActivity::class.java).putExtra(COMPATIBILITY_SCOPE, scope)
        }

        const val CHOSEN_THEME = "chosen_theme"
        const val FORCE_COMPATIBILITY = "fixture_compatibility"
        const val COMPATIBILITY_ACTIVITY = 46
        const val COMPATIBILITY_SCOPE = "compatibility_scope"
        const val STATE_WAITING_FOR_COMPATIBILITY = "waiting_for_compatibility"
        const val STATE_INSTANCE = "instance_origins"
        const val STATE_ACCOUNT = "workbench_account"
        const val STATE_ROUTE = "workbench_route"
        const val RECORDING_PERMISSION = 41
        const val NOTIFICATION_PERMISSION = 42
        const val ACCOUNT_PAGE = 45
        const val NOTIFICATION_PERMISSION_ASKED = "notification_permission_asked"
        const val PUSH_CONSENT = "push_consent"
        const val LOCAL_NOTIFICATIONS_ENABLED = "local_notifications_enabled"
        val fixtureInstance = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48651"))
        val fixtureAuth = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48652"))
        val fixtureExternal = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48653"))
        val fixtureBrowserMode = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48654"))
        val fixtureInstances = listOf(fixtureInstance, fixtureBrowserMode)
    }
}

/**
 * Resolves a fixed `app.openPage` identifier to its control-plane URL. Terms of Use and Privacy
 * Policy pin `?lang=zh` or `?lang=en` to match the App's own locale (same `zh` rule as
 * `appLanguageFor` in the bundled UI) so a browser remembering the other language still opens the
 * page in the language the user is reading.
 */
internal fun accountPageUrl(origin: String, page: String, language: String?): String? {
    val path = when (page) {
        "privacyPolicy" -> "/privacy"
        "termsOfUse" -> "/terms"
        "accountDeletion" -> "/account/delete"
        else -> return null
    }
    val query = when (page) {
        "privacyPolicy", "termsOfUse" ->
            if (language.equals("zh", ignoreCase = true)) "?lang=zh" else "?lang=en"
        else -> ""
    }
    return origin + path + query
}
