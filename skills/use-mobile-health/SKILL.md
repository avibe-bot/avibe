---
name: use-mobile-health
description: Read steps, activity, workouts, sleep, heart rate, resting heart rate and heart rate variability synced from the user's iPhone to their own Avibe instance, or connect, refresh and revoke that synchronization.
requires: mobile-device
---

# Mobile health

Use the local CLI. Every Agent in this instance may read. Anyone who can reach
this instance and its Agents can see synced data; the owner controls that
through the instance's access settings. Reading puts values into the current
model context and conversation. Read only the
metrics and dates relevant to the user's question.

```bash
vibe mobile health status
vibe mobile health read --metric sleep,steps --period last7d --max-age 6h
vibe mobile health read --metric activity,workouts --from 2026-11-01 --to 2026-11-07
vibe mobile health read --metric steps --period today --refresh --wait 20
vibe mobile health read --metric heart_rate,resting_heart_rate,hrv --period last7d
vibe mobile health connect --wait 0
vibe mobile requests show mreq_0123456789abcdef0123456789abcdef
vibe mobile requests await mreq_0123456789abcdef0123456789abcdef --timeout 20
vibe mobile health revoke
```

`status` can report `read_allowed: false` and `sync_state: unknown` when the
instance cannot verify its owner. Follow the English `diagnostic.error` and
`diagnostic.details.reason`; this is not evidence that data was deleted or the
phone denied access. Stored data is preserved while verification is unavailable.
A verified owner subject survives email changes; an actual owner transfer
revokes the prior sync.

For `legacy_owner_unproven`, the CLI gives `next_action: "revoke_then_connect"`
(inside `diagnostic` for status). First ask the user to confirm that recovery
will delete the instance's retained Health data. Only after they agree, run
`vibe mobile health revoke`, then `vibe mobile health connect`. The iPhone
confirmation starts a new connection and backfills the last 30 days that
HealthKit can still supply. Do not reconnect automatically or substitute
disconnecting only on iPhone: the instance-side revoke is required.

If reading returns `not_connected`, run `connect`. Its conversation card and
notification let the user authorize on iPhone. An explicit native confirmation and iOS Health permission request precede synchronization;
the browser receives no health values or device credential. If a metric reports
`confirmation_required: true`, use `connect` to confirm all supported metrics not yet confirmed. Existing
metrics keep syncing while the user confirms the additions. An older App needs
updating to confirm new metrics; an older instance accepts only the original four.
Connect always covers all missing supported types; repeated calls share the pending
request. The user can choose individual read permissions in iOS. `--metric` is
only for reading, not connecting.
Do not prompt again merely because data is empty: HealthKit conceals read denials.

`read` uses local daily data. Check `availability`, freshness and all three
times (`latest_sample_end_at`, `queried_at`, `received_at`). `empty` means no
samples, not zero or denial. `not_synced` means no upload for that day. A null
sleep component is missing data; never replace it with zero.

Heart summaries are daily, using the phone's timezone. `heart_rate` contains
`min_bpm`, `average_bpm`, `max_bpm`; `resting_heart_rate` contains the latest daily
estimate as `bpm`; `hrv` contains mean SDNN as `sdnn_ms` (not RMSSD). Heart rate
and HRV use HealthKit statistics across readable sources; resting heart rate uses
the latest sample, including third-party sources. This is not a continuous pulse
or a promise to match the Health app's presentation. Without readable samples,
including when no Watch supplies them, the result is `empty`, never zero.

`--refresh` asks the phone to query and upload. `device_wait_timeout` is not a
successful refresh: use existing data in `details.data` and state its time.
Callbacks default to `AVIBE_SESSION_ID`; `--callback-session-id ID` chooses
another session, and `--no-callback` suppresses continuation. The synchronous
waiter or the callback continues once. Callback messages contain status only;
run `read` to obtain the data.

Use `revoke` only when the user asks to disconnect and clear, or confirms that
deleting everything is what they want: it ends every phone's link and deletes
all synced health history on this instance. To stop syncing but keep history,
the user turns Health off for the iPhone on the Devices page. Turning off read
access in iOS Health settings does not end the link: the phone keeps sending its
recent days, which then read as empty. Do not export values to Show Pages, memory, logs,
or another service. Sync stays bound to the instance owner. Synced health data has
no age limit and stays when a phone is signed out, replaced or unused; only
`revoke` or an owner change clears it.

中文：用本机命令按需读指标和日期，并说明数据时间。未连接时发起连接，请用户在
iPhone 授权；空数据不代表零或拒绝。刷新超时使用已有数据，不声称刷新成功。
用户要求断开并清空，或确认要删除全部数据时，才执行 revoke，它会删除全部健康历史；只想停止同步时，请用户在设备页关闭这台 iPhone 的健康，历史会保留；只在 iOS 健康设置里关闭读取权限不会断开，最近几天会被同步成空数据。数值会进入当前模型和会话，不写入 Show、记忆或日志。
