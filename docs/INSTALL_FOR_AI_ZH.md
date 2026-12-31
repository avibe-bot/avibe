# 给 AI Agent 的 Avibe 安装指南

这份文档可以直接丢给 Claude Code、Codex、OpenCode 或其他本地编码 agent，让它帮用户安装和配置 Avibe。

Avibe 会把本地 AI 编码 agent 接到 Slack、Discord、Telegram、微信、飞书 / Lark 等聊天平台。数据和 agent 进程都留在用户自己的机器上。

## 协助安装时的规则

- 选择聊天平台、agent 后端、工作区、avibe.bot 账号或凭证值之前，先问用户。
- 不要猜 token、API key、workspace ID、chat ID 或用户的 avibe.bot 账号（不要从 git、文件或网页里取邮箱）。
- 优先使用运行 `vibe` 后打开的浏览器设置向导，不要手写配置文件。
- 如果本机已经有 `vibe` 服务在运行，除非用户确认安全，否则不要重启。
- 默认保持本地优先；除非平台本身要求，不要暴露公开 webhook。

## 第 1 步：检查机器环境

运行：

```bash
uname -a
command -v vibe || true
command -v uv || true
command -v claude || true
command -v opencode || true
command -v codex || true
```

在 Mac 或 Windows 电脑上，推荐的方式是桌面 App：由用户自己从 https://avibe.bot 下载并安装。先把这一点告诉用户；只有用户明确想用命令行安装时，才继续按这份流程操作。Windows 上的命令行安装指原生 PowerShell，这份流程里的 `bash` 检查在那里不适用。

## 第 2 步：安装 Avibe

macOS / Linux：

```bash
curl -fsSL https://avibe.bot/install.sh | bash
```

开源脚本，源码在 [GitHub](https://github.com/avibe-bot/avibe/blob/install-stable/install.sh) 上；短链会重定向到 `install-stable` 标签下的同一个文件。

Windows（推荐）：让用户从 [avibe.bot](https://avibe.bot/?lang=zh#download) 下载桌面 App（Windows x64 直链：[Avibe_x86_64-pc-windows-msvc.exe](https://dl.avibe.bot/latest/Avibe_x86_64-pc-windows-msvc.exe)）。

在 Windows 上用命令行（PowerShell，仅当用户想用命令行安装时）：

```powershell
irm https://avibe.bot/install.ps1 | iex
```

验证：

```bash
vibe version
vibe doctor
```

如果安装器无法使用 PyPI，会自动回退到 GitHub。如果已经安装但找不到 `vibe` 命令，查看安装器最后输出的 bin 目录，并帮用户把它加入 shell `PATH`。

以 root 身份运行安装器时，启动器会安装到 `/usr/local/bin/vibe`，这是 root 安装唯一支持的位置。之后的升级会让所有选中这份安装的稳定 `vibe` 启动器一起切换版本，参见 [Upgrading](UPGRADING.md#stable-launchers)。

## 第 3 步：可选：添加编码 CLI

新安装默认使用 Avibe 内置的 Vibey。它不需要任何 CLI，设置向导添加一个模型网关来源后（第 5 步）就能用。只有用户还想用
Claude Code、Codex 或 OpenCode 时才需要安装：Avibe 会和 Vibey 一起运行它们，之后也可以在「Agent」页把其中一个设为新会话的默认。

OpenCode：

```bash
curl -fsSL https://opencode.ai/install | bash
```

如果用户接受权限取舍，可配置：

```json
{
  "permission": "allow"
}
```

Claude Code（macOS / Linux / WSL）：

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Claude Code（Windows PowerShell）：

```powershell
irm https://claude.ai/install.ps1 | iex
```

Codex（macOS / Linux）：

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh
```

Codex（Windows PowerShell）：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://chatgpt.com/codex/install.ps1 | iex"
```

验证所选 agent：

```bash
opencode --version || true
claude --version || true
codex --version || true
```

如果提示找不到命令，请在新终端里再检查一次；在 Linux 上请用登录 shell，例如 `bash -lc 'codex --version'`。Claude Code 的安装器不会修改 `PATH`：如果仍找不到 `claude`，请把 `~/.local/bin`（Windows 上是 `%USERPROFILE%\.local\bin`）加入 `PATH`。在 Windows 上，如果 Avibe 之前就在运行、又没有找到 Codex，请在用户确认后，从新的 PowerShell 窗口重启 Avibe。

## 第 4 步：配置远程 Web UI（无屏幕服务器必须在设置向导之前完成）

在没有屏幕的服务器上，**先**完成这一步再进设置向导：没有远程访问，谁都没法从别的设备打开向导。在有本地浏览器的电脑上，除非用户现在就需要远程访问，否则可以跳过这一步。

**如果你是 Avibe 之外的 Agent**（例如那台机器上的 Claude Code、Codex 或 OpenCode，且 Avibe 为 3.3.0 或更高版本）：

1. 先问用户要用哪个 avibe.bot 账号（邮箱或账号 ID）拥有这个 Avibe。这个账号能打开它里面的一切。
2. 为该账号生成登录链接：

   ```bash
   vibe remote login --account <邮箱>
   ```

   命令会打印链接并立即返回。只在当前对话里把链接给用户本人（不要发到群聊或工单）。请用户在 15 分钟内在任意设备上打开链接，用这个账号登录（或注册）并起个名字。只有这个账号能绑定这台电脑。
3. 等待结果：

   ```bash
   vibe remote login --wait
   ```

   如果工具超时中断了命令，链接仍然有效，再运行一次 `vibe remote login --wait` 即可。要结束等待中的链接，运行 `vibe remote login --cancel`。绑定完成后，Avibe 会启动隧道并自行启动，并打印 `https://…` 地址。

如果这台电脑已经绑定，或 avibe.bot 拒绝了它的旧绑定，`--account` 不会做任何改动。请告诉用户在那台电脑的终端里手动运行 `vibe remote login`（旧绑定被拒绝时）或 `vibe remote rebind`（替换已有绑定）。

**如果你是 Avibe 里面的 Agent：** 不要运行 `vibe remote login`。告诉用户在这台电脑本机打开**设置 > 设备**开启远程访问，或者在这台电脑的终端里手动运行 `vibe remote login`（SSH 登录也可以）。

远程访问只用于打开 Web UI，不是把 agent runtime 直接暴露到公网。

## 第 5 步：完成设置向导

- **已经在第 4 步绑定的服务器：** Avibe 已经启动。请告诉用户在自己的设备上打开第 4 步打印的 `https://…` 地址，用同一个 avibe.bot 账号登录并完成设置向导。
- **有本地浏览器的机器（跳过了第 4 步）：** 运行：

  ```bash
  vibe
  ```

  这会启动本地服务并打开 Web UI 设置向导。如果浏览器没有自动打开，查看终端输出里的本地 URL。

在向导里帮用户选择：

1. 模型供应商：请用户自己用订阅登录或填入 API Key。
2. Agent：新会话默认使用 Vibey；Claude Code、OpenCode、Codex 可选。
3. 项目工作目录。
4. 聊天平台（可选）：Slack、Discord、Telegram、微信、飞书 / Lark，可在设置完成后到**设置 > 通讯平台**配置。

平台文档：

- Slack: https://github.com/avibe-bot/avibe/blob/master/docs/SLACK_SETUP_ZH.md
- Discord: https://github.com/avibe-bot/avibe/blob/master/docs/DISCORD_SETUP_ZH.md
- Telegram: https://github.com/avibe-bot/avibe/blob/master/docs/TELEGRAM_SETUP_ZH.md
- 微信：使用应用内向导。
- 飞书 / Lark：使用应用内向导。

## 第 6 步：冒烟测试

配置完成后，让用户在启用的聊天里发一条短消息：

```text
Say hello and tell me which project directory you are running in.
```

然后验证：

```bash
vibe status
```

如果消息没有到达，运行：

```bash
vibe doctor
```

再按平台文档检查权限、bot 隐私设置、频道选择等问题。

## 常见问题

| 现象 | 检查点 |
| --- | --- |
| 找不到 `vibe` 命令 | shell `PATH`、uv tool bin 目录、安装器输出 |
| `vibe doctor` 报告启动器版本不一致 | 运行 `vibe doctor repair stable-launchers` |
| `vibe start` 拒绝运行旧安装 | 改用错误信息中给出的启动器；只有确实要运行旧版本时才加 `--allow-downgrade` |
| 找不到 agent | 安装所选 agent CLI，并确认它在 `PATH` 里 |
| Slack 没反应 | App 是否安装、Socket Mode token、bot token scopes、bot 是否被邀请进频道 |
| Telegram 群里没反应 | Bot privacy mode、是否需要 @、聊天是否已被发现 |
| Discord 没反应 | Bot token、服务器/频道选择、gateway intents |
| 手机打不开 Web UI | 请用户在那台电脑的终端里运行 `vibe remote login`（如果是在未绑定电脑上协助安装的外部 Agent，先问清用户的 avibe.bot 账号，运行 `vibe remote login --account <邮箱>` 再运行 `vibe remote login --wait`）；localhost 只适合同一台机器 |

## 卸载

只有用户明确要删除 Avibe 时才运行。卸载由安装脚本负责：它先停止服务，再删除它放置的所有 `vibe` 启动器和安装文件；不是它装的 `vibe` 不会动，用户数据（`~/.avibe` 和旧版的 `~/.vibe_remote`）会保留：

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall'
```

Windows PowerShell：

```powershell
& ([scriptblock]::Create((irm https://avibe.bot/install.ps1))) -Uninstall
```

只有用户明确要求时，才连同数据一起删除。数据删除后无法恢复，所以先和用户确认。清除只删除真实目录：如果 home 是通过链接到达的，只删除链接本身，并告诉用户它指向哪里，由用户自行删除。清除时会先列出要删除的全部内容，并在终端上确认；没有终端时（比如 agent 的 shell），不加 `--yes`（PowerShell 为 `-Yes`）就不会执行：

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall --purge'
```

```powershell
& ([scriptblock]::Create((irm https://avibe.bot/install.ps1))) -Uninstall -Purge
```
