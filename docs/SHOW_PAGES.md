# Show Pages

## Synchronous API Requests

Show Page API handlers under `/show/<session>/api/` and `/p/<share>/api/` have a
90-second request timeout by default. A handler that exceeds the deadline returns
HTTP 504 with this machine-readable body:

```json
{"error":"show_runtime_request_timeout"}
```

A Runtime startup, installation, or transport failure remains a different
condition and returns HTTP 503 with `show_runtime_unavailable`.

Owners can change the synchronous API deadline through the normal V2Config API:

```json
{
  "runtime": {
    "show_page_api_timeout_seconds": 120
  }
}
```

Send this as a partial `POST /api/config` payload using the same CSRF-protected
settings API as other global configuration. The value must be a finite number
greater than zero and applies to subsequent Show Page API requests without a
service restart. Ordinary Show Page assets keep their shorter Runtime transport
timeout.

Use synchronous handlers only when the work can reliably finish inside the
configured deadline. Longer operational work should start a background refresh,
return an accepted response, store a cached snapshot, and let the page poll that
snapshot. Raising the deadline should not replace a background job for work that
can take several minutes or survive a browser disconnect.

## Managed Node.js Runtime

The default packaged Show Runtime uses an existing usable system or Desktop-pinned
Node.js (`^20.19.0` or `>=22.12.0`) whenever one is available. When no usable
Node.js is present, Avibe downloads an official pinned **Node.js 22.24.0**
distribution on demand—only on first Show Page use or explicit
`vibe runtime prepare`, never during clean CLI installation, upgrades, or idle
startup.

- **Supported platforms:** `x64` and `arm64` on macOS, Windows, and Linux with
  `glibc >= 2.28` (excludes Ubuntu 18.04, CentOS 7, and `musl` distributions
  such as Alpine). Unsupported platforms without a usable system Node.js report
  `runtime_platform_unsupported`.
- **Private isolation:** Installed under Avibe's private `runtime/node`
  directory. Only the `node` binary and `LICENSE` are extracted (disk footprint
  including cached archive: ~173.4 MiB Linux x64, ~170.8 MiB Linux arm64,
  ~159.6 MiB macOS x64, ~155.7 MiB macOS arm64, ~117.6 MiB Windows x64,
  ~103.8 MiB Windows arm64). Avibe never modifies `PATH`, uses this binary for
  Show Runtime only, and has no `npm` requirement.
- **Scope:** Applies only to the default packaged Show Runtime manifest;
  explicit commands (`VIBE_SHOW_RUNTIME_BIN`) and custom provider or manifest
  overrides are unaffected.
- **License notice:** The official Node.js distribution includes its `LICENSE`
  file in both the downloaded archive and the extracted `runtime/node`
  directory; upstream license:
  [Node.js v22.24.0 LICENSE](https://github.com/nodejs/node/blob/v22.24.0/LICENSE).
