# Desktop Show links

## Contract

Ordinary clicks on canonical Show links for the currently published Runtime open
or focus a native Show window. This includes the local Runtime's public origin
reported by its descriptor and an already selected remote Runtime. Other
instances are not selected. Modifier clicks and external links retain browser
behavior. Browser and iOS clients are unchanged.

Private `/show/<session>/` links use the existing owner Show window. Subpaths,
query strings and fragments are retained in launch params; reuse updates the
iframe destination without replacing the native window. Shared
`/p/<share>/` links retain their exact URL, including their public origin: they
must never become an owner route or a loopback admission flow. Server-side
public/limited admission remains authoritative.

## Implementation

The desktop injects a click listener into its top-level Workbench/App documents.
The listener sends ordinary Show-shaped anchor clicks through the existing
`avibe-app` navigation channel. Native code resolves membership against the
captured Runtime receipt and current descriptor, then uses the existing App
window launch, reuse, retirement and remote-cookie projection path. An unknown
origin falls back to the original browser URL. A stale document cannot launch
into its successor Runtime.

The generic new-window callback remains browser-only: Tauri does not provide
modifier intent there, so intercepting every Show URL there would also swallow
Command/Ctrl-click. Direct `window.open` calls and links inside arbitrary Show
iframes retain the browser path. No second webview is returned from wry's
new-window callback.

Shared windows may load their original, native-verified public origin, but do
not acquire the owner Runtime's launch capability. Cross-origin admission
navigation is handed to the browser, never admitted as privileged content.

## Validation

- Rust: canonical route and exact origin membership, local public alias versus
  selected remote identity, preserved shared URL and native-only request fields.
- JavaScript: execute the shipping listener against DOM anchors; ordinary,
  modifier, nested content, downloads and non-Show actions.
- Native loopback probe: the shipping click/navigation/launch path opens and
  reuses the expected native window and receives projected fixture cookies.
- Build, native tests, exact-head Codex review, required CI; no merge.

The native test `test_show_https_links_keep_subpage_reuse_and_instance_cookies`
runs local, verified local public alias and selected remote modes. It serves
the built React UI and synthetic `/show/.../wake-routing?q=two#faces` content,
checks private and shared reuse, checks actual HTTP cookie headers, and follows
a synthetic limited-share admission redirect to the browser-effect boundary.
The archive fixture isolates home directories, credentials, HTTP and stores,
and suppresses OS show/focus effects. It proves native routing and real WebKit
documents, not visible focus, physical modifier gestures or live provider login.

## Manual acceptance

On a newly installed desktop package, click a local public private Show link,
repeat it to focus the existing window, and check Command/Ctrl-click opens the
browser. Repeat on a selected remote instance and verify its authenticated
Show. Open public and limited `/p/` links and verify that the original admission
policy still applies. GitHub, same-domain Settings and other-instance Show
links must continue opening in the browser.
