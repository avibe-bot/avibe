# Avibe CLI 参考手册

## 快速开始

```bash
vibe              # vibe start 的别名
vibe start        # 按需启动 Avibe（打开 Web UI）
vibe start --no-open-browser  # 启动/复用 Avibe，但不打开浏览器
vibe status       # 查看服务状态
vibe remote       # 绑定这台电脑，开启远程访问
vibe screenshot   # 截取本机桌面截图
vibe stop         # 停止所有服务
```

## 命令详解

`vibe` CLI 主要由 Agent 调用，因此所有命令遵循同一套语法和同一条输出规则。

### 语法

- **指定 Session。** 只用 `--session-id <id>` 指定 Session。作用于单个 Session 的
  命令（`vibe session get`、`update`、`send-now`、`queue list`、`queue remove`
  以及各个 `vibe show` 命令）和 [Session 归属的列表](#session-归属的列表) 一样，
  默认使用 `AVIBE_SESSION_ID` 对应的调用方 Session。在 Avibe Agent shell 之外
  没有默认值，命令以 `missing_caller_session` 失败。
- **指定其他对象。** Agent 名称，run、task、watch、Vault secret 的 id，以及排队
  消息的 id 都是位置参数：`vibe session queue remove <message-id> --session-id <id>`。
- **消息文本。** 所有发送或保存消息的命令都用 `--message-file - <<'MSG_END'`：正文写在下面几行，最后一行是
  `MSG_END`。双引号内 shell 会执行反引号和 `$`，带引号的 heredoc 不会。`--message '<一行>'` 只用于
  不含引号、反引号和 `$` 的一行；`--message-file PATH` 读取文件。
- **可见性。** `--visible` 让 `vibe agent run` 新建或 fork 的 Session 面向用户
  （新建的委派 Session 默认在后台）。`vibe session update` 使用 `--visible` 或
  `--hidden`。
- **只有一种写法。** 没有别名、隐藏的兼容参数或已弃用的命令；已移除的写法会作为
  未知参数报错。

### 输出

- **面向 Agent 的命令**（`agent`、`runs`、`harness`、`session`、`task`、`watch`、
  `show`、`vault`、`data query`、`data skill-usage`、`skill list` 和 `status`）
  在 stdout 输出一个 JSON 对象：
  `{"schema_version": 1, "ok": true, "kind": "<kind>", ...字段}`。它们接受
  `--json`，但不改变任何行为。`vibe data query --format text` 则把各行输出为便于
  阅读的记录。
- **失败**：这些命令的失败以及所有参数错误，都会在 stderr 输出同样的信封，其中
  `"ok": false`、`"kind": "error"`，并带有稳定的 `code`、`error` 文本，必要时还有
  `hint`、`help_command` 和 `details`。退出码非零。
- **内容型命令**直接输出内容：`vibe skill load` 输出 Skill 正文，`vibe computer`
  输出精简的观察格式（`--json` 返回驱动的原始负载），`vibe vault run` 原样转出所运行
  命令的输出，`vibe debug prompt export` 输出它的导出文档。
- **运维命令**面向终端前的用户，输出文本。`version`、`check-update`、`doctor`、
  `runtime`、`remote` 和 `autostart` 子命令、`screenshot` 和 `data retention` 加
  `--json` 时输出 JSON 信封。服务生命周期命令 `start`、`stop`、`restart`、`upgrade`
  以及 `vibe remote` 和 `vibe remote login` 只输出进度文本，不接受 `--json`。
- **语言。** CLI 的帮助、错误、提示和通知始终是英文，与配置的界面语言无关。IM、
  Web UI 和通知遵循配置的语言；Web 诊断面板用该语言显示与 `vibe doctor` 相同的诊断。

### 有界列表输出

面向 Agent 的集合命令共用同一套分页契约：`vibe agent list`、`vibe agent models`、
`vibe runs list`、`vibe session list`、`vibe session queue list`、Vault 的
list/find/tags、Show Page 的 list/marks、`vibe data query`、`vibe task list` 和
`vibe watch list`。默认返回 20 条，支持 `--page` 和 `--limit`。单页最多 100 条：
更大的 `--limit` 按 100 读取，`pagination.limit` 报告实际使用的上限。小于 1 的
`--limit` 或 `--page` 返回 `invalid_pagination` 错误。不提供无分页的 `--all` 绕过。
使用 `pagination.next_command` 继续翻页；完整记录详情通过对应的 `show` 或 `get`
命令获取。`vibe skill list` 与 system prompt 中的 Skill 目录分页一致，因此只接受
`--page`。

列表行只携带决定下一步所需的字段，并省略 null、空值和零值字段，因此缺失的字段即表示
未设置。Show Page 的列表行只有 `session_id`、`visibility`、`active_url`（用于分享的
URL）、`path`（要编辑的工作目录）和 `updated_at`。Agent 的列表行是 `name`、
`backend`、`model`、`reasoning_effort`、`source` 和 `updated_at`；已停用的 Agent
另带 `enabled: false`。Vault 的列表行在 `vibe vault list` 和 `vibe vault find` 中
相同，包括 secret 的 `name`、`kind`、`protection`、`fields`（多字段 secret 另带
`default_field`，即单写 `NAME` 时选中的字段）、`tags`、`description`、`policy`、
keypair 的 `signing_curve` 和 `signing_addresses`，以及 `vibe vault sign` 可用该密钥时的
`always_ask: true` 表示每次签名都需要用户批准；keypair 的 `agent_signable: true` 只表示 Agent 可以调用 `vibe vault sign`，两者是不同状态。行中从不包含 secret 值。`vibe task show`、`vibe watch show`、
`vibe runs show`、`vibe session get`、`vibe agent show` 和 `vibe show status` 输出完整
记录；加上 `--brief` 则只输出对应 list 命令打印的那一行。已删除的 Task 或 Watch 显示
`lifecycle_state: "removed"` 和 `removed_at`，不再带它已经没有的实时字段（`enabled`、
健康状态、下次触发或 waiter 状态）。

### Session 归属的列表

`vibe harness status`、`vibe runs list`、`vibe task list`、`vibe watch list`
和 `vibe show list` 读取归属于某个 Agent Session 的记录，共用同一套范围语法：

```bash
vibe watch list                          # 调用方 Session（AVIBE_SESSION_ID）
vibe watch list --session-id sesk8m4q2p7x   # 其他 Session
vibe watch list --global                 # 所有 Session
```

在 Avibe Agent shell 内默认读取调用方 Session。在 Agent shell 之外没有默认值：
需要传 `--session-id` 或 `--global`，否则命令以 `missing_caller_session` 失败。
两个参数不能同时使用。每个响应都用 `session_id` 和 `global` 说明实际读取的范围，
`pagination.next_command` 会重复你传入的范围参数。

Session 的 Run 包括在它里面运行的、由它的 Agent 派发的，以及结果回调给它的 Run，
因此委派出去的工作对委派方 Session 仍然可见。Watch 归属于它回调的 Session，
Task 归属于创建它的 Session（创建方未知或已不存在时归属于它运行所在的 Session），
Show Page 按 Session id 归属；Watch 和 Task 的归属与 Workbench 的“只看本会话”一致。
`vibe harness status` 会保留控制器故障，以及涉及该 Session 的工作目录冲突。

### 谁在做什么：`vibe who`

`vibe who` 显示调用者自己的这棵树：谁在等它（向它发了请求、等它回复的 Session，以及问了什么）、
它派出的、正在运行或最近 6 小时活跃过的 Session（每个一行）、它自己在等什么（它的 Watch、
Task 和还没结束的派发）。Session 写成 `#<session-id>`，伙伴写成 `@<bot:handle>`，在 Web 和 IM
上显示为可点开的标题和名字。没有调用者 Session（人在终端里）时，仍像以前一样显示伙伴和所有
正在运行的 Session。

```bash
vibe who                      # 你的树：谁在等你、进行中的派发、最近 6 小时活跃过的 Session、你在等什么
vibe who product              # 一个伙伴：它手上的事、进行中的派发以及最近 6 小时活跃过的协作 Session
vibe who product --all        # 同上，展开最多 100 项事项及最近 24 小时活跃过的协作 Session
vibe who ses3eqbd6mtfe        # 一个 Session 的全部字段
vibe who --q quota            # 在可见伙伴和最近 24 小时活跃的 Session 中按关键词查找（匹配任意词）
vibe who --all                # 这棵树，加上伙伴与其他所有 Session（每条一行，按 6 小时 / 24 小时分节）
vibe who --json               # 同样的内容，数据格式
vibe who qa@harbor --label Client --unlabel Friend   # 给联系人加一个标签、去掉另一个；伙伴（product）同样
```

`doing:` 是 Session 最近自己写的那一行，取自它每个 Turn 结尾收尾单里的 `doing`；没写过，或者已经过时，就显示 `last asked:`（单行、
截断并加引号的最近任务/请求；背后没有消息时不显示）。自己写的一行在之后三个 Turn 内、或者两小时的活动内算有效；超出后
改回显示 `last asked:`，原来那行标为 `possibly stale`。`last` 是最近一条回复的第一句。
`waits` 列出它挂着的 Watch、Task，以及它派出、还没结束的 Session。取自对话的文字按对话记录
的方式脱敏。

`--bot HANDLE` 和 `--session-id ID` 仍作为位置参数 `ADDRESS` 的别名保留（已存在的 Session
id 优先于同名伙伴 handle）。伙伴名片将进行中的派发（`dispatched, still open`）与最近 6 小时
（`--all` 为 24 小时）活跃过但已回复的协作 Session 分节列出。事项来自伙伴 `AGENTS.md` 里的
未结事项索引；一条列表项里可以用分号写多个 `name: target`。`ADDRESS/NUMBER` 会忽略 `/NUMBER`。`--q WORDS`
只搜索可见伙伴和最近 24 小时活跃的所有可见 Session 的投影字段（标题、`doing:`、`last asked:`、
项目和伙伴事项），不扫描最近回复、原始消息历史，也不会触及私密话题内容。

默认视图的 `--json` 返回 `you`、`waiting_on_you`、`dispatched`、`recent_dispatched`、
`waiting_on` 和 `others`；`bots` 和 `sessions`（含 `yours`、`live`、`recent_6h`、`recent`）
只在 `--all` 或没有调用者 Session 时出现。每个 Session 行带 `backend`。

和其他伙伴命令一样，`vibe who` 对管理这台 Avibe 的人开放。`vibe who set` 已经取消：它什么都不改，
只说明这一行现在从哪里来。

对于在开启信件功能的 Avibe 上拥有邮箱的伙伴，`vibe who` 还会列出自己的地址（默认发信地址在
前），`vibe who --bot HANDLE` 会显示其他伙伴已开启的发信地址，`vibe who --all` 会在末尾
列出用户的联系人：别的 Avibe 上的伙伴，和用普通邮箱的人，每位带着用户自己的称呼、备注和标签；`vibe who --q WORD`
会在所有联系人里找。`vibe who ADDRESS --label WORD` 给伙伴或联系人加上用户的一个标签（已有的，或最多
16 个字符的新标签），`--unlabel WORD` 把它去掉；两者都可以重复。标签在「联系人」页给列表分组，只留在这台
Avibe 上：这里的伙伴能看到，对方看不到。能改联系人称呼和备注的人可以改它的标签，能给伙伴改名的人可以改伙伴的标签。
`vibe who add ADDRESS --say TEXT` 向用户提议加一位别的 Avibe 上的联系人（单行最多
100 个字符），`vibe who remove ADDRESS` 撤回自己的提议。

### 由服务执行的变更

`vibe send`、`vibe inbox`、`vibe outbox`、`vibe agent run`、`vibe task add|update|pause|resume|run|remove`、
`vibe watch add|update|pause|resume|remove`、`vibe session update|send-now`、
`vibe session queue remove` 和 `vibe runs cancel` 会把解析后的命令交给正在运行的
Avibe 服务，由服务检查调用方并执行。读取命令（`list`、`show`、`get`、`queue list`）
仍然直接读取状态。

- 这些命令需要正在运行且支持它们的 Avibe 服务，不会离线写入，也不会自动启动服务。
  `execution: not_executed` 表示没有任何变更：没有服务应答时是 `service_unavailable`，
  正在运行的服务版本过旧、不认识该命令时是 `unsupported_operation`。请明确启动或更新
  服务后再试。`vibe send`、`vibe topic`、`vibe inbox` 和 `vibe outbox` 输出纯文本。
- `execution_unknown` 表示变更可能已经生效，只是响应丢失。先检查结果（`vibe runs list`、
  `vibe task show`、`vibe watch show`、`vibe session get`），不要盲目重试。
- `--message-file` 由 CLI 自身读取，包括 stdin（`-`）和 shell 进程替换文件描述符，而且在服务
  检查请求之前读取，所以即使请求随后被服务拒绝，也会读取（并可能等待）这些输入。相对
  路径、开头的 `~` 和默认目录（`--cwd`、命令任务的目录）指你所在 shell 的目录和主目录。
- `vibe watch add` 仍会等待新 Watch 的首个周期。这个等待由服务限定上限，在大量 waiter
  正在恢复时会放宽，因此 CLI 不为它另设响应期限。

## 远程访问 Web UI

默认情况下，Web UI 只监听在运行 Avibe 的那台机器的 `127.0.0.1:5123`。

如果你希望从另一台设备打开 Web UI，或者把 Avibe 安装在远端服务器上，请把这台电脑绑定到你的 avibe.bot 账号：

```bash
vibe remote login
```

命令给出一个链接。在任何设备上打开它，登录并取一个名字；终端随后显示账号和地址，请你确认。确认后它会启动安全隧道；Avibe 没有运行时一并启动。


### `vibe`

`vibe start` 的别名。

```bash
vibe
```

**行为：**
- 按需启动 Avibe
- 复用已运行的进程
- 在浏览器中打开 Web UI
- 从比最近一次激活更旧的安装运行时只给出警告：裸 `vibe` 也是 systemd 和 launchd 的启动入口，因此它不会拒绝启动

### `vibe start`

按需启动 Avibe。默认会在浏览器中打开 Web UI；也可以显式抑制。

```bash
vibe start
vibe start --no-open-browser
vibe start --allow-downgrade
```

**行为：**
- 如果主服务与 Web UI 已在运行，则复用现有进程
- 打开设置向导 `http://127.0.0.1:5123`
- 使用 `--no-open-browser` 时，服务和 Web UI 的启动/复用逻辑不变，但不会额外拉起系统浏览器窗口
- **保留已运行的进程** — 需要明确重启时请使用 `vibe restart`
- `vibe start` 和 `vibe restart` 会拒绝运行比最近一次激活更旧的安装，例如 `PATH` 中更靠前的旧 `vibe`。错误信息会写明两个版本以及应改用的启动器；如确实要运行旧版本，请加 `--allow-downgrade`。桌面应用只给出警告。
- 在 macOS 和 Linux 上，如果调用方的 `PATH` 缺少登录 shell `PATH` 中的任何一项（例如通过非交互 SSH 或 cron 启动），`vibe start` 和 `vibe restart` 会让 Avibe 以及所有 Agent Session 使用登录 shell 的 `PATH`。调用方已包含全部条目时（例如终端），其 `PATH` 保持不变；调用方放在系统目录之前的条目（例如服务单元的虚拟环境）仍排在最前。每次启动只以 `$SHELL -l -i -c` 运行一次登录 shell，只读取 `PATH`；10 秒内没有结果时，Avibe 使用调用方的 `PATH` 启动并给出提示。
- 由桌面应用启动时，只复用或替换该应用自己 Runtime 的主服务和 Web UI。如果这里运行的是另一个 Avibe，会说明原因并以状态码 3 退出，那个 Avibe 继续运行。

### `vibe stop`

完全停止所有 Avibe 服务。

```bash
vibe stop
```

**行为：**
- 停止主服务
- 停止 Web UI 服务器
- **终止 OpenCode 服务器** — 当你需要重启 OpenCode 时使用此命令
- 当这个 Avibe 由桌面应用管理时拒绝执行，什么都不停止。请从系统托盘或菜单栏停止。拒绝时会说明原因并以状态码 3 退出。
- 在属于同一个 Avibe home 的 Agent Session 的 shell 中运行时拒绝执行，什么都不停止，并以状态码 3 退出。

### `vibe restart`

重启 Avibe（主服务 + Web UI）。重启过程中会终止 OpenCode 服务器。

```bash
vibe restart
vibe restart --delay-seconds 60
vibe restart --allow-downgrade
```

**行为：**
- 停止主服务和 Web UI，然后重新启动
- 使用 `--delay-seconds N` 时，重启会在 `N` 秒后执行，让当前对话先收到回复
- 在桌面应用的 Runtime 内运行时（例如由它启动的 Agent），只重启该 Runtime。如果这里运行的是另一个 Avibe，则什么都不重启，说明原因并以状态码 3 退出；在 Web UI 中重启也会显示同样的拒绝，而不会重启。
- 在 macOS 上，Avibe 运行在启动它的进程所在的登录会话中，而只有桌面会话可以访问钥匙串。因此，从桌面会话之外发起的重启（例如通过 SSH），会交给正在运行且位于桌面会话内的 Avibe 来执行：命令会打印任务 ID，并说明由正在运行的 Avibe 执行重启；重启后的 Avibe 仍在桌面会话内，并沿用原有的环境变量。正在运行的 Avibe 使用它自己的启动器重启：调用方不传入任何路径，其环境变量也不会生效；如需更改其中任何一项，请在这台 Mac 桌面上的终端中重启。
- 如果没有位于桌面会话内的 Avibe 可以执行（没有 Avibe 在运行、正在运行的 Avibe 本身就在桌面会话之外、它的版本早于这一行为，或调用方的 `vibe` 不是它重启所用的那份安装，例如虚拟环境或源码目录），重启仍由调用方执行，并给出警告：Avibe 将运行在桌面会话之外，保存在钥匙串中的凭据（GitHub CLI、Vault）不可用，直到在这台 Mac 桌面上的终端中运行 `vibe restart`。从桌面会话之外用 `vibe start` 启动 Avibe 时会给出同样的警告。由桌面应用管理的 Runtime 不受影响。

### `vibe status`

显示当前服务状态。

```bash
vibe status
```

**输出示例：**
```json
{
  "schema_version": 1,
  "ok": true,
  "kind": "service_status",
  "state": "running",
  "running": true,
  "pid": 12345
}
```

如果正在运行的服务比最近一次激活的安装更旧，输出还会包含 `generation_downgrade`
对象：其中有正在运行的 `version` 和 `generation`、`activated_version` 和
`activated_generation`，以及选中较新安装的 `launcher`。通过这个启动器重启即可运行新版本。

### `vibe autostart`

在 macOS 上，每次登录桌面时启动 Avibe。默认关闭，适用于 CLI 安装。

```bash
vibe autostart on
vibe autostart status
vibe autostart off
```

**行为：**
- `on` 写入一个用户级 LaunchAgent：`~/Library/LaunchAgents/bot.avibe.autostart.plist`，并把它加载到你的桌面会话。加载时它会运行一次，和登录时一样。通过 SSH 运行时，只要你有桌面会话，仍会加载到桌面会话；没有打开的桌面会话时，下次登录桌面后生效。这个文件本身就是开关，没有对应的配置项。
- 每次登录桌面时，这个 agent 运行一次然后退出：
  - 没有 Avibe 在运行：按 `vibe start --no-open-browser` 的方式启动 Avibe；
  - Avibe 已在当前桌面会话中运行：什么都不做；
  - Avibe 所在的登录会话已经结束，或它运行在另一个会话中（注销后重新登录，或通过 SSH 启动）：重启 Avibe，重启后它运行在桌面会话中，可以重新访问钥匙串；
  - 无法判断 Avibe 运行在哪个会话，或正在运行的 Avibe 属于桌面应用：什么都不做，并把原因写入 `~/.avibe/logs/autostart.log`。
- 两次登录之间不会运行任何东西。用 `vibe stop` 停止的 Avibe 会保持停止，直到下次登录桌面；Avibe 自己退出后也不会被重新拉起。
- launchd 启动这个 agent 时只提供最小的环境变量。Avibe 仍会取得你登录 shell 的 `PATH`（见 `vibe start`）；shell 配置文件导出的其他变量不会生效。
- 这个 agent 运行的是升级时始终指向当前安装的 `vibe` 启动器，所以 `vibe upgrade` 不会改动它。
- `off` 只卸载并删除这一个 LaunchAgent，不动其他任何东西。正在运行的 Avibe 继续运行。用安装脚本卸载 Avibe 时也会删除它。
- `status` 显示登录启动是否开启、agent 是否已加载到你的桌面会话、它运行的启动器，以及 macOS 把它归属到的解释器。
- **隐私权限。** 登录时启动的 Avibe 不是由终端启动的，所以不具备你授予终端的权限（例如“完全磁盘访问权限”）。macOS 把它归属到运行 `vibe` 的 Python 解释器。如果工作区位于受保护的文件夹（桌面、文稿、下载）或外接卷上，请把 `vibe autostart status` 给出的解释器添加到“系统设置 > 隐私与安全性 > 完全磁盘访问权限”。升级把 Avibe 换到另一个 Python 版本后，这个路径会变，请再看一次 `status`。
- 以下情况会拒绝执行且不做任何改动：在 Linux 和 Windows 上；在桌面应用管理的 Runtime 内（桌面应用有自己的登录启动设置）；`AVIBE_HOME` 指向另一个 home 时（agent 启动的是默认 home）；以及 `vibe` 从某个安装代（install generation）或虚拟环境内部运行时（升级会替换它们）。

这些子命令加 `--json` 时输出 JSON 信封。

### `vibe skill`

Avibe 为 Claude、Codex 和 OpenCode 提供统一的托管 Skill Catalog，并在由 Avibe
发起的 Turn 中关闭各 backend 自带的 Skill Catalog。

```bash
vibe skill list [--page N]
vibe skill load -- <name> [<name> ...]
```

`list` 按稳定顺序以 `skills` 返回当前可用的名称和描述，并附带 `pagination` 对象。
第 1 页也会注入 Agent 的 system prompt；如有更多 Skill，按
`pagination.next_command` 查看下一页。`load` 按给定顺序，把每个 Skill 的正文
分别放在各自的 `skill_content` 标签中输出。标签的 `directory` 属性是绝对路径，
Agent 可以据此读取 `SKILL.md` 同目录下的 reference 或运行 script。遇到未知名称时，
已加载的 Skill 仍会输出，随后以 `skill_not_found` 错误失败，并列出 `missing` 和
`loaded` 的名称。

Avibe 会直接发现现有 Skill，无需迁移：

- 项目级：从工作目录到 Session 绑定的 Avibe 项目根目录逐层查找 `.agents/skills`、
  `.codex/skills`、`.claude/skills` 和 `.opencode/skills`。该边界可以位于嵌套 Git
  仓库之上；未绑定项目的独立命令则以遇到的第一个 Git 根目录为边界；
- 全局：查找 `~/.agents/skills`、Codex 与 Claude 配置的 Skill 目录，以及
  `XDG_CONFIG_HOME` 下的 OpenCode 目录；
- Avibe 内置 Skill，以及 Codex 自带的 system Skill。

同名冲突时，内置 Skill 优先，其次是项目级，再次是全局。项目内更近的目录优先；
同一层级依次为 `.agents`、`.codex`、`.claude`、`.opencode`。用户 Skill 优先于
Codex 自带的默认项。Claude 插件中的 Skill 不属于静态目录。新的全局 Skill 默认安装到
`~/.agents/skills/<name>`，项目级 Skill
安装到 `<project>/.agents/skills/<name>`。

每次命令都会从磁盘重新解析，每个由 Avibe 发起的新 Turn 也会重新生成 Catalog。
因此新增、修改或删除 Skill 后，已有 Session 无需重启 Avibe，也无需新建 Session；
历史对话内容不会被重写。

#### 本地 Skill 统计与隐私

Skill 统计**默认开启**；升级后，若配置中没有
`runtime.skill_observability_enabled`，也会采用开启状态。Avibe 在本地记录
Catalog 提供情况及加载结果，用于未来的 Harness 优化；提供或加载过某个 Skill，
并不能证明 Agent 遵循了它，也不能证明任务已经完成。

记录包括 Skill 名称（含私有项目及全局 Skill）、来源类别、SHA-256 身份/描述/
内容版本哈希、时间戳、加载结果、耗时、正文的字节数，以及可确认的 Session/
项目/Turn、backend/platform 和 Avibe 版本关联。名称与 Session 关联仍可识别，
哈希并不使这些统计成为匿名数据；无法确认的执行归属保持未知。统计保存在本地
SQLite 数据库的 `agent_events` 与 `skill_usage_daily` 中，没有统计面板，也不
上传云端。此功能不会额外保存 Skill 正文、描述、prompt、凭据或明文文件路径。
正常向已配置的 Agent/model 提供所加载 Skill 的行为不变。

若要停止新增记录，请在当前 Avibe 状态根目录下的 `config/config.json` 中，将
`runtime.skill_observability_enabled` 设为 JSON 布尔值 `false`。显式配置了
`AVIBE_HOME` 时，根目录为 `$AVIBE_HOME`；否则为 `$HOME/.avibe`（新目录不存在
时兼容旧的 `$HOME/.vibe_remote`）。请把下面的字段合并到现有配置中，不要用
这个片段覆盖整个文件：

```json
{
  "runtime": {
    "skill_observability_enabled": false
  }
}
```

记录器每次写入前都会重新读取此设置，无需重启。关闭统计不影响 Skill 发现或
加载，也不会删除已有历史。若希望既不再记录，也不保留历史，请先关闭，再清除。

### `vibe data query`

对本地 SQLite 状态数据库执行一条受保护的只读 SQL 语句。结果默认每页 20 行，最多 100 行。
Agent 用它回忆当前 Session 或其他 Session 里之前做过的事。

```bash
vibe data query --sql "select session_id, title, excerpt(text, '报税') from digests where text like '%报税%' order by last_active_at desc" --format text
vibe data query --sql "select session_id, at, excerpt(text, 'watch list') from transcript where session_id = 'sesk8m4q2p7x' and text like '%watch list%' order by at desc" --format text
vibe data query --sql "select session_id, at, role, text from transcript where number = 50431" --format text
vibe data query --sql "select started_at, input, reply from turns where session_id = 'sesk8m4q2p7x' order by started_at" --format text
vibe data query --sql "select session_id, title from sessions where parent_session_id = 'sesk8m4q2p7x'"
vibe data query --sql "select group_concat(name, ', ') as tables from pragma_table_list where schema = 'main'"
vibe data query --sql "select group_concat(name, ', ') as columns from pragma_table_info('run_definitions')"
vibe data query --sql "PRAGMA table_info(run_definitions)" --limit 100   # 含类型与主键
vibe data query --sql "select id, status, created_at from agent_runs order by created_at desc"
vibe data query --sql-file query.sql --limit 50
```

四个历史视图为每次查询提供读取对话历史的稳定入口；原始表照样可以直接查询。先用 `digests`
认出 Session，再到 `transcript` 或 `turns` 里读细节。缓存诊断另外提供两个仅连接内
存在的临时视图，不会创建数据库表：

| 视图 | 列 | 含义 |
| --- | --- | --- |
| `digests` | `session_id`、`title`、`agent_name`、`last_active_at`、`parent_session_id`、`digest_at`、`mind`、`memo`、`now`、`text`、`backend` | 每个有内容的 Session 一行：它在做什么、进展到哪里。写过压缩摘要的 Vibey Session 给出最新一份摘要里的记忆，写于 `digest_at`：`mind`（心智：为谁、为什么，目标，关键决定，经验）、`memo`（备忘：保留的用户原话）、`now`（现场：进度与下一步），`text` 是三者合在一起。其他 Session 的 `text` 是它的第一条输入和最新一条回复。对于伙伴的话题，`agent_name` 和 `backend` 取自负责回答的伙伴。 |
| `sessions` | `session_id`、`title`、`agent_name`、`backend`、`model`、`status`、`workdir`、`created_at`、`last_active_at`、`parent_session_id` | 每个 Session 一行。`parent_session_id` 是用 `vibe agent run` 启动它的那个 Session。对于伙伴的话题，`agent_name` 和 `backend` 取自负责回答的伙伴。 |
| `transcript` | `session_id`、`at`、`topic`、`role`、`kind`、`text`、`turn_id`、`message_id`、`number`、`context_seq` | 所有有正文的消息，`at` 是送达时间。伙伴的 `session_id` 包含它的主话题和其他全部话题；`topic` 说明在哪里：`top...`，主话题是它的 handle，普通 Session 为 `NULL`。话题自己的 ID 也可以当作 `session_id` 使用。`role` 为 `user`、`agent` 或 `harness`（Avibe 投递的输入：其他 Agent 的任务说明、回调、Watch 或 Task）；`kind` 是消息类型，例如 Agent 的回复是 `result`；`number` 是消息编号（如 `product/50431`），无编号时为 `NULL`；`context_seq` 是输入或回复在 Session 上下文里的位置。 |
| `turns` | `session_id`、`turn_id`、`started_at`、`ended_at`、`outcome`、`input`、`reply` | 每个有记录的 Agent 回合一行：它收到的原文和最终回复。没有回合记录的更早历史在 `transcript` 里。 |
| `tool_results` | 与 `agent_events` 相同的列 | Session 上下文里的每个工具结果一行，`content_json` 是完整结果。请查这里，不要查 `agent_events`：部分较早的结果在那里只剩工具名、调用 ID 等少量字段。要看每次调用的名称、参数和状态，用 `tool_calls`。 |
| `_cache_rows` | 内部来源视图 | 把响应、attempt 和 fork-turn 行规范化；稳定的对外查询应使用 `cache_requests`。 |
| `request_uploads` | `request_id`、`session_id`、`turn_id`、`at`、`purpose`、`successful_wires` | Vibey 适配器已完成的 HTTP POST，包括没有会话的调用。展开 JSON 数组可按实际服务 Source 汇总请求体字节数；`NULL` 表示未知。仅含上传回执的记录不参与缓存统计。 |
| `cache_requests` | `request_id`、`session_id`、`turn_id`、`at`、`started_at`、`provider`、`protocol`、`model`、`purpose`、分类/事实、估值 | 每个 Vibey 请求的缓存事实和当前价目表估值。缺少 `cache` 对象的旧行会明确标为 `timestamp_inferred`；`valuation` 是 JSON，可能是下限或没有 USD 值。 |

两个函数用来处理长文本。`excerpt(text, 'term')` 返回 `text` 中第一个匹配 `term`
（不区分大小写）的位置前后约 300 个字符，第三个参数可以调整宽度；没有匹配时返回开头。
`text REGEXP 'pattern'` 按 Python 正则表达式匹配，例如 `'(?i)PR ?#?2868'`。超过
`--max-chars`（默认 2000）的文本值会被截断，以 `…[+N chars]` 结尾；响应会说明截断了
几个值，`--max-chars 0` 保留完整值。

`--format text` 把每一行输出为一条记录，适合阅读对话记录或消息正文这类长文本：先是
一行 `-[ RECORD n ]`，然后每列一行 `column: value`。值按存储原样输出，换行就是真实
换行；多行的值从列名的下一行开始，缩进两个空格；SQL `NULL` 输出为 `(null)`。每页 20
行，可用 `--limit` 调整（最多 100）。还有更多行时，有一行说明显示了第几到第几行，并以下一页
的命令结尾，命令保留 `--format text`。JSON 的 `message` 只说明显示了哪些行，下一页命令仍在
`pagination.next_command`。默认仍是 JSON；两种格式下的错误都是 stderr 上的 JSON 错误信封。

连接是只读的：写入、schema 变更、`ATTACH` 和事务都会被拒绝。schema PRAGMA
`table_list`、`table_info`、`table_xinfo`、`index_list`、`index_info` 和
`foreign_key_list` 可以作为语句执行，也可以作为 `pragma_*` 表值函数使用；其他
PRAGMA 一律拒绝。`no such table` 或 `no such column` 错误会带上 `hint`，给出最接近的
名称以及表清单，或所引用表的列。Task 和 Watch 都是 `run_definitions` 的行
（`definition_type` 为 `scheduled` 或 `watch`）。

### `vibe data cache`

汇总 Vibey 最近七天的缓存行为，也可以指定 UTC 时间范围。命令只读，要求具备读取
`agent_events` 所需的 Member 级诊断权限。

```bash
vibe data cache
vibe data cache --since 30d --until 2026-10-31T00:00:00Z
vibe data cache --session-id sesk8m4q2p7x --model claude-opus-5-5
```

默认时间范围按请求**开始**时间计算，可能读取全部历史。若要限制读取范围，改用响应或审计行的**创建**时间：

```bash
vibe data cache --creation-window --since 24h --lookback-hours 1
window_sql=$(vibe data cache --creation-window --since 24h --print-sql)
vibe data query --sql "SELECT temperature, count(*) AS requests FROM ($window_sql) GROUP BY temperature"
```

创建时间范围含 `--since`、不含 `--until`。长请求按写入时间归入窗口；空闲时间、温度和分类仍依据请求开始时的事实。旧记录与同一 Session、provider、model 在窗口结束前写入的上一条请求比较，默认额外向前查一小时。找不到上一条时分类为 `unknown`，`missed_prefix_tokens` 为 NULL。`--print-sql` 不读取数据库。只在外层过滤 `cache_requests.at`，即使加 `LIMIT`，也不能限制历史比较范围。

报告按服务路由汇总请求事实，包含空闲区间、active/passive/provider-miss/estimated-miss 分类、原因、
TTL 写入桶、按 tier 的提示词新鲜度，以及支持指定 lifetime 的 what-if 估算。费用使用
本地缓存的当前标准价目表（含本地别名或缺省倍率），不是历史供应商账单或订阅费用。
缺失 usage、未知 TTL、旧行时间推断、别名、缺省价格和无法观测的 fast 模式都会在 JSON
结果中明确标注；估值还会返回实际使用的 price key、各 token 费率倍率、明确列出或缺省的
费率来源，以及读折扣是否已知。what-if 保持主动变更和 provider miss 不恢复，只恢复 passive expiry，
并让所有已知写入按候选 lifetime 重新计费（Claude 的 tools/system 静态前缀保持 1 小时）。
TTL 未知或供应商未报告 aggregate 写入总量的请求从 what-if 排除，不会被重新分配 lifetime。

### `vibe data retention`

```bash
vibe data retention --json          # 查看追踪事件保留计划
vibe data retention --run           # 在线分批删除符合条件的追踪事件
# 确定需要让 Avibe 离线时，在另一个终端中执行：
vibe stop
vibe data retention --compact       # 同时用 VACUUM 回收磁盘空间
vibe start
```

`--compact` 隐含 `--run`。如果服务或 Web UI 正在运行或启动，命令会在保留清理
发生变更前拒绝执行，绝不会自动停止它们。整个操作期间都需要保持两者停止；数据库
重写、最终 checkpoint 和连接清理完成前，服务和 UI 的启动会被阻止。磁盘空间和
checkpoint 安全检查仍然有效，因此压缩可能被跳过或推迟。不加 `--compact` 时，
手动和自动保留清理都可以在线执行，不会运行 `VACUUM`。

### `vibe data archive restore` / `vibe data archive rehydrate-all`

仅限本机终端在离线状态下执行的归档历史恢复命令（操作 `archive.sqlite`）。
两条命令都要求先停止 Avibe，且不会在缺失目录时新建主目录或执行数据库迁移。

```bash
vibe stop
vibe data archive restore ~/.avibe/state/backups/daily/2027-01-03.archive.sqlite
# 或者把全部已归档旧对话迁回 vibe.sqlite：
vibe data archive rehydrate-all
vibe start
```

- `vibe data archive restore <source>` 接受备份中的 `archive.sqlite`、每日备份的
  `<日期>.archive.sqlite` 或包含 `archive.sqlite` 的备份目录。命令会对
  `vibe.sqlite` 中的全部有效指针做深度校验，先把原有的 `archive.sqlite` 移入
  `state/replaced-archive-<id>/` 完整留存，再仅替换 `archive.sqlite`——**不会改动
  `vibe.sqlite` 或设备状态**。加 `--json` 返回结构化结果（若旧备份中没有某些已永久
  删除的对话，会在 `uncleaned_purges` 中列出）。
- `vibe data archive rehydrate-all` 按各会话原有顺序把全部已归档旧对话迁回 `vibe.sqlite`，
  保留之后新增的消息，并将 `archive.sqlite` 原位留存。加 `--json` 查看按表统计行数。

### `vibe data skill-usage`

仅限实例所有者使用的本地维护命令，返回 JSON 诊断信息，不是 Skill 热度排名。
通过 `vibe data query` 读取这些统计也受相同的所有者权限限制。

```bash
vibe data skill-usage --json
vibe data skill-usage --clear --yes --json
```

第一条命令返回 `enabled`、原始事件及每日统计行数、保留窗口、首次记录标记和
`cleared_through`。关闭后应确认 `enabled` 为 `false`。清除命令必须同时提供
`--clear` 和 `--yes`，仅删除 Skill 统计，保留对话及其他事件类型，并返回删除
行数。清除水位会拒绝延迟到达的清除前记录。清除不会关闭统计：设置仍开启时，
后续活动可以立即产生新记录。

原始 Skill 事件的保留窗口为 90 天；每日统计保留含当天在内的 365 个 UTC 日期。
每日统计仍关联 Session，并不是匿名的全局汇总。控制器运行期间会在后台分批清理，
因此过期数据可能要等维护任务追上后才被删除。这些窗口不受 Skill 统计开关或
工具 trace 保留开关影响。归档 Session 不删除其统计；物理清除 Session 会删除
与它关联的 Skill 事件及每日统计。

清除与保留清理都是逻辑删除，不代表安全擦除或保证释放磁盘空间；旧数据可能
仍存在于 SQLite WAL、空闲页或备份中。恢复数据库备份也会恢复其中的历史统计
及清除水位，必要时应在恢复后再次清除。此功能不会扫描或回填历史对话。

### `vibe doctor`

运行配置诊断检查。

```bash
vibe doctor
vibe doctor --json
```

显式运行安全的一期修复：

```bash
vibe doctor repair --dry-run
vibe doctor repair home-migration --yes
vibe doctor repair duplicate-service-processes --yes
vibe doctor repair stale-install-runtime --yes
vibe doctor repair stable-launchers --yes
vibe doctor repair stale-restart-state --yes
vibe doctor repair askill --yes
vibe doctor repair avault --yes
vibe doctor repair git-runtime --yes
vibe doctor repair model-hub-engine --yes
vibe doctor repair show-runtime --yes
vibe doctor repair tmux --yes
```

**检查内容：**
- 配置文件有效性
- Slack token 配置
- Agent CLI 可用性（Claude Code、OpenCode、Codex）
- runtime home 迁移状态
- runtime 进程、安装来源和重启元数据状态
- 稳定 `vibe` 启动器是否选中了不同的已安装版本（失败时列出两边的路径和版本；`stable-launchers` 会把它们都指向最新版本；两个安装同为最后激活时不做任何改动）
- 正在运行的服务是否比最近一次激活的安装更旧（警告）
- 通过统一依赖诊断组检查 askill、avault、Git Runtime、Model Hub 引擎（CPA）、Show Runtime、tmux 和 Node.js（在受支持的 `x64`/`arm64` macOS、Windows 及 `glibc >= 2.28` Linux 平台上使用默认打包 Show 清单时，Avibe 仅在首次使用 Show Page 或显式运行 `vibe runtime prepare` 时将官方 Node.js 22.24.0 私有下载到 `runtime/node` 仅供 Show 使用，不修改 `PATH`，无需 `npm`，不支持 Ubuntu 18.04、CentOS 7 或 `musl`；压缩包与解压目录均附带 `LICENSE`，详见 [SHOW_PAGES.md](SHOW_PAGES.md#managed-nodejs-runtime) 与 [Node.js LICENSE](https://github.com/nodejs/node/blob/v22.24.0/LICENSE)）
- avault 一次性的 macOS 钥匙串授权（警告；Doctor 从不代为授权，见 `vibe vault key authorize`）
- `vibe doctor --deep` 还会在不下载正文的情况下探测缺失依赖的精确地址
- 托管下载会对临时 HTTP、DNS、超时和连接故障执行有界退避重试

### `vibe vault fetch`

通过 avault 发出带凭据的 HTTP 请求，不返回凭据本身：

```bash
vibe vault fetch --auth GITHUB_API.token --url https://api.github.com/user
```

CLI 是常驻 Avibe 服务的轻客户端，不打开 SQLite 连接。调用进程负责读取
`--data-file`、检查和写入 `--output`，并输出上游响应正文。非 2xx 响应仍输出
正文，但退出码为 1。现有域名策略、保护级批准、一次性授权和审计规则不变。

服务未启动或尚无 control endpoint 时，返回 `service_unavailable`；已有该 endpoint
但不支持 Vault fetch 的旧服务返回 `unsupported_operation`。两者均携带
`execution: not_executed`。需要明确启动或更新服务，不会离线回退或自动启动。
请求发出后响应丢失或格式错误时，结果为 `execution_unknown`，不能自动重试。
批准等待沿用现有 callback 仲裁；如果批准完成的响应在下一次 fetch 前丢失，
可能既不会自动执行 fetch，也不会再收到 callback。应检查请求和上游状态，
不要重新争用这一条 continuation。

Show 的 `api/*.ts` handler 可使用 `use-show-pages` Skill 介绍的 Node 服务端
适配器，避免每次请求都启动 CLI 进程。已有页面不会自动改写。

### `vibe vault sign`：Solana 批准等待与有效期

Solana 交易需要批准时（标准密钥的 `always_ask`、所选 HD 账户的 `always_ask`，
或受保护密钥），请在请求签名前用**持久 nonce**构建交易。近期区块哈希可能在用户
决定期间过期。未开启逐次确认的标准密钥仍可直接签名。

Agent 使用调用方的工具和经授权的资金创建、初始化并资助 nonce 账户；Avibe 不持有
SOL、不创建账户，也不广播交易。将账户中存储的 nonce 填入 `recent_blockhash`，
把精确的 System `AdvanceNonceAccount` 放在第 **0** 条指令，位于转账及计算预算
指令之前。所有必要签名者签署同一消息。首次创建账户本身也需要批准并及时提交：
安排用户及时批准，或使用用户预先配置的账户，不能关闭批准策略来绕过。
参见[已测试的构建示例与操作步骤（英文）](../skills/use-avibe-vault/references/solana-durable-nonce.md)。

```bash
vibe vault sign SOLANA_KEY --scheme ed25519 --message-hex "$MESSAGE_HEX"
# 受保护密钥：添加完全匹配的 --signing-context-json
# '{"kind":"solana-transaction-v1","messageHex":"<完整的 MESSAGE_HEX>"}'
# 标准 HD：用 --chain solana --account N 替代 --scheme。
```

`MESSAGE_HEX` 是完整的序列化消息，不是哈希或带签名的交易包。待批准的 Solana
请求对象带有英文 `solana_lifetime_hint`：
“If this message uses a recent blockhash, it may expire while awaiting approval.
Use a durable nonce for delayed submission.”
其含义是：“如果此消息使用近期区块哈希，可能会在等待批准期间过期。需要延后提交时，
请使用持久 nonce。”这是给所有待批准 Ed25519 签名请求的条件性建议（包括持久 nonce
和原始消息），并未解析交易，也不判断是否过期或有效。已结束的请求和其他签名方案
不带此字段。

等待现有回调，读取其签名结果并提交保存的原始字节；使用 `--no-callback` 时自行
读取 `vibe vault await REQUEST_ID`。误发的请求在仍待批准时可用
`vibe vault withdraw REQUEST_ID` 撤回（只限它所属的会话，也就是显示这张卡片的会话；卡片随之消失，之后的批准会被拒绝）。不要重跑待批准的 `sign`，也不要在旧批准下
刷新区块哈希。同一 nonce 账户的交易应串行处理，提交前重新检查 nonce 和授权地址。
广播结果不明时，先核对签名状态与 nonce 状态，再决定是否准备另一笔付款。执行失败
也可能消耗 nonce 和费用。消息字节改变后必须重新批准；持久 nonce 不延长 Avibe
请求的有效期，也不保证交易执行成功。

### `vibe vault key authorize`

授权 avault 一次，让它读取这台 Mac 钥匙串中的 Vault 密钥。

```bash
vibe vault key authorize
```

avault 0.1.8 起使用 Developer ID 签名。由更早的 avault 创建的 Vault 密钥，macOS 会先询问一次，
才允许新签名的 avault 读取。在此之前，每次使用 Vault 都会失败并返回 `avault_authorization_required`，
Vault 页面、「设置 → 依赖」和 `vibe doctor` 都会提示。你可以在 Vault 页面点击「授权 avault」，
或在 Mac 桌面的终端里运行这条命令。两种方式下，macOS 对话框都出现在运行 Avibe 的 Mac 上，而不是浏览器里：
输入那台 Mac 的登录密码，并选择「始终允许」。之后已签名的 avault 更新不会再询问。

- 拒绝或取消对话框后，约 2 分钟内不会再次显示。
- 通过 SSH 运行时无法显示对话框，请改用 Vault 页面。
- Agent 不会运行它：Vault 命令遇到这个错误时，会让 Agent 请你来授权。

### `vibe remote`

把这台电脑绑定到 avibe.bot 账号，并开启远程访问。

```bash
vibe remote login
```

在还没有绑定的电脑上，单独运行 `vibe remote` 效果相同；已经绑定时，它显示地址和隧道状态。在已经绑定的电脑上运行 `vibe remote login`，它会问要不要重新登录：答 `y`，这台电脑就重新登录，还是同一个 Avibe，它旧的登录凭证作废，手机和浏览器可能也要重新登录一次；直接按回车什么都不变。

在 Organization 的保守发布版本中，远程工作台仍可用于 Organization 管理，以及按权限
查看 Project、Session、消息和历史记录。Agent 对话与运行控制、Harness 定义修改与自主执行、
终端和文件操作仅允许可信本机调用；如需执行这些操作，请在运行 Avibe 的机器上打开。

**流程：**
- 命令给出一个链接。在任何设备上打开它，登录 avibe.bot（没有账号就注册），取一个名字。
- 回到终端，确认它显示的账号和地址。确认之前什么都不会绑定。
- 随后 Avibe 保存配置、启动隧道；Avibe 没有运行时一并启动，并显示你的地址。打开地址时，用同一个 avibe.bot 账号登录。

它问的是谁可以拥有这台电脑上的 Avibe，所以要在终端里手动运行（SSH 登录也可以）。命令的提示是英文。

Avibe 之外的 Agent，比如新服务器终端里的 Claude Code，改为先写明用户的账号。它要先问用户用哪个账号，这个账号会成为这个 Avibe 的所有者：

```bash
vibe remote login --account you@example.com
vibe remote login --wait
```

第一条命令给出链接后马上返回。只有这个账号能绑定这台电脑，别的账号确认了也不会绑定。第二条会一直等到用户确认或链接失效，再说明结果；`--cancel` 可以让链接作废。账号也可以写账号 ID。绑定之后，主聊天里会说明这台电脑现在属于谁、怎么撤销。Avibe 里面的 Agent 不能绑定这台电脑：请在「设备」里开启远程访问，或手动运行这条命令。

不需要复制配对密钥。如果 avibe.bot 已经给过你一个，用 `vibe remote pair <密钥>`。

常用后续命令：

```bash
vibe remote status
vibe remote start
vibe remote stop
```

这些子命令加 `--json` 时输出 JSON 信封。

要重新绑定一台电脑，请在那台电脑的终端里手动运行（SSH 登录也可以）：

```bash
vibe remote rebind
```

它会显示这台电脑绑定的是哪个 Avibe、绑定处于什么状态。继续绑定同一个 Avibe 要在浏览器里完成：用浏览器打开这台电脑本机地址上的 Avibe，进入「设备」页；命令会说明做法，包括没有浏览器的服务器如何用 SSH 端口转发。命令本身提供的是「作为一台新电脑重新绑定」：先列出会失去和会保留的东西，要求输入 `yes`，在 avibe.bot 上删除这台电脑的 Avibe（名字为拥有它的账号保留 30 天），然后给出一个链接，等你在 avibe.bot 上确认，再请你在终端里确认它显示的账号和地址。它不能由 Agent、定时任务、脚本或管道运行。`vibe remote status` 出现 `Binding:` 一行时，指的就是这条命令。命令的提示是英文。

打开了「新设备需要我确认」（「设置 › 设备」），手边又没有已确认的设备时，可以在运行 Avibe 的电脑上确认：有屏幕就打开 Avibe，点「是我」；没有屏幕，就在它的终端里手动运行（SSH 登录也可以）：

```bash
vibe remote allow
```

它逐台列出在等的设备，写明账号、时间和来自哪里，由你输入 `yes` 或 `no`。它不能由 Agent、定时任务、脚本或管道运行。`vibe remote status` 会说有几台在等。命令的提示是英文。

### `vibe screenshot`

截取本机桌面并保存为 PNG 文件。

```bash
vibe screenshot
vibe screenshot --output /tmp/screen.png
vibe screenshot --json
```

**行为：**
- 默认保存到 `~/.vibe_remote/screenshots/`
- 默认输出保存路径；加 `--json` 时输出 JSON 信封
- 只作为 CLI 层能力存在；不新增 IM 命令、bot 按钮，也不注入 Agent prompt

### `vibe session`

列出、查看、更新并操作 Agent 会话。`list` 与 `get` 是只读视图；`update` 修改标题、可见性或 scope。已归档会话视为软删除，任何情况下都不会被列出。

```bash
vibe session list                       # 未归档会话，默认每页 20 条，按最近活跃倒序
vibe session list --type slack          # 按平台过滤（avibe = Web/Workbench）
vibe session list --q "Release"         # 按标题子串过滤（不区分大小写），同时包含可读的伙伴话题
vibe session list --mine                # 在 Agent shell 内，与调用方交换过 Run 的会话
vibe session list --project "Release"  # 指定项目内的活跃会话与可读伙伴话题（按名称或 id）
vibe session list --page 2 --limit 50   # 第 2 页，每页 50 条（最多 100）
vibe session get                        # 在 Avibe Agent shell 内查看调用方 Session
vibe session get --session-id sesk8m4q2p7x                   # 其他会话的完整明细
vibe session update --title 'Release review'                 # 在 Avibe Agent shell 内
vibe session update --title 'Release review' --if-untitled   # 保留用户或 Agent 已设置的标题
vibe session update --title - <<'MSG_END'                     # 从 stdin 读取标题
Release review: `vibe stop` fix
MSG_END
vibe session update --session-id sesk8m4q2p7x --title ''     # 清空标题
vibe session update --session-id sesk8m4q2p7x --hidden       # 只在后台；--visible 恢复显示
vibe session queue list --session-id sesk8m4q2p7x            # 按 FIFO 顺序列出排队消息
vibe session queue remove msg_queued123 --session-id sesk8m4q2p7x
vibe session send-now --session-id sesk8m4q2p7x              # 提升精确的队头
vibe session condense                                        # Agent 把自己的对话压缩成记忆
```

`--mine` 与 `--project` 互斥，两者都可与 `--type` 或 `--q` 组合。`--q TITLE` 按标题子串过滤（不区分大小写）。带有 `--project` 或 `--q`（且未带 `--mine`）时，结果同时包含调用方按话题列表规则可读的活跃伙伴话题；`--mine` 保持不变。

除 `list` 外，每个命令都作用于一个 Session：`--session-id`，或在 Avibe Agent shell
内默认的调用方 Session（见 [语法](#语法)）。加上 `--if-untitled` 时，`update --title`
只在用户或 Agent 尚未设置标题时写入，自动生成的标题仍视为未命名；检查与写入在同一个事务内，
不会覆盖同时发生的重命名，`updated: false` 表示保留了原标题。`--type` 取平台 id：`avibe`（Web/Workbench）、`slack`、`discord`、`telegram`、`lark`、`wechat`。需要更高级的筛选——按 Agent、时间段、消息内容或跨表联查——请使用 `vibe data query`。

### `vibe runs`

列出和查看 Agent run 记录。

```bash
vibe runs list                         # 在 Avibe Agent shell 内查看调用方 Session 的 run
vibe runs list --global --definition-id <task-or-watch-id>   # 跨每次运行各自的 Session 查看全部触发
vibe runs show run_abc123
vibe runs show main/57                 # 用 `vibe send` 打印的地址查看这条消息的 Run
vibe runs show run_abc123 --brief      # 只看状态、时间、错误和回调字段
vibe runs show                         # 在 Avibe Agent shell 内查看调用方 Run
```

`vibe runs list` 遵循 [Session 归属的列表](#session-归属的列表) 的范围语法。
`vibe runs show` 在 Avibe 已注入 caller context 的 Agent run 内
可以省略 run id，并默认使用 `AVIBE_RUN_ID`。它把完整记录的每项事实输出一次：状态与
时间、`error`、回调字段、发给 Agent 的文本 `message`、回复 `result_text`，以及 Run
在哪里运行、从哪里来（Agent、Session、`source_kind`、`source_session_id`、
`parent_run_id`）。最终回复之外送达的回复文本（例如回合中途发出的消息）在
`other_outputs`；投递记账、turn 与进程 id，以及其他字段的副本都不输出。同一回合里还有
用户的消息时不输出回复：`result_withheld_reason` 为 `person_input`，尚不能确定时为
`unknown`，没有隐藏时为 `null`。`--brief` 只输出与 `vibe runs list` 相同的精简行，用于查看状态。

### `vibe model-requests`

查看 Vibey 因请求未成功而保留下来的模型请求：发送时的原始字节、结果，以及读到的原始响应。

```bash
vibe model-requests list                       # 最新的在前；--session-id、--state 缩小范围，--page、--limit 分页
vibe model-requests show mr_20261031T140102Z_0a1b2c3d4e5f
vibe model-requests export mr_20261031T140102Z_0a1b2c3d4e5f --to ~/private/requests
```

`list` 和 `show` 只输出元数据，不输出请求或响应正文。`export` 把一条请求的文件复制到新建的私有目录
`<dir>/<id>/`。这些文件可能包含提示词和工具输出。保留哪些内容、保留多久，以及为什么这是发给本机
Model Hub 的字节而不是 provider 收到的字节，见
[Model request artifacts](model-request-artifacts.md)。

### `vibe task`

创建、查看、更新、立即执行、暂停、恢复或删除定时任务。

```bash
vibe task add --session-id sesk8m4q2p7x --cron '0 * * * *' --message 'Share the hourly summary.'
vibe task add --cron '0 * * * *' --message-file - <<'MSG_END'   # 在 Avibe Agent shell 内
Share the hourly summary.
MSG_END
vibe task add --name nightly-sync --cron '0 3 * * *' --shell './scripts/sync.sh'   # 命令任务，不触发 Agent turn
vibe task list
vibe task update <task-id> --cron '*/30 * * * *'
vibe task run <task-id>
vibe task remove <task-id>
```

更完整的参数说明请直接看 `vibe task add --help` 和 `vibe task update --help`。其中重点包括：

- 用 `--session-id` 指定要延续的 Agent Session
- 用 `--create-session`、`--create-session-per-run`、`--same-scope` 和 `--scope-id` 控制 Session placement
- 用 `--cron` / `--at` 控制定时方式
- 以及 `--name`、`--timezone`、`--message-file` 等参数
- 用 `--shell` 或写在 `--` 之后的 argv 创建不触发 Agent turn 的定时命令任务，
  可搭配 `--on-failure agent`、按次执行的 `--timeout`
  （默认 21600 秒，`0` 表示不限制），以及指定命令执行目录的 `--cwd`

当 `vibe task add` 运行在 Avibe 已注入 caller context 的 Agent shell 内时，
可以省略 `--session-id`。Avibe 会把任务目标默认到 `AVIBE_SESSION_ID`
对应的调用方 Session；输出的 definition 中的 `session_id` 就是解析后的目标。
显式 `--session-id` 和 session creation 参数仍然优先。要投递到还没有 Session 的
IM 频道或话题，请用 `--create-session`（或 `--create-session-per-run`）配合
`--scope-id` 创建。

新建周期命令不需要传失败处理参数。第一次失败只记入运行历史；同一错误连续出现第二次，Avibe 会交给创建任务的会话，也可以用 `--session-id` 指定维护会话。没有维护会话或交接失败时，改发失败通知。之后同错不重复报告；运行成功后清除记录，换一种错误则重新计数。一次性命令失败立即通知。

Agent 定时任务错过时间超过五分钟（Avibe 停着、电脑睡眠或触发丢失），会在 Avibe 恢复后补跑一次；错过多少次都只补一次，并告诉 Agent 原定时间和错过的次数。停得久了，补跑会分批开始。命令超过五分钟不补跑：周期命令每次中断记一次失败，按失败处理设置报告；一次性命令记为失败并发通知。Watch 不受影响。

`--on-failure agent` 每次失败都启动 Agent。失败不再能悄悄过去：`--on-failure none` 已去掉；仍这样写，或旧版本存成 `none` 的任务，都按默认处理。

`vibe task update` 可以修改命令任务的
`--shell`、argv、`--timeout` 或 `--cwd`，但在 message 形态与 command 形态之间切换、
或修改 `--on-failure`，都会被拒绝——请删除任务后重新创建。

`--cwd` 指定命令的执行目录。它是否还会影响 Session，取决于该定义是否要「创建」
Session：

- 绑定到已存在的 Session（`--session-id`，或调用方 Session 默认值），或已经预留过
  可复用 Session 时：该参数只作用于命令。升级 Session 保留自己的工作目录——这正是
  引入该参数要解决的场景：命令任务绑定 Session 是为了让 `--on-failure agent`
  有地方落地，而不是为了指定命令在哪里执行。
- 需要创建 Session 时（`--create-session`、`--create-session-per-run`）：该参数
  同时决定这个 Session 的目录，也就是升级 turn 会和命令跑在同一个目录。如果希望
  Session 继承目录，请改用 `--same-scope` / `--scope-id` 指定 scope 并省略 `--cwd`。

不传该参数时，采用默认失败策略且绑定已有维护会话的周期命令保留创建时的目录。显式选 `agent` 并绑定已有会话的命令会跟随该会话的目录（该目录在触发时实时
读取，因此在那个会话里执行 `/setcwd` 会让任务换个地方运行），其他命令则记录你执行
`vibe task add` 时所在的目录。对 message 任务，`--cwd` 仍然用于放置它创建的
Session，且在目标 Session 已存在时仍然会被拒绝。

读取工作目录卡住（例如 macOS 正在等待文件夹权限确认）、读取被中断（`EINTR`）或所在磁盘已知断开时，新触发的任务会等待，待目录恢复可读后自动继续。如果持续 10 秒仍未恢复，Avibe 会向 Owner 发送一次提醒；恢复后不再发送推送。目录已被永久删除或拒绝访问时仍按原有失败处理，不发送目录提醒。

### `vibe send`

向本机 Avibe 中已存在的伙伴（Bot）或 Session 发送一条带编号的消息。正文从标准输入读取
（建议使用带单引号的 heredoc `<<'MSG_END'`），或通过 `--text-file FILE` 读取（`-` 表示标准输入）。
地址后面不能再跟任何参数。

此命令需要正在运行的服务，见[由服务执行的变更](#由服务执行的变更)。新建或 fork Session
请使用 `vibe agent run`。

```bash
vibe send product <<'MSG_END'
The build is done.
MSG_END
vibe send product/50414 --when next <<'MSG_END'
Merged and verified.
MSG_END
vibe send product --when later <<'MSG_END'
Notes for your next check-in.
MSG_END
vibe send sesr3l8q5w2n7 --ask --text-file brief.md
vibe send --withdraw product/50415
vibe send --edit topk7m2x9qf4c/50441 <<'MSG_END'
The second draft is ready.
MSG_END
vibe send product --todo '选 A 还是 B' <<'MSG_END'
A 便宜，B 明天就能到。选哪个？
MSG_END
vibe send --done product/50414 <<'MSG_END'
你选了 A。
MSG_END
```

- `ADDRESS` 可以是伙伴的 handle（`product`）、Session id（`sesr3l8q5w2n7`），或
  `ADDRESS/NUMBER`（`product/50414`）以回复该地址发给当前 Session 的那条消息。已存在的
  Session id 优先于同名伙伴 handle。对于已开启邮箱的伙伴，`qa@harbor`（或
  `qa@harbor/50433` 回复该信件）可向别的 Avibe 上的伙伴寄出加密信件；寄信不使用非 `now`
  的 `--when` 与 `--ask`。
- `--when now`（默认）加入正在进行的 Turn 或立即启动新 Turn；`--when next` 把消息排在当前
  Turn 之后；`--when later` 暂存消息最多 30 天，直到对方读取收件箱，不唤醒对方（需要在
  Agent Session 内运行；对方正在等你回复或所回复的消息尚未读取时会被拒绝）。
- `--ask` 表示你要一个回答。对方的输入里会写明 `write back when done`；它闲了半小时还没回答，会
  提醒你一次（见 `vibe agent run`）。不加就什么都不欠，也不会特别说明。不能和 `--when later`
  一起用：那样的消息一直没人读，没回答也没法提醒你。`--no-reply` 说的是本来就
  这样的事，仍可使用；只有不在任何 Session 里的脚本还用它说明自己不等最后的回复。
- 成功时标准输出打印 `Sent as product/50415.`（`--when later` 为
  `Kept for product as 50415, until it reads its inbox.`，回复某条消息时带
  `, answering 50414`）。如果当前 Session 发给该接收方的更早消息仍在等待，还会另起一行列出最新的
  5 条（非今日消息带日期，超出时附 `and N older`）并提示 `vibe send --withdraw ADDRESS/NUMBER`。
  拒绝（`Not sent: ...`）与结果不明确（`Not certain: ...`，退出码 1；在 Session 内运行时会提示
  重发前用 `vibe outbox --all` 确认）在标准错误打印一行。
- 接收方看到的抬头为 `[Harness: message from product/50414]`、
  `[Harness: message from sesr3l8q5w2n7/50414]`、
  `[Harness: message from product/50414, answers your 50412]` 或
  `[Harness: message 50414 from the CLI]`；同一 Turn 合并多条消息时，各抬头以 `; ` 分隔。

- 伙伴也用这条命令对用户说话：在主对话（`product`）或自己的某个[话题](#vibe-topic)里。
  这时 `ADDRESS/NUMBER` 表示引用那条消息。Watch 或 Task 自带的命令不会对用户说话：它用 handle
  或 id 发给所属 Session 的内容会唤醒那个 Session。
- 伙伴也用它在绑定给自己的聊天软件房间里说话：Slack、Discord、Telegram、飞书或微信的群、话题串或私聊。地址写在来自那里的输入
  第一行，`[Topic discord::channel::840512723741966396/50433, IM discord channel="tea" sender="Alex"<7> role=member, not your user, ...]`，
  带着那条消息的编号。编号属于它的房间：配上另一个房间的地址，什么都不发。Telegram 会引用那条消息，Slack 和飞书在它的话题串里
  回答。文件和图片（`[名称](file:///路径)`、`![名称](file:///路径)`）跟在文字后面发出，软件有图片方式的就按图片发；大小上限以各软件
  自己的为准。软件不收的会连同原因一起点名；软件没有明确答复时，不会再发第二遍。每发一部分之前都会重新检查绑定。发到那里的内容
  不能从这里修改或撤回。
- 用户已经结束的话题先不收：命令打印是谁在什么时候结束的，什么都不发。用户问过的事，回答仍然属于那个话题：
  加 `--reopen` 再发一次，话题带着回答回到用户的列表里，显示为未读。
- `--edit ADDRESS/NUMBER` 用标准输入里的文字就地替换伙伴对用户说的最新一条消息，编号不变，不通知
  任何人。用户在它下面写了新消息之后就不能再改；带文件、图片或卡片的消息不能改。发给伙伴或 Session
  的消息不能改。改掉的旧内容仍能从消息下面的「改过」里看到，要去掉就用 `--withdraw`。
- `--todo LINE` 把这条消息放进用户的待办，直到事情办完；`LINE` 用一行说清用户要做什么，最多 200 个字符。用在
  用户让伙伴记下的事，和只有用户能做、能定，而伙伴没有它就走不下去的事上；已经有卡片在等用户的，不再放一条。带按钮的
  消息本身不算待办，通报一律不算。`--urgent` 表示今天不办会出问题，`--no-rush` 表示放一周也没关系。只有伙伴自己在
  页面上的对话里的消息能进待办。写成 `ADDRESS/NUMBER`，而这个编号是伙伴自己一条还没划掉的待办时，新的一条顶替旧的。
- `--done ADDRESS/NUMBER` 把一条待办划掉，理由从标准输入给，用户能看到。用户回答了并不会自动划掉。用户自己放进待办的，
  编号是 `ADDRESS/NUMBER-1`、`-2`，依次往后：伙伴可以划掉，也可以用 `--edit ADDRESS/NUMBER-1 --todo LINE`
  给它一行更清楚的话，消息本身不变。`vibe topic` 列出还没划掉的。
- `--withdraw ADDRESS/NUMBER` 撤回一条消息：在话题里是伙伴自己的最新一条，条件同上；在别处是对方
  尚未收到的一条，并清除其正文。重复撤回会提示已经撤回，无法撤回时会区分对方已收到、正在投递中或投递结果
  不明确三种情况。信件只能在离开本机 Avibe 前撤回。

### `vibe topic`

伙伴与用户的话题：有标题、有各自消息的房间。需要正在运行的服务。伙伴可以新建和修改自己的
话题，也可以阅读用户的其他伙伴的话题。为只能查看这台 Avibe 的人运行的 Turn 会被拒绝。

```bash
vibe topic
vibe topic --archived
vibe topic --bot research
vibe topic read topk7m2x9qf4c
vibe topic read topk7m2x9qf4c/50433
vibe topic new --title 'Voice cards' <<'MSG_END'
The first two drafts are ready.
MSG_END
vibe topic title topk7m2x9qf4c 'Voice cards'
vibe topic title topk7m2x9qf4c 'Voice cards' --if-untitled
vibe topic move topk7m2x9qf4c --project avibe
vibe topic move topk7m2x9qf4c --no-project
vibe topic end topk7m2x9qf4c <<'MSG_END'
两份草稿都合并了。
MSG_END
vibe topic restore topk7m2x9qf4c
```

- `vibe topic` 列出主话题和最近的 30 个其他话题（`--all` 显示更多）：地址、标题、项目、谁在什么时候
  说了最后一句，以及伙伴有几条消息用户还没看到。用户起的标题会标出来。
- `read` 按时间顺序打印最后 20 条消息（或到 `NUMBER` 为止的消息）及其编号，最多 16 KB；最后一行给出
  阅读更早消息的命令。它不会把任何消息标为已读。写伙伴的 handle 就是阅读它的主话题。
- `new` 用第一句话打开一个话题。这句话算未读，并像普通消息一样通知用户；伙伴的主对话里会有一行通往这个
  话题。如果这句话被拒绝，话题也不会打开。不带 `--project` 时话题不在任何项目里，只有管理这台 Avibe 的人能看到；放进
  其他人能阅读的项目，他们也能读到这个话题，回答里会说明。
- `title` 给伙伴自己的话题起名。加上 `--if-untitled` 时，只在用户和伙伴都尚未起名时写入；
  否则报告未修改并显示保留的原标题。
- `end` 问用户这个话题能不能结束：用户在话题里或待办里按按钮决定，并看到从标准输入给的那一句理由。只有用户能结束话题。
  话题里还有没划掉的待办时不能问；用户选了「还要聊」之后，要等用户在那里又写了新的话才能再问。第二次问会顶替第一次。
  两个按钮都不会让伙伴开工，伙伴在用户下一次说话时读到结果。以前用来结束话题的 `archive` 现在只提示这条新命令，什么都不做。
- 结束的话题离开列表，消息都保留；`restore` 把它放回来。伙伴往已结束的话题里写消息，或在消息里链接到它时，
  命令会说明是谁在什么时候结束的。
- 消息里的 `#<topk7m2x9qf4c>` 会显示为通往这个话题的链接。
- 伙伴请求密钥、审批或浏览器标签页时，卡片出现在用户在当前 Turn 里最后对它说话的地方；用户没有说话时在主聊天。
  在 `vibe vault` 命令或 `vibe device tab request` 上加 `--topic ADDRESS` 可指定它的另一个话题。命令的回答会说明卡片在哪里。

### `vibe inbox`

查看或读取发给当前 Agent Session 的消息。需在 Session 内运行，且需要正在运行的服务。

```bash
vibe inbox
vibe inbox --all
vibe inbox product --q 'build'
vibe inbox read
vibe inbox read 50414
vibe inbox read product/50414
```

- 默认 `vibe inbox [ADDRESS]` 按发送方列出未读计数（谁发来、几条、最早时间），从不显示未读正文。
  存在未读消息时，每个新 Turn 开头会附一行计数提示（`[2 unread that can wait: product 1,
  sesr3l8q5w2n7 1. \`vibe inbox read\` prints them.]`）。
- `--all` 列出最近 30 天的消息（`unread` 行不显示正文；`read` 和 `answered` 行显示首行，最多
  80 个字符）。
- `--q WORDS` 在最近 30 天内已读过的消息中查找包含任意词的消息（不加 `--all` 也会搜索）；未读消息
  不会被搜索，如有未读，会额外提示跳过了几条。
- 所有列表最多显示最新的 50 行；如有更早记录未显示，末行会提示未显示的条数（`N older ones not
  shown. Add an ADDRESS or --q to narrow it.`）。对于有邮箱的伙伴，信件另有自己的上限：最新的
  50 封；被拉黑的联系人的信最先略去。
- `vibe inbox read [ADDRESS]` 读取未读消息（或按 `NUMBER` / `ADDRESS/NUMBER` 重读指定消息）并
  输出全文（正文中以 Avibe 自身抬头格式开头的行会在行首加 `> `，其余行原样保留）。回复消息的
  抬头包含 `, answers your NUMBER`，带 `--ask` 的消息包含 `, write back when done`；已过
  保留期的旧消息正文被清除时提示 `The text of NUMBER is no longer kept.`。`read` 始终是
  子命令；名为 `read` 的伙伴使用其 Session id（`ses_read`）。对于有信件的伙伴，收到的信件会
  并入同一列表（被拉黑联系人的未读信件标为 `blocked`，支持 `*@harbor` 过滤），并在
  `vibe inbox read` 中带来源说明逐行引用输出。

### `vibe outbox`

查看当前 Agent Session 发出的消息。需在 Session 内运行，且需要正在运行的服务。

```bash
vibe outbox
vibe outbox --all
vibe outbox product --q 'report'
```

- 默认 `vibe outbox [ADDRESS]` 显示等待中的消息和还在路上的信，以及最近 7 天内投递失败（`not delivered`）
  和结果不明确（`not certain`）的消息。`--all` 列出最近 30 天的全部已发消息（状态包括
  `waiting`、`on its way`、`delivered`、`answered`、`withdrawn`、`not delivered`、`not certain`）；
  `--q WORDS` 在最近 30 天发出的消息中查找包含任意词的消息，不加 `--all` 同样生效。所有列表最多
  显示最新 50 行，超出时在末行提示未显示的条数。
- 撤回消息请用 [`vibe send --withdraw`](#vibe-send)。对于有信件的伙伴，发出的信件也在同一列表中
  （`not delivered` 与 `not certain` 下方会缩进显示原因）。信还没离开时是 `waiting`；到了 avibe.bot、
  对方的 Avibe 还没收到时是 `on its way`。

### `vibe agent run`

在新建或 fork 的 Session 里让一个 Agent 做一件事。命令立即返回，并且不会创建持久化任务定义。
给伙伴或已有 Session 发消息请用 [`vibe send`](#vibe-send)。

此命令需要正在运行的服务，见[由服务执行的变更](#由服务执行的变更)。

```bash
vibe agent run --agent release-reviewer --title 'Deploy review' --message-file - <<'MSG_END'
Review the latest deployment result.
MSG_END
vibe agent run --agent release-reviewer --message 'Review the deployment result and report the findings here.'
vibe agent run --fork-session sesk8m4q2p7x --title 'Alternate fix' --message-file - <<'MSG_END'
Explore this alternate fix from the current context.
MSG_END
vibe agent run --scope-id slack::channel::C999 --visible --agent release-reviewer --message 'Post the deployment summary.'
vibe agent run --close-after --agent release-reviewer --message 'Run a disposable batch review.'
```

没有 fork 参数时，这次运行会为 `--agent` 新建一个后台 Session；`--same-scope` 或
`--scope-id` 决定它的位置，`--visible` 让它面向用户。`--title` 给新建或 fork 的 Session
命名，效果与 Agent 运行 `vibe session update --title` 相同，用户之后改名仍然优先。对同时是
伙伴的 Agent，`--agent` 新建该 Agent 的一个 Session，而不是给伙伴发消息。

当一个新 Agent Session 需要从现有 Session 的 native backend 上下文分叉，而不是空白开始时，
使用 `--fork-session <session-id>`。新 Session 会保持源 Session 的 backend。
只有 backend 不变时，才可以通过 `--agent`、`--model`、`--reasoning-effort`
覆盖 fork 后 Session 的 Agent、模型或推理强度；跨 backend fork 会被拒绝。

`--model` 和 `--reasoning-effort` 可以为这次运行创建的任何新 Session（空白新
Session 或 fork）设置模型，该 Session 之后的轮次会沿用它。
已有 Session 的模型在 Web UI 的 Session 模型选择器中修改。新 Session 实际运行的组合（覆盖值加上它原本沿用的默认值）会按 Agent
的模型目录检查：Vibey 的 Model Hub 菜单不提供的模型或推理强度，或菜单无法加载时，
会被拒绝；claude 和 codex 的未知值只给出警告，因为它们内置的目录可能落后于新版本。
`vibe agent models <agent>` 会列出可用的值。

命令输出一个 `run` 对象：它的 `id`、`number`（消息编号）、`status`、`run_type`、`agent_name`，以及解析出的
`session_id`、`scope_id` 和 `visibility`。如果当前 Session 发给该接收方的
更早消息仍在等待，还会包含 `waiting`（每项含 `number` 与 `at`）。

结果是一条消息：新 Session 的输入会告诉它，做完了、需要决定、或者有问题改变了计划时，用
`vibe send` 写给发送方。它的最后回复不会被带回；任何 Run 的已存储结果都可以用
`vibe runs show` 读取。没能启动、失败、取消或中断的 Run 会立即通知调用方 Session。

欠着你一个回答、半小时里又什么都没再做的 Session，会向你点名一次：

```text
[Harness: product is idle, your 50412 "Build the page…" has no answer, 2026-12-28 00:40 UTC+08:00]
```

「欠着」是指：你用 `vibe agent run` 请来了它，或者用 `--ask` 写给它，它已经收下，之后没有给你写过任何话。
半小时从它第一次闲下来算起，Avibe 重启后重新算。只要它还有轮次、排队的输入、用户还没给的批准，它自己的消息还在等别人回答，或者有收下你的消息之后
才建的后台工作、Watch 或一次性 Task，就不算闲着。周期性的 Task 和更早的 Watch 不算。三个或更多 Session
围成一圈、只在等下一个时，每一个都算闲着。

下面这些是旧写法：

- `--bot` 和 `--session-id`，带不带 `--queue`、`--no-reply` 都一样：现在是 `vibe send`
  （`--queue` 对应 `--when next`）。到 3.3.1 为止话仍然会送到，走的是同一条路；标准错误里会
  写出现在该用的命令，收到的一方也会看到这是用旧命令发来的。从 3.3.2 起会被拒绝。
- `--sync` 和 `--wait-timeout`：什么都没发出之前就拒绝，输出现在该用的命令，退出码为 2，
  因为回答会以消息的形式送来。
- `--callback`、`--callback-session-id` 和 `--no-callback`，以及新 Session 上的 `--queue`、
  `--no-reply`：已经不起作用，标准错误里会有一行说明。`vibe vault` 的 `--no-callback` 是
  另一个参数，保持不变。

如果希望 Run 结束后释放新 Session 的 Agent runtime，同时保留 Session、transcript 和 Run
记录，可以使用 `--close-after`。

### `vibe project`

列出、查看、创建和更新本地项目（Project）。

```bash
vibe project list
vibe project show avibe
vibe project create avibe --path ~/Projects/avibe --description 'Local-first Agent OS'
vibe project update avibe --description 'Updated description'
```

- `list` 分页列出活跃项目（`--page`、`--limit`）。
- `show` 按名称或 id 显示一个项目，并在 `recent_sessions` 中附带最近最多 10 条活跃会话与可读伙伴话题。
- `create` 注册已有目录（`--path`）或新建 `~/Projects/<name>`。
- `update` 修改 `--name`、`--path` 或 `--description`（传空字符串可清除描述）。

### `vibe bot`

管理伙伴（Bot）：有一个永久 Session 和自己目录的固定成员。伙伴是一个已启用的 Vibey
Agent，它的角色就是这个 Agent 的描述。谁管理这台 Avibe，谁就能管理它的伙伴。

```bash
vibe bot list
vibe bot show main
vibe bot create --name 'Chief Security Officer' --handle cso --role 'Reviews security risks.'
vibe bot set reviewer --name 'Reviewer'
vibe bot update cso --name 'Security' --emoji '🛡️' --hue 210
vibe bot remove cso
```

- `list` 按 Web 上的顺序列出所有伙伴：主伙伴在最前，然后是你最近发过消息的伙伴，越近越靠前，
  从没发过消息的按创建顺序排在最后；`show` 按代号显示一个伙伴。
- `create` 新建一个以代号（handle）命名的 Vibey Agent，并把它设为伙伴。`--handle` 是小写
  ASCII，2 到 24 个字母、数字或连字符，以字母开头、不以连字符结尾；`main`、`memory`、`ops` 已保留。
  不传 `--handle` 时，代号由名字生成：ASCII 名字会被规范化，其他名字会被转写，
  被占用时加 `-2`。不传 `--model` 时，伙伴沿用主伙伴的模型和推理强度。
- `set` 把一个已启用的现有 Vibey Agent 设为伙伴。它的代号就是 Agent 名称；
  以前当过伙伴的 Agent 会拿回原来的代号、Session 和目录。内置的 `vibey` Agent
  和默认 Agent 不能设为伙伴；伙伴的 Agent 也不能设为默认 Agent。
- `update` 修改显示名称、emoji 头像（`--emoji` 配合 `--hue`，或 `--clear-avatar`），或语音硬件
  念它的回答时用的声音（`--voice`；可选的声音见帮助，`default` 回到默认）。
  角色、模型或指令用 `vibe agent update` 修改。
- `remove` 移出伙伴，保留 Agent、Session 和目录。主伙伴不能移出。

除主伙伴外，最多 8 位伙伴。已有 8 位时，`create` 和 `set` 会以 `bot_limit_reached`
拒绝；用 `remove` 移出一位即可空出位置（它的对话和记忆都会保留，重新设为伙伴后接上）。
已经超过 8 位的安装会保留所有伙伴，只是要等少于 8 位后才能再添加。

伙伴创建后代号不再改变：它的 Session 是 `ses_<handle>`，目录是
`~/.avibe/bots/<handle>/`。主伙伴的 Session 是 `ses_main`。Agent 作为伙伴期间保持
启用，不能改名或删除。目录一开始是一个空的 Git 仓库；Avibe 在伙伴 Session 的每个
Turn 之前（他人的修改）和之后（伙伴自己的修改）自动提交，从不压缩历史。

每个命令输出一个 `bot` 对象，包含 `handle`、`display_name`、`avatar`、`role`、
`agent_name`、`session_id`、`builtin`、`hide_details`、`voice`、`created_at`、`last_user_message_at`（你最近
一次给它发消息的时间，没有则为 `null`）和 `directory`（`list` 输出 `bots`，`remove`
输出 `bot_removed`）。

### `vibe watch`

创建、查看、更新、暂停、恢复或删除一个被管理的后台 watch。watch 会运行一个
waiter 命令（例如构建脚本或状态轮询）。当命令进入可报告状态时，Avibe
会把消息和 waiter stdout 组合起来，并通过选定 Session 创建一次跟进
Agent Run。

```bash
vibe watch add \
  --session-id sesk8m4q2p7x \
  --message-file - \
  -- ./scripts/run_tests.sh <<'MSG_END'
Test run finished. Summarize the failures and propose next steps.
MSG_END

vibe watch add \
  --message 'Test run finished. Summarize the failures.' \
  -- ./scripts/run_tests.sh     # 在 Avibe Agent shell 内

# 也可以通过 --shell 传入一整段 shell 命令
vibe watch add \
  --session-id sesk8m4q2p7x \
  --message 'Build done. Summarize.' \
  --shell 'make build && ./scripts/post_build.sh'

vibe watch list
vibe watch show <watch-id>
vibe watch update <watch-id> --name 'Watch deployment' --timeout 1200
vibe watch pause <watch-id>
vibe watch resume <watch-id>
vibe watch remove <watch-id>
```

`vibe task list` 和 `vibe watch list` 默认读取调用方 Session（见
[Session 归属的列表](#session-归属的列表)），每页返回 20 条定义；还有下一页时，
响应会包含 `pagination.next_command`。已启用的定义排在前面，每组内按最近活动时间倒序。
`--q <text>` 搜索与 Workbench 搜索相同的文本字段（id、名称、Agent、Session、message
和命令），并会带进 `next_command`。默认隐藏成功结束的一次性定义；使用
`--include-finished` 分页查看历史。列表输出始终有上限，不提供无分页的 `--all` 模式。
task 和 watch 命令用 `definition` 表示单条记录、用 `definitions` 表示列表，
不会再通过命令专属别名重复输出同一份记录。

list 和 show 与 Workbench 读取同一份 Harness 投影：`lifecycle_state` 就是 lifecycle；
已结束的定义带 `lifecycle_detail` 和 `lifecycle_finished_at`，仍在进行的定义带
`next_run_at`、`waiting_since` 或 `running_since`。列表行用 `message_preview` 或
`command_preview` 标识未命名的定义，并携带 `last_error` 和非零的 `last_exit_code`。
列表行和 `show` 只有当结论不是 `healthy` 时才输出 `health`（watch 还有
`processing_health`），失败计数只在非零时输出。
只有已启用 watch 的已观测 waiter 退出时，watch 行才会附带 `process_alive: false`；
`vibe watch show` 输出观测到的 `process_alive` 和 `runtime`，从未观测到 waiter 时两者都省略。
task 和 watch 的 add、update、pause、resume 输出与 `show` 相同的 `definition`，
有警告时再附带 `warnings`。

`vibe task show` 和 `vibe watch show` 也能读取已删除的 definition：返回同一份投影，
其中 `lifecycle_state: "removed"`，并带有 `removed_at`。列表从不包含已删除的
definition。对已删除的 definition 执行 `pause`、`resume`、`update`、`run` 或
`remove` 会以 `task_removed` / `watch_removed` 失败，`details.removed_at` 给出删除
时间；`task_not_found` / `watch_not_found` 表示该 id 从未存在。

waiter 命令放在 `--` 后面；或者通过 `--shell` 传入一整段 shell 字符串。
完整参数请看 `vibe watch add --help`，包括 `--timeout`、`--lifetime-timeout`、
`--forever`、`--retry-exit-code`、`--retry-delay`、`--name` 和 session creation 参数。
watch 与 `vibe task` 共用 `--session-id`、`--create-session`、
`--create-session-per-run`、`--same-scope` 和 `--scope-id` 语义；`vibe agent run`
在没有 `--session-id` 也没有 fork 时总会新建 Session。需要可管理、可暂停、可查看的
后台等待任务时，优先使用 `vibe watch`，不要随手起 `nohup`。
`--timeout` 默认是 21600 秒；显式传入 `--timeout 0` 会关闭单次 cycle 的
超时限制，任何正数值都会原样持久化。waiter 以 `--retry-exit-code` 中的退出码退出
表示“仍在等待”：watch 把它记录为 `last_exit_code`，`last_error` 只留给真正的失败。

读取工作目录卡住、读取被中断（`EINTR`）或所在磁盘已知断开时，新的 watch 周期会等待，待目录恢复可读后自动继续；与该状态同时发生的退出码 `126` 或 `EINTR` 不计为失败。如果持续 10 秒仍未恢复，Avibe 会向 Owner 发送一次提醒；恢复后不再发送推送。目录已被永久删除或拒绝访问时仍按原有失败处理，不发送目录提醒。

### `vibe version`

显示已安装的版本。

```bash
vibe version
vibe version --json
```

### `vibe check-update`

检查是否有新版本可用。

```bash
vibe check-update
vibe check-update --json
```

### `vibe upgrade`

升级到最新版本。

```bash
vibe upgrade
```

如果 Avibe 已在运行，该命令会安排一次受控重启，让服务和 Web UI 切换到升级后的代码。
如果 Avibe 原本是停止状态，则保持停止，下次启动时使用新版本。

激活新版本时，所有已经选中 Avibe 安装的稳定 `vibe` 启动器会一起切换到新版本，
因此任何 `PATH` 查找都不会留在旧版本上。指向其他位置的启动器永远不会被修改。
参见 [Upgrading](UPGRADING.md#stable-launchers)。

当 Avibe 运行在 uv 管理的 CPython 上时，升级会先用
`uv python install --upgrade --no-bin` 把这个 Python 小版本更新到最新补丁版本，
让 CPython 和 OpenSSL 的安全修复随 Avibe 版本一起到达。它不会改变小版本，也不会在
`PATH` 中添加 `python3.x` 命令。与 `uv python upgrade` 相同，其他跟随该小版本托管
Python 的 uv 环境也会一起使用新补丁。uv 只知道在它自身版本发布之前的补丁；uv 低于
0.9.10、离线或下载失败时，升级会继续使用已安装的补丁，并在日志中说明原因。运行
`uv self update` 即可获得更新的补丁。

## 服务生命周期

### 理解「重启」与「停止」的区别

Avibe 管理两类进程：

| 进程 | 说明 |
|------|------|
| **主服务** | 处理各聊天平台通信，并将消息路由到 Agent |
| **OpenCode 服务器** | OpenCode Agent 的后端服务（如已启用） |

命令的关键区别：

| 命令 | 主服务 | OpenCode 服务器 |
|------|--------|-----------------|
| `vibe` | 启动/复用 | 保留 |
| `vibe start` | 启动/复用 | 保留 |
| `vibe restart` | 重启 | **终止** |
| `vibe stop` | 停止 | **终止** |

### 为什么这很重要

当你运行 `vibe restart` 时：
- 主服务会被干净地重启
- UI 也会一起重启
- OpenCode 服务器会在重启过程中被终止

当你运行 `vibe stop` 时：
- **一切都会干净地停止**
- OpenCode 服务器被终止
- 更新 OpenCode 或其配置前使用此命令

## 常见场景

### 日常重启

如果是 Agent 在当前会话里触发重启，默认优先用延迟参数，用户体验更好：

```bash
vibe restart --delay-seconds 60
```

如果就是要立刻重启 Avibe：

```bash
vibe restart
```

### 更新 OpenCode 配置

修改 `~/.config/opencode/opencode.json` 后：

```bash
vibe restart --delay-seconds 60
```

### 更新 OpenCode 程序

安装新版本 OpenCode 后：

```bash
vibe restart --delay-seconds 60
```

Avibe 同时支持 OpenCode 1.x 与 OpenCode 2.x 原生 HTTP 协议，并按每次启动的二进制版本自动选择协议：

- **从 1.x 升级到 2.x**：OpenCode 2.x 会原生迁移 1.x 会话历史；Avibe 会等待迁移完成，并在同一 Session ID 下继续对话。
- **从 2.x 降级回 1.x**：OpenCode 1.x 无法读取 2.x 新表中写入的消息。Avibe 会检测连续性不匹配并拒绝在旧历史基础上继续写入；请切回 OpenCode 2.x 打开该会话，或新建会话。
- **OpenCode 2.x 上的 Model Hub**：Avibe 通过按代隔离的托管 V2 插件强制回环网关路由并拦截 WebSocket 绕过，不改写用户的 `opencode.json`。若用户配置中的 `enabled_providers` / `disabled_providers` 显式拒绝 Avibe Hub Provider，将按 OpenCode 2.x 多层策略以 fail-closed 方式拒绝。

### 更新 Avibe

```bash
vibe upgrade
# 然后重启：
vibe restart --delay-seconds 60
```

### 故障排查

如果遇到卡住的情况：

```bash
# 检查状态
vibe status

# 运行诊断
vibe doctor

# 如果是 Agent 触发，优先延迟重启
vibe restart --delay-seconds 60
```

## Web UI 控制

Web UI (`http://127.0.0.1:5123`) 提供相同的控制功能：

| 按钮 | 等效 CLI | OpenCode 行为 |
|------|---------|---------------|
| **Start** | `vibe start` | 按需启动 |
| **Restart** | `vibe restart` | 终止 |
| **Stop** | `vibe stop` | 终止 |

## 文件位置

| 路径 | 说明 |
|------|------|
| `~/.vibe_remote/config/config.json` | 主配置文件 |
| `~/.vibe_remote/state/settings.json` | 频道路由设置 |
| `~/.vibe_remote/state/scheduled_tasks.json` | 持久化的定时任务定义 |
| `~/.vibe_remote/state/task_requests/` | task run 与 hook 的请求队列 |
| `~/.vibe_remote/logs/vibe_remote.log` | 应用日志 |
| `~/.vibe_remote/runtime/opencode/generations/` | 每个运行中的 OpenCode 服务器代各一条记录 |

## 另请参阅

- [Slack 配置指南](SLACK_SETUP_ZH.md)
- [Telegram 配置指南](TELEGRAM_SETUP_ZH.md)
- [Codex 配置指南](CODEX_SETUP.md)
