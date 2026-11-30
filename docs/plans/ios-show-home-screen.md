# iOS Show Home Screen entry

Only the iOS native Show share panel changes: its Home Screen action opens the current Show in an in-app Safari view. The user then uses Share, Add to Home Screen and Add. Existing browser/Desktop guidance, ordinary sharing, access and Workbench pins stay unchanged.

## Bridge contract

`showHomeScreen: 1` advertises `app.openShowInSafari({sessionId, url}) -> {opened: boolean}` on iOS. Older shells retain Open in browser / Copy link. The handler requires a credential-free HTTPS Show URL. It rereads the existing Show and access APIs in the authenticated source WebView's isolated content world, matches the supplied address to that server-derived target, and rechecks the source before presentation. No cookie is copied into Safari and no sharing mutation is made.

Managers use `/show/<sid>/`; recipients use the server-projected `/p/<share-id>/` address. An unavailable HTTPS address keeps the existing actionable message. The server's projected origin authorizes a cloud address; the web caller cannot supply a trusted-origin list. Queries, fragments and URL credentials are rejected.

## Validation

Unit tests cover capability fallback, route selection and native rejection. A disposable simulator exercises the real UI button and bridge, in-app Safari, the selected address and the system Home Screen action. English/Chinese light/dark design captures use the real share control. Signed TestFlight integration, physical-device authentication, recipient access and revocation remain release acceptance.

Safari 17 documents Home Screen installation from Safari View Controller. The ordinary activity sheet is different; the browser-only Home Screen activity protocol does not make Avibe a browser. No public Safari controller method expands its built-in Share sheet automatically.

Reference: https://webkit.org/blog/14445/webkit-features-in-safari-17-0/
