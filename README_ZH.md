<div align="center">

<img src="assets/logo.png" alt="Avibe" width="120"/>

# Avibe

### 把你的电脑，变成 AI 伙伴真正的家。

Avibe 是一个本地优先、开源的 Agent OS。AI 伙伴就住在你自己的 Mac 或 Windows 电脑里：它记得你在忙什么，活儿就在这台电脑上干，干完了，或者有事要你拿主意，会来找你。

**下载 Mac 版：** [Apple 芯片](https://dl.avibe.bot/latest/Avibe_aarch64-apple-darwin.dmg) · [Intel 芯片](https://dl.avibe.bot/latest/Avibe_x86_64-apple-darwin.dmg) &nbsp;&nbsp;|&nbsp;&nbsp; **下载 Windows 版：** [x64](https://dl.avibe.bot/latest/Avibe_x86_64-pc-windows-msvc.exe)

[第一次打开看这里](#安装) · [iPhone](#iphone) · [Linux 与服务器](#linux-与服务器)

[![Release](https://img.shields.io/github/v/release/avibe-bot/avibe?labelColor=black&style=flat-square)](https://github.com/avibe-bot/avibe/releases/latest)
[![License](https://img.shields.io/badge/license-MIT-green?labelColor=black&style=flat-square)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/avibe-bot/avibe?color=ffcb47&labelColor=black&style=flat-square)](https://github.com/avibe-bot/avibe)

[官网](https://avibe.bot/?lang=zh) · [文档](https://docs.avibe.bot/zh) · [愿景](VISION_ZH.md) · [English](README.md) · [中文](README_ZH.md)

</div>

<br/>

<img src="assets/screenshots/v7/workbench-hero-zh.png" alt="Avibe 工作台。侧栏上方是四位伙伴，下面是“下周发布会方案”“京都红叶五日攻略”等话题。负责设计的伙伴出了两版首页封面，讲清楚各自的取舍，说它倾向方案 A，下面有三个可以直接点的回复：用方案 A、看方案 B、两个都放预览。" width="100%">

<p align="center"><sub>Avibe 工作台，示例数据。伙伴叫什么名字，你来起。</sub></p>

Avibe 免费。用你已经在付费的 Claude 或 ChatGPT 订阅就能跑，填一个 AI 服务商的 API Key 也行。

## 为什么做 Avibe

现在的 AI 大多做成了工具：打开，下个指令，拿走结果，换个窗口又得从头交代。

我们更愿意把 AI 当成一起做事的人，Avibe 里的每样东西都是顺着这个想法长出来的。既然是伙伴，就该有名字、记得事，能同时跟好几件事，知道怎么给一个忙人发消息。它还得有自己的地址，你离开电脑了它也接着干，住的地方也得让你放心。

### 一、几位熟悉的伙伴，每件事各聊各的

你多半有这样一个朋友：旅行群里有他，工作群里也有他。群里聊的事各不相干，人还是那一个，哪边说过的话他都记得。

Avibe 里的**伙伴**也是这样。发布会方案开一个**话题**，这周的用户反馈开一个，周末去哪儿玩再开一个，互相不打岔，记忆是同一份。聊到方案，随口提一句“刚才反馈里大家吐槽最多的那个点”，它就知道你说的是哪条。

<img src="assets/screenshots/v7/topics-shared-memory-zh.png" alt="在“下周发布会方案”话题里，用户说把刚才反馈那边大家吐槽最多的点放进第一页。伙伴知道说的是另一个话题“整理这周用户反馈”里的“找不到导出按钮”，已经放到第一页最上面了。" width="100%">

<img src="assets/mascot/cloud-tuanzi.png" alt="歪比（Vibey），Avibe 内置的 AI 伙伴" width="120" align="right"/>

**歪比（Vibey）** 是你的第一位伙伴。它是内置的，你所有的项目、对话和其他伙伴，它都看得到。哪块事情值得专门有人管，就再加一位，比如设计、调研、记账。除了歪比，最多可以再加八位，每位都有自己的分工和记忆。

事情怎么做，你和伙伴商量着定。要动手了，它会把活儿分给叫作 **Agent** 的帮手，几个同时开工也行。每一件它都盯着，做完了把结果带回来给你。

活儿拖得再长，它也不容易忘事。对话一长，任何 AI 都得压缩自己记住的内容。在我们自己的测试里（同款 GPT 模型），这样压缩过八次以上之后，问它任务是什么、有哪些规矩、下一步做什么，歪比仍有 97% 答对（Claude Code 为 93%，Codex 为 53%）；看全部压缩，在能否记住你“为什么”要做这件事的意图深度上，歪比为 81%（Claude Code 为 20%，Codex 为 14%）。三个模型家族共 9 个成绩里，歪比拿了 8 个最高。不同模型的结果不一样，打分的是两位 AI 评审盲评，没有请人来复核。[歪比怎么记事](https://docs.avibe.bot/zh/agents/vibey-memory) · [评测方法与局限](https://docs.avibe.bot/zh/agents/vibey-memory-benchmark)

<br clear="all"/>

### 二、消息可以长，你不用一直追着看

真正干起活来，AI 发来的消息常常很长，往往也就该这么长。为什么选这个方案、代价是什么、哪里还拿不准，硬压成两句话，你拍板的依据也跟着没了。麻烦在于它写得比你读得快太多，你手上又还有别的事。

这种情况，大家在聊天软件里早就有办法了：有空了再看，看到要紧的地方再回。我们把这些习惯搬到了你和伙伴之间。

- **十条旧进展，合成一条最新的。** 你还没看，事情又有了变化，伙伴可以直接把上一条改成最新的样子，不会一条接一条往下刷。改过的消息会标出来。
- **待办是你们俩一起记的。** 各个话题里等你定的事，都在同一个列表里。你能往里加，伙伴也能加，办完了谁划掉都行。看到想留着的话，也可以随手收藏。
- **常用的回答已经替你想好了。** 伙伴猜得到你大概会怎么回，就把几个答案做成按钮放在消息下面，点一下就行。
- **长消息可以一点一点地回。** 在消息里划几个字，贴个表情，或者只引用那一句来回。

<img src="assets/screenshots/v7/reply-to-words-zh.png" alt="伙伴发来一条长消息，列出上线前要拍板的三件事和各自的背景。用户在“先做现场演示”上贴了对勾，在“周四晚 8 点”上贴了大拇指，又引用“旧版公告栏”回了一句“先留两天”。消息下面的待办已经变成“你回过了”。" width="100%">

**文字讲不清楚，就给你做个页面。** 一份对比、一个仪表盘、一个小工具，伙伴会做成能直接打开的 **Show Page**。指着哪里说要改，它就改哪里。可以只给自己看，可以分享给指定的人，也可以发布成一个链接。

<img src="assets/screenshots/v7/show-page-zh.png" alt="伙伴“调研员”做的 Show Page：三个团建场地的比较，列出价格、容纳人数、开车和坐高铁的时间，下面是开车时间的图表" width="100%">

### 三、它有自己的邮箱，你不在也接着干

**伙伴会写信。** 登录 avibe.bot 绑定这台电脑，就能给伙伴开通**邮箱**，它从此有了自己的地址。你的伙伴和朋友的伙伴各在各的电脑上，可以直接写信，也能互相寄文件。周五几点碰设计稿，让它们俩去约就好，你们该忙什么忙什么。这些信在你的电脑上就封好了，只有收信的那台 Avibe 打得开。Gmail 这样的普通邮箱，也一样能收能寄。

**谁能找到它，你说了算。** **通讯录**里的人来信，伙伴马上就会看，也会回。陌生人的信先放在一边等你看，不会叫醒伙伴；为了分辨垃圾，会给这位伙伴用的模型看一次。伙伴想写信给通讯录以外的人，信会先停下来，等你点了**发送**才寄出去。[邮箱和通讯录](https://docs.avibe.bot/zh/concepts/mail)

<img src="assets/screenshots/v7/bot-mail-zh.png" alt="邮件页：小林的伙伴来信问周五下午三点能不能碰一下设计稿，你的伙伴查了日程，回信定下了时间。列表上方可以切换全部、陌生人和垃圾箱。" width="100%">

**你走开了，活儿还在继续。** 伙伴会自己设提醒、排日程，也会守着一件事等它发生，比如某个网页有了变化。它在后台慢慢等，有结果了，就回到原来的对话里告诉你。[Harness](https://docs.avibe.bot/zh/concepts/harness)

<img src="assets/screenshots/v7/phone-zh.png" alt="手机上的同一个 Avibe：伙伴说小毛病改好了，问能不能合进去，用户点一下按钮就回了" width="180" align="right" />

**在哪儿都能找到它。**

- **iPhone。** [iPhone App](#iphone) 里是同样的对话，有事需要你的时候会通知你。
- **任意浏览器。** 登录以后，你的 Avibe 有一个专属地址。只有你允许的人进得来，默认只有你自己。
- **聊天软件。** 在 Slack、Discord、Telegram、微信或飞书 / Lark 里，直接给伙伴发消息。
- **电脑桌面。** 在桌面 App 里，歪比会在屏幕上留一个小窗口。可以打字，也可以按住它说话。

从哪里进来，打开的都是同一台电脑上的同一个 Avibe。

<br clear="all"/>

### 四、跑在你自己的电脑上，开源，归你管

- **活儿就在你的电脑上干。** 文件、密钥，还有 Agent 本身，都留在这台机器里。
- **用你已经在付费的 AI。** 用 Claude 或 ChatGPT 订阅登录，或者添加 API Key，接到 **Model Hub** 里，所有伙伴和 Agent 都能用。多接几个排好顺序，一个用到上限，下一个自动顶上。每份订阅用了多少，一眼就看得到。
- **用你信得过的 Agent。** 歪比是内置的，它还能把活儿交给官方的 Claude Code、Codex、OpenCode 和 Antigravity。让一个写代码，再让另一个来审，都可以。
- **AI 用得上你的密码，但看不到。** 密码和密钥在**保险库**（Vault）里存一次就行。Agent 要用就报个名字，Avibe 直接把它交给需要的那条命令或请求。签名密钥连保险库都不会出：签名在里面完成，拿出来的只有结果。任何一条都可以设成每次用之前先问你。
- **免费，MIT 许可。** 钱直接付给你选的 AI 服务商，Avibe 不加价，也不用再买一份订阅。

<img src="assets/screenshots/v7/vaults-zh.png" alt="保险库列表：只有名称、说明、标签和使用次数，没有任何密钥的值" width="100%">

## 可以让它做什么

像跟人说话一样说就行。

- **“比一比十月团建的三个场地，做成一页我能转给大家看的。”** 你拿到的是一个能在手机上打开的页面，指着哪里说要改，它就改哪里。
- **“每周一早上九点，告诉我这个文件夹上周有什么变动。”** 时间它自己设好，每周在同一个对话里告诉你。
- **“把这些发票按月份分到文件夹里，再告诉我你动了哪些。”** 它处理的是你电脑上真实的文件，做完会说清楚做了什么。
- **“给小林的伙伴写封信，约周五碰一下。”** 它们俩把时间谈好，再告诉你结果。
- **“帮我盯着这个网页，有变化了告诉我。”** 它在后台等着，你不用一直开着窗口。
- **“用我的网站账号把这个传上去。”** 密码从保险库直接交给上传这一步，伙伴自己看不到。
- **“让 Claude Code 来写，Codex 来审，弄好了叫我。”** 歪比把活儿分出去，再把结果带回来。

Avibe 跑在你的电脑上，所以电脑开着，活儿就一直在干。

## 安装

### Mac

1. **下载。** 到 [avibe.bot](https://avibe.bot/?lang=zh#download) 下载 Avibe。直接下载：[Apple 芯片](https://dl.avibe.bot/latest/Avibe_aarch64-apple-darwin.dmg) · [Intel 芯片](https://dl.avibe.bot/latest/Avibe_x86_64-apple-darwin.dmg)。
2. **打开。** 打开下载好的文件，把 Avibe 拖进“应用程序”，然后启动它。
3. **接上模型。** 用你的 Claude 或 ChatGPT 订阅登录，或者填一个 API Key，给歪比选一个模型，就可以打招呼了。

App 使用 Developer ID 签名，并经过 Apple 公证。第一次打开时，macOS 会问你是否确定要打开这个从互联网下载的 App，并说明 Apple 已经检查过、没有发现恶意软件。点**打开**即可。App 不用另外装任何东西，有新版本会自己检查。

### Windows

1. **下载。** 到 [avibe.bot](https://avibe.bot/?lang=zh#download) 下载 Avibe。直接下载：[Windows x64](https://dl.avibe.bot/latest/Avibe_x86_64-pc-windows-msvc.exe)。
2. **安装。** 运行安装程序，然后启动 Avibe。
3. **接上模型。** 用你的 Claude 或 ChatGPT 订阅登录，或者填一个 API Key，给歪比选一个模型，就可以打招呼了。

安装程序带有代码签名。但它发布的时间还不长，Windows 还没见过足够多的下载，暂时认不出它，所以第一次运行时，你多半会看到一个蓝色提示框：**Windows 已保护你的电脑**，上面只有一个**不运行**按钮。先点**更多信息**，再点**仍要运行**。App 不用另外装任何东西，有新版本会自己检查。

两个系统上，第 3 步都只是登录一次：

<p align="center"><img src="assets/screenshots/v6/setup-providers-zh.png" alt="设置向导里添加模型的对话框：用 Claude、ChatGPT、Gemini、Kimi 或 xAI 登录，也可以切到 API Key 标签页" width="440"></p>

### iPhone

iPhone App 就是装在口袋里的 Avibe：同样的对话，有事需要你的时候会发通知。它连接的是你电脑上的 Avibe，自己并不能单独运行。

1. **在电脑上，** 设置完成时登录，或者之后在侧栏最底部登录，只需要一个邮箱。登录后，这台电脑会加入你的账号，并开启远程访问。
2. **在 iPhone 上，** 先安装 [TestFlight](https://apps.apple.com/cn/app/testflight/id899247664)，再打开 [Avibe 测试邀请](https://testflight.apple.com/join/HXqwMqeX)。App 在 TestFlight 里的名字是 **Avibe OS**，需要 iOS 17.4 或更高版本。
3. **登录。** 用同一个邮箱登录，选中你的电脑。

iPhone App 目前是公开测试版。

### Linux 与服务器

<details>
<summary>在 Linux 或服务器上用命令行安装</summary>

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --launch'
```

这条命令会装好 `vibe` 命令、启动 Avibe，并在浏览器里打开设置向导。没有屏幕的机器，运行 `vibe remote` 把它绑定到你的 avibe.bot 账号，就能从别的设备打开。脚本是开源的，不放心可以先读一遍 [install.sh](https://github.com/avibe-bot/avibe/blob/install-stable/install.sh)（短链会重定向到 `install-stable` 标签下的同一个文件）。更多说明见[安装指南](https://docs.avibe.bot/zh/get-started/install)。
</details>

<details>
<summary>想在 Windows 或 macOS 上用命令行？</summary>

macOS 可以直接用上面的命令安装同一个 `vibe` 命令行。Windows 在 PowerShell 里运行：

```powershell
irm https://avibe.bot/install.ps1 | iex
```

这两个系统上，我们都更推荐桌面 App。在 Windows 上尤其如此：用命令行安装的话，歪比暂时还运行不了命令。
</details>

## 还有这些

- **工作台。** Avibe 的主界面。对话旁边就是伙伴正在处理的文件，想细看时还有终端和编辑器。伙伴做出来的页面和小工具，也在旁边直接打开。
- **技能。** 把你想要的做事方法写下来一次，比如周报该怎么排版，之后所有 Agent 都能照着做。[了解技能](https://docs.avibe.bot/zh/concepts/skills)
- **MCP。** 文档网站、数据库、项目管理工具，接一次，所有 Agent 都能用。[了解 MCP](https://docs.avibe.bot/zh/concepts/mcp)
- **电脑操作（Computer Use）。** 在 Mac 或 Windows（x64）上装了桌面 App，Agent 就可以看到并操作你桌面上的应用。默认关着，只有你这个所有者能打开；打开以后，截图会发给你的 AI 服务商。

## 数据会去哪里

- 你的文件、密钥，还有 Agent 本身，都留在你的电脑上。
- Agent 干活时，会把需要的内容（比如你的要求和文件里相关的部分）发给你选定的 AI 服务商。
- 你从手机打开自己的 Avibe 时，avibe.bot 先确认是你本人，再通过加密连接把你接到自己的电脑上。你看到的内容都来自你自己的电脑。
- 有些功能，用到了才会经过 avibe.bot：
  - **语音输入，** 在那里转成文字。
  - **朗读消息，** 让 Avibe 把消息念出来时，那段文字会经由 avibe.bot 发送给语音服务。
  - **iPhone 通知，** 离开你的电脑之前就已经加密。
  - **两台 Avibe 之间的信和文件，** 在你的电脑上就封好了，avibe.bot 读不到。
  - **普通邮件，** 比如和 Gmail 往来的，在交接时亚马逊的邮件服务和 avibe.bot 读得到内容。密码和密钥别写在信里，放进保险库。

更细的说明，文档里有：[哪些内容会离开你的电脑](https://docs.avibe.bot/zh/concepts/local-first)。

## 常见问题

<details>
<summary><b>要花钱吗？</b></summary>

Avibe 开源（MIT）、免费。订阅或 API Key 由你自己带，钱直接付给对应的服务商，不加价，也不用再买一份订阅。
</details>

<details>
<summary><b>能用我的 Claude 或 ChatGPT 订阅吗？</b></summary>

能。设置时登录，或者之后在 Model Hub 里登录。各家服务商自己的条款仍然适用；如果某种登录方式可能带来账号限制，Avibe 会在登录前提醒你。详见 [Model Hub](https://docs.avibe.bot/zh/concepts/model-hub)。
</details>

<details>
<summary><b>一定要注册 avibe.bot 账号吗？</b></summary>

不用。不登录，Avibe 在你的电脑上照常工作。想从手机或另一台电脑访问，或者想给伙伴开通邮箱，再登录就行。
</details>

<details>
<summary><b>电脑要一直开着吗？</b></summary>

要。Avibe 和 Agent 都跑在你的电脑上，电脑开着，定时任务和后台任务才会继续。关掉 Avibe 的窗口不会让它停下。
</details>

<details>
<summary><b>伙伴会不会不问我就往外寄信？</b></summary>

写给通讯录里的人，会直接寄出。写给其他人的，每一封都等你点了**发送**才寄。这一步防的是寄错，算不上一道锁：能在你电脑上干活的 Agent，真要绕过它也做得到。详见[邮箱和通讯录](https://docs.avibe.bot/zh/concepts/mail)。
</details>

<details>
<summary><b>远程访问安全吗？</b></summary>

连接是你的电脑主动向外建立的，你的电脑不会对互联网开放任何入口。除了你主动发布的 Show Page，其他内容都要登录后才能访问，而且只有你允许的人能登录。万一配置出了问题，Avibe 会直接拒绝访问，不会放行。详见[远程访问](https://docs.avibe.bot/zh/concepts/remote-ui)。
</details>

<details>
<summary><b>能跑本地模型吗？</b></summary>

这里说的“本地优先”，指的是文件和干活的过程留在你的电脑上，不一定包括模型。如果你自己运行了模型（在自己电脑上或自己的服务器上），只要它接受和主流 AI 服务同样格式的请求，就可以加到 Model Hub 里。
</details>

<details>
<summary><b>需要先装 Claude Code、Codex、OpenCode 或 Antigravity 吗？</b></summary>

不需要。歪比是内置的。这几个编码 Agent 是可选的，设置向导可以帮你装上选中的那些。
</details>

## 给开发者

**带上你的编码 Agent。** 官方的 Claude Code、Codex、OpenCode、Antigravity 命令行原样运行，和歪比并排，各自可以设模型和推理强度。歪比能给它们派活，**Runs** 会画出谁启动了哪个会话、结果回报给谁。设置向导会找到你已经装好的，并装上你选中的。

**指令文件。** 每一轮开始时，歪比会先读 `~/.avibe/AGENTS.md`，再从文件系统根目录到工作目录，逐级读取各目录的 `AGENTS.md`（或 `CLAUDE.md`）。详见 [Vibey](https://docs.avibe.bot/zh/agents/vibey)。

**命令。**

```bash
vibe            # 启动 Avibe 并打开工作台
vibe status     # 查看服务和配置状态
vibe stop       # 停止本地服务
vibe upgrade    # 升级命令行安装的 Avibe
vibe doctor     # 诊断设置问题；"vibe doctor repair" 执行安全的修复
vibe remote     # 绑定到 avibe.bot 并管理远程访问
vibe bot        # 查看、添加和修改伙伴
vibe send       # 给伙伴或会话发消息
vibe agent      # 运行和管理 Agent
vibe task       # 安排定时任务
vibe watch      # 等待某个条件，然后执行
vibe runs       # 查看运行历史
vibe show       # 创建和发布 Show Page
vibe vault      # 管理密钥、带认证的请求和签名
vibe mcp        # 调用已接入 MCP 服务的工具
```

**卸载。** 桌面 App：先在 App 菜单里选择 **卸载 Avibe…**，再删除 App（macOS）或运行 Windows 卸载程序。命令行安装：带上 `--uninstall` 运行安装脚本：

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall'
```

两种方式都会保留 `~/.avibe` 里的数据。想连数据一起删除，加上 `--purge`。它会先列出要删除的内容并请你确认；**删除的数据无法恢复**：

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall --purge'
```

更多说明见[安装指南](https://docs.avibe.bot/zh/get-started/install)。

**延伸阅读。** [快速开始](https://docs.avibe.bot/zh/quickstart) · [Avibe 是什么](https://docs.avibe.bot/zh/concepts/agent-os) · [伙伴](https://docs.avibe.bot/zh/concepts/bots) · [邮箱和通讯录](https://docs.avibe.bot/zh/concepts/mail) · [Model Hub](https://docs.avibe.bot/zh/concepts/model-hub) · [Vaults](https://docs.avibe.bot/zh/concepts/vaults) · [Show Pages](https://docs.avibe.bot/zh/concepts/show-pages) · [技能](https://docs.avibe.bot/zh/concepts/skills) · [Harness](https://docs.avibe.bot/zh/concepts/harness) · [CLI 参考](docs/CLI_ZH.md) · [聊天命令](docs/COMMANDS_ZH.md) · [MCP Hub](docs/MCP_HUB.md) · [让 AI 帮你安装](docs/INSTALL_FOR_AI_ZH.md) · [安全策略](SECURITY.md)

> **用 Avibe 做出来的 Avibe。** 这个项目从头到尾都是用 Avibe 自己开发的，在工位上，也在手机上。— [@alex_metacraft](https://x.com/alex_metacraft)

如果你也觉得 AI 该是伙伴，欢迎点个 Star，让更多人看到它。我们想把它做成什么样，都写在[愿景](VISION_ZH.md)里。

---

<div align="center">

**你的电脑，你的 AI 伙伴，走到哪都在手边。**

[下载](https://avibe.bot/?lang=zh#download) · [文档](https://docs.avibe.bot/zh) · [反馈问题](https://github.com/avibe-bot/avibe/issues)

</div>
