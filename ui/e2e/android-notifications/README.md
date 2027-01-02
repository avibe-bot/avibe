# Android notification UI contract and fixture

Scope: PR #7720 review points 3, 9, 11, 12 and the agreed English copy.
Base: `a0aeca4b4062b9c5ce8e37d86f80166d838bc46b`.

The native phone switch owns consent. The Web UI never infers consent from
Android permission alone. Android reconciliation reads local state before
touching the instance or clearing an obsolete per-instance disable record.
Existing iOS opt-out and recovery behavior is unchanged.

## Native boundary

`localNotifications.status`, `.enable`, `.disable`, `.test`, and `.dismissSetup`
return the existing state and these additive fields:

```ts
{
  state: 'on' | 'off';
  permission: 'granted' | 'notDetermined' | 'denied';
  googleServices?: boolean;
  googleServicesMissing?: boolean;
  pushOptInRequired?: boolean;
  pushSetupRequired?: boolean;
  pushFailure?: 'google_unreachable' | 'unavailable' | null;
}
```

Native produces all fields; settings and the home consume them.

- Native recognizes Android 13+ explicit prior OS consent, while keeping carried
  permission unconsented. No UI call to `.enable` occurs automatically.
- `pushSetupRequired` is true only for the once-only Android 12-or-earlier
  invitation. The home also requires local `on`, granted permission, and
  `pushOptInRequired`. Missing fields never create an invitation on older shells.
- `.enable` consumes the invitation even if subsequent push registration fails.
  `.dismissSetup` consumes it without opting in. Native persists this choice
  across documents and instances. The Android invitation offers only enable
  and “Not needed”, with no “Later”. Other setup items keep their own card and
  existing deferral behavior; account-level browser dismissals do not hide the
  phone invitation.
- `googleServicesMissing` is true only for missing/invalid services. A false
  legacy `googleServices` alone is insufficient to claim the phone lacks them.
- `pushFailure` describes the current Workbench scope. Google reachability has
  its specific copy; other incomplete setup, including an instance registration
  awaiting confirmation, uses `unavailable`. `null` clears the limit once ready.
- Emit `localNotifications.changed` when these facts change. The payload is
  ignored; the Web UI rereads status. This event never initiates registration,
  so confirmation cannot cause a registration loop.
- Native `.disable` owns phone-wide revocation. The Android settings component
  no longer writes a per-instance Web opt-out. Native must fence stale
  subscribe/confirm answers after disable, account changes, or scope changes.

Web reconciliation runs on load, foreground, and Android `online`. An explicit
home/settings press calls `.enable` before `enableWebPush`. Native failures
retain local alerts and display the agreed limitation, without a retry button.
The native side owns its startup/connectivity retry and persistent consent.
Automatic reconciliation never creates an `explicit_enable` intent. A real
enable press retains that intent through pending registration retries, while
binding restoration continues to use `binding_repair`.

Android `push: 2` means the injected bridge owns `push.openedReady` and
`push.openedAck`; the UI only consumes the opened route. Android `push: 1`
keeps the page-owned handshake for old shells. iOS is unchanged.

## Run the fixture

From `ui/`, use the lockfile and existing Vite/Playwright dependencies:

```sh
npm ci --no-audit --no-fund
npm run dev -- --host 127.0.0.1 --port 5188 --strictPort
```

Open `/e2e/android-notifications/fixture.html` on that isolated server.
`?lang=zh&theme=dark` selects Chinese and the dark theme. The fixture renders
the shipped `HomeGuide`, `AndroidNotificationControl`, and `WebPushReconciler`
inside existing providers. It intercepts fetch, sockets, and event streams
through the design network stub; no instance or relay is contacted.

Supply `window.avibeNative` at document start in a disposable Playwright
browser context, or supply the compatibility bridge and its existing UA marker.
The bridge needs `contract: 1`, `platform: 'android'`,
`capabilities: {localNotificationSettings: 1, localNotifications: 1, push: 1}`,
`call(method, params)`, and `on(event, listener)` returning an unsubscribe function.

Minimal mock responses and operations:

1. Start with `state: 'on'`, `permission: 'granted'`, `googleServices: true`,
   `googleServicesMissing: false`, `pushOptInRequired: true`,
   `pushSetupRequired: true`, `pushFailure: null`.
2. `.enable` changes both opt-in/setup flags to false, retains local `on`, and
   emits the change event. `.dismissSetup` only clears the setup flag.
3. `push.status` returns `{state: 'off', permission: 'granted'}` before
   registration, and `{state: 'on', permission: 'granted', endpoint, keys}` after.
   `push.subscribe` returns a synthetic `{endpoint, keys: {p256dh, auth}}`.
   `push.confirm` sets `pushFailure: null` and emits the change event.
4. `.disable` returns local `off` and clears the setup flag. `.test` returns the
   current status plus `posted: true`.
5. To exercise a Google or generic outage, change `pushFailure` and emit the
   change event. To exercise registration failure, reject `push.subscribe`;
   restoring it and dispatching `online` exercises automatic reconciliation.
6. Count bridge calls: repeated status events must not cause another subscribe.
   Persist the mock's consumed setup flag across reloads to inspect dismissal.

The fixture's instance subscription API accepts synthetic subscriptions. It
does not verify Android permission persistence, Firebase, relay delivery,
cross-process lifecycle, or real device behavior; those remain the native
integration owner's checks.

## Validation

The focused suites are `AndroidNotificationControl.test.tsx`,
`WebPushReconciler.test.tsx`, `HomeGuide.test.tsx`, `native.test.ts`, and
`webPush.test.ts`. They protect native-before-Web consent, permanent device
dismissal, native authority over stale instance opt-outs, exact status copy
selection and recovery, event cleanup, Android connectivity retry, and existing
iOS behavior. The new stale-opt-out, invitation, and limitation regressions
also fail against the base implementation.

## Android tray reconciliation timestamps

The follow-up change carries `listInbox`'s request-start evidence through its
parsed-response cache in a private WeakMap. A cached object keeps its original
time; a new response gets a new time. The existing `inFlightGetSince(path)`
provides the earliest eligible in-flight request start, including GETs that
bypass the 1.5-second parsed cache but join an existing request.

Only Android's five GET-driven `notifications.reconcile` calls consume this
metadata. Missing metadata is insufficient evidence to clear notifications.
The mark-read POST keeps its original before-write time, and iOS keeps its
existing policy. No API payload, request frequency, cache policy, or timer
changes. The native integration must advertise `notifications: 1` and use the
provided `asOf` when retiring delivered notifications.

`WorkbenchInboxProvider.nativeNotifications.test.tsx` runs the real sessions
API, transport, and single-flight layer with synthetic fetch responses:
cached reuse, joining an eight-second-old request, simultaneous callers, a
subsequent fresh request, and the background-push path. These checks accompany
the existing iOS tests and transport/apiFetch suites.
