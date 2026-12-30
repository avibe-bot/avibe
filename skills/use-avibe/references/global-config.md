# Global Configuration and Platforms

### Global config

- `GET /api/config`
  - returns the current V2 config payload
- `POST /api/config`
  - accepts a partial object, deep-merges it with current config, validates it through `V2Config.from_payload`, then persists it
  - use for platform credentials, enabled platforms, primary platform, runtime defaults, agent defaults, UI config, remote-access provider settings, update policy, and global toggles
  - the handler only persists and (for `remote_access`) reconciles the cloudflared tunnel; running platform adapters keep using their previous credentials and transport until a restart. Plan a `vibe restart --delay-seconds 60` after any credential, `proxy_url`, or transport-level change.

Important config payload shape:

```json
{
  "platform": "slack",
  "platforms": {
    "enabled": ["slack", "discord", "telegram", "lark", "wechat"],
    "primary": "slack"
  },
  "mode": "self_host",
  "version": "v2",
  "slack": {
    "bot_token": "xoxb-...",
    "app_token": "xapp-...",
    "signing_secret": "...",
    "team_id": "T...",
    "team_name": "...",
    "app_id": "A...",
    "require_mention": false,
    "disable_link_unfurl": false,
    "proxy_url": null
  },
  "discord": {
    "bot_token": "...",
    "application_id": "...",
    "require_mention": false,
    "thread_auto_archive_minutes": 10080,
    "guild_allowlist": null,
    "guild_denylist": null,
    "proxy_url": null
  },
  "telegram": {
    "bot_token": "123:abc",
    "require_mention": true,
    "forum_auto_topic": true,
    "use_webhook": false,
    "webhook_url": null,
    "webhook_secret_token": null,
    "allowed_chat_ids": null,
    "allowed_user_ids": null,
    "proxy_url": null
  },
  "lark": {
    "app_id": "...",
    "app_secret": "...",
    "require_mention": false,
    "domain": "feishu",
    "proxy_url": null
  },
  "wechat": {
    "bot_token": "...",
    "base_url": "https://ilinkai.weixin.qq.com",
    "cdn_base_url": "https://novac2c.cdn.weixin.qq.com/c2c",
    "require_mention": false,
    "proxy_url": null
  },
  "runtime": {
    "default_cwd": "/path/to/workdir",
    "log_level": "INFO",
    "resource_governance": {
      "mode": "auto",
      "agent_pids_max": 4096
    }
  },
  "agents": {
    "opencode": {
      "enabled": true,
      "cli_path": "opencode",
      "auto_update": true,
      "default_agent": null,
      "default_reasoning_effort": null
    },
    "claude": {
      "enabled": true,
      "cli_path": "claude",
      "auto_update": true,
      "idle_timeout_seconds": 600
    },
    "codex": {
      "enabled": true,
      "cli_path": "codex",
      "auto_update": true,
      "idle_timeout_seconds": 600
    }
  },
  "ui": {
    "setup_host": "127.0.0.1",
    "setup_port": 5123,
    "open_browser": true
  },
  "remote_access": {
    "provider": "vibe_cloud",
    "vibe_cloud": {
      "enabled": false,
      "backend_url": "https://avibe.bot",
      "public_url": "",
      "instance_id": "",
      "client_id": "",
      "issuer": "",
      "authorization_endpoint": "",
      "token_endpoint": "",
      "jwks_uri": "",
      "redirect_uri": "",
      "tunnel_token": "",
      "instance_secret": "",
      "session_secret": "",
      "cloudflared_path": "",
      "transport_protocol": "auto",
      "auto_recovery": true,
      "optimization_profile": "balanced",
      "edge_ip_version": "4",
      "edge_bind_address": "",
      "dev_login_hint": ""
    }
  },
  "update": {
    "auto_update": true,
    "check_interval_minutes": 60,
    "idle_minutes": 30,
    "notify_admins": true,
    "prereleases": false
  },
  "ack_mode": "typing",
  "language": "en",
  "show_duration": false,
  "include_time_info": true,
  "include_user_info": true,
  "reply_enhancements": true
}
```

Discord server access belongs to `/api/settings`, not `/api/config`. Store enabled
servers under `guilds`, next to channel settings:

```json
{
  "platform": "discord",
  "guilds": {
    "900740769198006293": { "enabled": true }
  },
  "channels": {
    "1067738479234138202": { "enabled": true }
  }
}
```

When switching the active platform, update `platforms.primary` and make sure `platforms.enabled` contains the new primary. Keep the legacy `platform` field aligned for readability, but `platforms.primary` is the real multi-platform source of truth.

Per-platform fields worth knowing about:

- every platform inherits `proxy_url` from the shared `BaseIMConfig`. Set it when the host machine cannot reach the upstream API directly. Accepts standard HTTP/HTTPS proxy URLs and any `socks*://` URL (`socks4`, `socks4a`, `socks5`, `socks5h`). SOCKS variants route through `aiohttp_socks`.
- `slack.disable_link_unfurl` suppresses link previews when posting messages.
- `discord.thread_auto_archive_minutes` must be one of `60`, `1440`, `4320`, or `10080`.
- `discord.guild_allowlist` / `guild_denylist` are legacy input lists; current runtime server access lives in `/api/settings` under `guilds`.
- `telegram.forum_auto_topic` enables automatic topic creation in forum chats; `use_webhook` plus `webhook_url` / `webhook_secret_token` switches Telegram delivery to the webhook transport.
- `telegram.allowed_chat_ids` / `allowed_user_ids` restrict which chats and users Telegram will respond to.
- `wechat.cdn_base_url` controls the CDN host used for fetching WeChat media; the default `novac2c.cdn.weixin.qq.com` is the official c2c CDN.
- `update.auto_update`, `check_interval_minutes`, and `idle_minutes` control unattended upgrades; `notify_admins` posts the upgrade announcement to bound admins.
- `update.prereleases` (default `false`) also offers GitHub-only release candidates (`gh-vX.Y.ZrcN`): the version dialog, `vibe check-update`, `vibe upgrade`, notifications, and auto-update then offer the newest of stable and pre-release. Turning it off never downgrades; the next newer stable release is offered. The desktop app keeps this switch in its own update channel instead.
- `agents.<backend>.auto_update` (default `true`) installs a newer backend CLI release on the same check once `idle_minutes` have passed without a message and no turn is using that backend; messages that arrive during the install run afterwards. Each release is tried once unattended, and `check_interval_minutes = 0` stops it as well.
- `ui.setup_host`, `setup_port`, and `open_browser` configure the local Web UI server; changing host or port requires `POST /api/ui/reload`.

Secret-bearing config fields that you should not print:

- `slack.bot_token`
- `slack.app_token`
- `slack.signing_secret`
- `discord.bot_token`
- `telegram.bot_token`
- `telegram.webhook_secret_token`
- `lark.app_id` (treat as a sensitive identifier)
- `lark.app_secret`
- `wechat.bot_token`
- `gateway.workspace_token`
- `gateway.client_secret`
- `remote_access.vibe_cloud.tunnel_token`
- `remote_access.vibe_cloud.instance_secret`
- `remote_access.vibe_cloud.session_secret`
- `remote_access.vibe_cloud.client_id`
- any `proxy_url` value that embeds credentials such as `user:pass@host`

### Platform discovery and validation

- `GET /api/slack/manifest`
  - returns Slack app manifest JSON for setup
- `POST /api/slack/auth_test`
  - payload: `{"bot_token": "xoxb-..."}`
- `POST /api/slack/channels`
  - payload: `{"bot_token": "xoxb-...", "browse_all": false}`
- `POST /api/discord/auth_test`
  - payload: `{"bot_token": "..."}`
- `POST /api/discord/guilds`
  - payload: `{"bot_token": "..."}`
- `POST /api/discord/channels`
  - payload: `{"bot_token": "...", "guild_id": "..."}`
- `POST /api/telegram/auth_test`
  - payload: `{"bot_token": "123:abc"}`
- `POST /api/telegram/chats`
  - payload: `{"include_private": false}`
- `POST /api/lark/auth_test`
  - payload: `{"app_id": "...", "app_secret": "...", "domain": "feishu"}`
- `POST /api/lark/chats`
  - payload: `{"app_id": "...", "app_secret": "...", "domain": "feishu"}`
- `POST /api/lark/temp_ws/start`
  - payload: `{"app_id": "...", "app_secret": "...", "domain": "feishu"}`
- `POST /api/lark/temp_ws/stop`
  - payload: `{}`
- `POST /api/wechat/qr_login/start`
  - payload: `{"base_url": "https://ilinkai.weixin.qq.com"}` or `{}`
- `POST /api/wechat/qr_login/poll`
  - payload: `{"session_key": "..."}`

WeChat QR login is special: when login is confirmed and a token is returned, the API auto-binds the WeChat user and schedules an internal service restart so the new token can take effect. Do not add an extra restart unless the user asks.

### Change the global default working directory

Use `POST /api/config`:

```json
{
  "runtime": {
    "default_cwd": "/path/to/workdir"
  }
}
```

Do not overwrite scope-level `custom_cwd` entries.

### Turn the iPhone App's own hold-to-talk recognition off or on

In the iPhone App, the App itself recognises a hold on the composer or the main Bot and records
every voice take. If hold-to-talk or tap-to-talk misbehaves there (taps that do not focus the
input, holds that do not record), turn that off with `POST /api/config`:

```json
{
  "audio_asr": {
    "app_hold": false
  }
}
```

The page then recognises holds and records as it did before, in the same App build. No restart
is needed: it takes effect the next time the user opens a conversation or the App. Send
`"app_hold": true` to turn it on again. Voice input itself stays on either way; this is not
`audio_asr.enabled`.

### Make a tap on the main Bot open no microphone in the iPhone App

In the iPhone App, a touch on the main Bot's button in the tab bar opens the microphone at
once, as a touch on the composer does, so a hold there loses no first word. A plain tap on that
button therefore opens the microphone for a moment (nothing of it is kept or sent). To have that
one button open the microphone only when the hold is recognised, use `POST /api/config`:

```json
{
  "audio_asr": {
    "app_hold_main_at_touch": false
  }
}
```

No restart and no new App build are needed: it takes effect the next time the user opens a
conversation or the App. The composer is not changed by it. Send `"app_hold_main_at_touch": true`
to go back. It needs the iPhone App from TestFlight 51.1 on. What it costs: a hold on that button
then records from the cue, so what is said in the first moment of the press is not in the take.

### Set when a hold's microphone may start in the iPhone App

From TestFlight 52.1, the iPhone App prepares the microphone when a finger comes down on the
composer or the main Bot, and starts it only if the finger is still down at a set moment: 100 ms
after touch-down by default. A tap that has lifted by then never opens the microphone (no orange
dot); a longer moment spares longer taps, and a hold records from that moment on. To set it, in
whole ms from 0 to 500, use `POST /api/config`:

```json
{
  "audio_asr": {
    "app_hold_start_ms": 80
  }
}
```

Send `null` to go back to the default. If the orange dot shows on plain taps, raise
`app_hold_start_ms` first: the dot comes with the microphone's start, and a tap that has lifted by
the start opens nothing. On desktop browsers and the Desktop App, `audio_asr.mouse_hold_start_ms`
(also whole ms from 0 to 500, or `null` to fall back to `app_hold_start_ms`, and to 200 where that is unset too) sets a separate start
delay for mouse presses while touch and pen keep `app_hold_start_ms`: the microphone opens at the
configured delay or that surface's hold recognition (e.g. 350 ms on the composer and Bot avatars),
whichever comes first. `"app_hold_prepare_at_touch": false` is only a safety valve, in case
preparing the microphone at touch-down ever shows the indicator by itself on some device (it does
not on an iPhone 17 Pro with iOS 27.2.1): the App then prepares nothing before the start, and
every hold starts a little later. No restart and no new App build are needed for either: it
takes effect the next time the user opens a conversation or the App.

### Switch primary platform

Use `POST /api/config` and keep `platforms.enabled` complete:

```json
{
  "platform": "discord",
  "platforms": {
    "enabled": ["slack", "discord"],
    "primary": "discord"
  }
}
```

Make sure the target platform config section exists and validates. Do not delete old platform config unless the user explicitly asks.

### Configure an outbound proxy for an IM platform

When the host cannot reach a platform API directly, set `proxy_url` on that platform's config block.

Use `POST /api/config` with only the proxy field for the affected platform:

```json
{
  "telegram": {
    "proxy_url": "http://proxy.internal:3128"
  }
}
```

Notes:

- `proxy_url` accepts `http://`, `https://`, and any `socks*://` scheme (`socks4`, `socks4a`, `socks5`, `socks5h`). The SOCKS variants route through `aiohttp_socks` (bundled).
- Set the field to `null` (or omit it on a fresh save) to disable the proxy.
- `POST /api/config` only persists the new value; running platform adapters keep their old transport until the service restarts. After saving, run `vibe restart --delay-seconds 60` (or `POST /api/control {"action":"restart"}` with the user's confirmation) so the proxy applies to live connections.
- Do not paste credentialed proxy URLs (`user:pass@host`) into logs or chat replies; mask the credentials portion when reporting back.
