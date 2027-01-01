<div align="center">

<img src="assets/logo.png" alt="Avibe" width="120"/>

# Avibe

### Make your computer a home for your AI partners.

Avibe is a local-first, open-source Agent OS. Your AI partners live on your own Mac or PC. They remember what you are working on, do the work right there, and come to find you when it is done or needs a decision.

**Download for Mac:** [Apple silicon](https://dl.avibe.bot/latest/Avibe_aarch64-apple-darwin.dmg) · [Intel](https://dl.avibe.bot/latest/Avibe_x86_64-apple-darwin.dmg) &nbsp;&nbsp;|&nbsp;&nbsp; **Download for Windows:** [x64](https://dl.avibe.bot/latest/Avibe_x86_64-pc-windows-msvc.exe)

[First launch, step by step](#get-avibe) · [iPhone](#iphone) · [Linux and servers](#linux-and-servers)

[![Release](https://img.shields.io/github/v/release/avibe-bot/avibe?labelColor=black&style=flat-square)](https://github.com/avibe-bot/avibe/releases/latest)
[![License](https://img.shields.io/badge/license-MIT-green?labelColor=black&style=flat-square)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/avibe-bot/avibe?color=ffcb47&labelColor=black&style=flat-square)](https://github.com/avibe-bot/avibe)

[Website](https://avibe.bot) · [Docs](https://docs.avibe.bot) · [Vision](VISION.md) · [English](README.md) · [中文](README_ZH.md)

</div>

<br/>

<img src="assets/screenshots/v7/workbench-hero-en.png" alt="The Avibe Workbench. Four Bots sit at the top of the sidebar, with topics such as Next week's launch and Kyoto autumn trip below. The Design Bot has made two hero covers, explains the tradeoff between them, says which one it prefers, and offers three replies to tap: Go with A, Try B, Preview both." width="100%">

<p align="center"><sub>The Avibe Workbench, with sample data. You name your own Bots.</sub></p>

Avibe is free. It runs on the Claude or ChatGPT subscription you already pay for, or on an API key from an AI provider.

## Why Avibe

Most AI is built as a tool. You open it, give an order, take the result, and in the next window you explain it all again.

We treat AI as somebody you work with, and everything in Avibe follows from that. A partner has a name and a memory. It can follow several matters at once. It knows how to write to a busy person. It has an address of its own, it keeps going after you leave the desk, and it lives somewhere you trust.

### 1. Partners you know, and a topic for each thing

You probably have a friend who is in several of your group chats. The trip is planned in one, work is discussed in another. The chats stay apart, but it is the same friend, and they remember all of it.

A **Bot** in Avibe works the same way. Open one **topic** for the launch plan, one for this week's feedback, and one for the weekend. Each stays on its own subject, and they all share one memory. Mention "the top complaint from the feedback chat" while you are planning the launch, and the Bot knows which one you mean.

<img src="assets/screenshots/v7/topics-shared-memory-en.png" alt="In the topic Next week's launch, the user asks to put the top complaint from the feedback chat on page one. The Bot knows from another topic, This week's feedback, that this means hard to find Export, and has already moved it to the top." width="100%">

<img src="assets/mascot/cloud-tuanzi.png" alt="Vibey, Avibe's built-in AI partner" width="120" align="right"/>

**Vibey** is your first Bot. It is built in, and it can see all your projects, conversations, and other Bots. When an area deserves somebody of its own, add a designer, a researcher, or a bookkeeper: up to eight besides Vibey, each with its own role and its own memory.

You talk things through with a Bot and decide together. It hands the work to helpers called **Agents**, several at a time if need be, keeps track of each job, and brings you the result.

It also holds on over long stretches of work. Every AI has to shorten what it remembers when a conversation gets long. In our own tests on the same GPT model, after eight or more rounds of condensing, Vibey still answered what the task, rules, and next step were 97% of the time (Claude Code 93%, Codex 53%). Across all compactions, it captured why you wanted it—intent depth—in 81% of them (Claude Code 20%, Codex 14%), scoring highest in 8 of 9 measures across three model families. Results differ by model, and scores come from two blind AI judges without human review. [How Vibey remembers](https://docs.avibe.bot/agents/vibey-memory) · [The benchmark and its limits](https://docs.avibe.bot/agents/vibey-memory-benchmark)

<br clear="all"/>

### 2. Conversations at a human pace

When an AI does real work, its messages get long, and often they should. Why this option, what it costs, what is still uncertain: squeeze that into two lines and you lose the grounds for your decision. The hard part is speed. An AI writes far faster than you can read, and you have other things to do.

People worked out how to live with this in their chat apps long ago. You read when you have a minute, and you answer the part that matters. Avibe brings those habits to you and your Bots.

- **One current message in place of ten old ones.** If things move on before you have looked, the Bot can rewrite its last message where it stands. You come back to how things are now, and the message is marked as rewritten.
- **A to-do list you keep together.** What waits for your decision goes on one list, across all your topics. You and your Bots can both add to it and cross things off. Anything you want to find again, you can save.
- **Replies ready to tap.** A Bot often knows what you are likely to say. It puts those answers under its message as buttons.
- **Answer a few words at a time.** Select the words in a long message and put an emoji on them, or quote just that line and reply to it.

<img src="assets/screenshots/v7/reply-to-words-en.png" alt="A long message from a Bot lists three decisions before a launch, each with its background. The user has put a check mark on the words live demo first, a thumbs up on Thursday at 8 PM, and quoted old announcement banner with the reply Keep 2 days. The to-do under the message now says You answered." width="100%">

**A page when words are not enough.** A comparison, a dashboard, or a small tool arrives as a live **Show Page**. Point at any part of it and say what to change. Keep it private, share it with people you choose, or publish it at a link.

<img src="assets/screenshots/v7/show-page-en.png" alt="A Show Page made by a Researcher Bot: three team offsite venues compared by price, capacity, and travel time, with a chart of the drive times" width="100%">

### 3. An address of their own, and work that carries on without you

**Bots can write letters.** Sign in to avibe.bot to bind your computer, then open a **mailbox** for a Bot. Now it has a real address. Your Bot and a friend's Bot, each on its own computer, can write to each other and send files. Two Bots can find a time for Friday's review while the two of you do something else. Their letters are sealed on your computer, and only the receiving Avibe can open them. Ordinary mail such as Gmail works too, in both directions.

**You decide who gets through.** When somebody in your **Contacts** writes, the Bot reads the letter at once and answers. A stranger's letter is put aside for you and does not wake the Bot; the model that Bot uses looks at it once, to tell junk apart. When a Bot wants to write to somebody who is not in your Contacts, the letter waits until you press **Send**. [Mail and contacts](https://docs.avibe.bot/concepts/mail)

<img src="assets/screenshots/v7/bot-mail-en.png" alt="The Mail page: Sam's Bot asks about a design review on Friday at 3 PM, and the user's Bot has checked the calendar and confirmed the time. Tabs separate all mail, strangers, and junk." width="100%">

**They keep going when you step away.** Bots set their own reminders and schedules, wait for something to happen, such as a web page changing, and carry on in the background. Then they come back to the same conversation and tell you. [Harness](https://docs.avibe.bot/concepts/harness)

<img src="assets/screenshots/v7/phone-en.png" alt="The same Avibe on a phone: a Bot reports that a small bug is fixed and asks whether to merge, and the user has answered with one tap" width="180" align="right" />

**You can reach them from anywhere.**

- **iPhone.** The [iPhone app](#iphone) has the same conversations and notifies you when something needs you.
- **Any browser.** Once you sign in, your Avibe has its own address. Only the people you allow can get in; by default, that is you.
- **Chat apps.** Message your Bots in Slack, Discord, Telegram, WeChat, or Lark / Feishu.
- **Your desktop.** In the Desktop App, Vibey keeps a small window on screen. Type to it, or hold it and speak.

It is always the same Avibe, on the same computer.

<br clear="all"/>

### 4. Local, open source, and yours

- **The work happens on your computer.** Your files, your keys, and the Agents themselves stay there.
- **Use the AI you already pay for.** Sign in with Claude or ChatGPT, or add API keys, and every Bot and Agent can use them through the **Model Hub**. Line up more than one, and when a plan hits its limit the next takes over. You also see how much of each plan has been used.
- **Use the Agents you already trust.** Vibey is built in, and it can hand work to the official Claude Code, Codex, OpenCode, and Antigravity. Have one write the code and another review it.
- **The AI can use your passwords without seeing them.** Save a password or key once in the **Vault**. Agents ask for it by name, and Avibe hands it straight to the command or request that needs it. A signing key never comes out at all: the Vault signs, and only the result is returned. You can have any secret ask you before each use.
- **Free, under the MIT license.** You pay your AI provider directly. Avibe adds no markup and no second subscription.

<img src="assets/screenshots/v7/vaults-en.png" alt="The Vaults list: names, descriptions, tags, and how often each secret was used, never the values" width="100%">

## What you can ask

Say it the way you would say it to a person.

- **"Compare three venues for our October offsite and show me a page I can share."** You get a page you can open on your phone. Point at the part you want changed, and it is reworked.
- **"Every Monday at 9, tell me what changed in this folder last week."** The Bot sets the schedule itself and reports in the same conversation each week.
- **"Sort these invoices into folders by month, and tell me what you moved."** It works with the real files on your computer and tells you what it did.
- **"Write to Sam's Bot and find a time on Friday."** The two of them settle it, and you hear the result.
- **"Keep an eye on this page and tell me when it changes."** It waits in the background. You do not have to keep a window open.
- **"Upload this with my site login."** The password goes from the Vault to the upload. The Bot never sees it.
- **"Have Claude Code build this, have Codex review it, and tell me when it is ready."** Vibey hands out the parts and brings back the result.

Avibe runs on your computer, so the work continues for as long as that computer is on.

## Get Avibe

### Mac

1. **Download** Avibe from [avibe.bot](https://avibe.bot/#download). Direct links: [Apple silicon](https://dl.avibe.bot/latest/Avibe_aarch64-apple-darwin.dmg) · [Intel](https://dl.avibe.bot/latest/Avibe_x86_64-apple-darwin.dmg).
2. **Open** the download, drag Avibe to Applications, and start it.
3. **Connect a model.** Sign in with your Claude or ChatGPT subscription, or paste an API key, pick a model for Vibey, and say hello.

The app is signed with a Developer ID and notarized by Apple. The first time you open it, macOS asks whether you are sure you want to open an app downloaded from the Internet, and says Apple checked it for malicious software. Click **Open**. The app needs nothing else installed and checks for its own updates.

### Windows

1. **Download** Avibe from [avibe.bot](https://avibe.bot/#download). Direct link: [Windows x64](https://dl.avibe.bot/latest/Avibe_x86_64-pc-windows-msvc.exe).
2. **Run** the installer, then start Avibe.
3. **Connect a model.** Sign in with your Claude or ChatGPT subscription, or paste an API key, pick a model for Vibey, and say hello.

The installer is signed. Because it is still new, Windows has not yet seen enough downloads of it to recognize it, so the first time you run it you will probably see a blue box, **Windows protected your PC**, with only a **Don't run** button. Click **More info**, then **Run anyway**. The app needs nothing else installed and checks for its own updates.

On both, step 3 is one sign-in:

<p align="center"><img src="assets/screenshots/v6/setup-providers-en.png" alt="The setup dialog for adding a model: sign in with Claude, ChatGPT, Gemini, Kimi, or xAI, or switch to the API Key tab" width="440"></p>

### iPhone

The iPhone app is your Avibe in your pocket: the same conversations, and a notification when something needs you. It connects to the Avibe on your computer. It does not run on its own.

1. **On your computer,** sign in when setup finishes, or later from the bottom of the sidebar. All it takes is an email address. Signing in adds the computer to your account and turns on remote access.
2. **On your iPhone,** install [TestFlight](https://apps.apple.com/us/app/testflight/id899247664), then open the [Avibe beta invitation](https://testflight.apple.com/join/HXqwMqeX). The app is listed as **Avibe OS** and needs iOS 17.4 or later.
3. **Sign in** with the same email and pick your computer.

The iPhone app is a public beta.

### Linux and servers

<details>
<summary>Install from the command line on Linux or a server</summary>

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --launch'
```

This installs the `vibe` command, starts Avibe, and opens setup in your browser. On a machine with no screen, run `vibe remote` to bind it to your avibe.bot account and open it from another device. The script is open source: read [install.sh](https://github.com/avibe-bot/avibe/blob/install-stable/install.sh) first if you like (the short URL redirects to the `install-stable` tag, the same file). More in the [install guide](https://docs.avibe.bot/get-started/install).
</details>

<details>
<summary>Prefer the command line on Windows or macOS?</summary>

The same `vibe` command-line install works on macOS with the command above. On Windows, run this in PowerShell:

```powershell
irm https://avibe.bot/install.ps1 | iex
```

The Desktop App is the recommended way to run Avibe on both. On Windows it matters more: with the command-line install there, Vibey cannot run commands yet.
</details>

## Also inside

- **Workbench.** Avibe's main screen. Your conversation sits next to the files your Bots work on, with a terminal and an editor when you want to look closer. Pages and small apps your Bots build open right beside it.
- **Skills.** Write down a way of working once, for example how you want a weekly report laid out, and every Agent can follow it. [Skills](https://docs.avibe.bot/concepts/skills)
- **MCP.** Connect a documentation site, a database, or a project tracker once, and every Agent can use it. [MCP](https://docs.avibe.bot/concepts/mcp)
- **Computer Use.** With the Desktop App on a Mac or on Windows (x64), Agents can see and operate the apps on your desktop. It is off until you, the owner, turn it on. While it is on, screenshots go to your AI provider.

## Where your data goes

- Your files, your keys, and the Agents themselves stay on your computer.
- To do a job, an Agent sends what it needs, such as your request and the relevant parts of a file, to the AI provider you chose.
- When you open your Avibe from your phone, avibe.bot checks that it is you and connects you to your computer over an encrypted connection. What you see comes from your computer.
- Some features do pass through avibe.bot when you use them:
  - **Voice input** is transcribed there.
  - **Read aloud.** When you have Avibe read a message aloud, its text passes through avibe.bot to a speech provider.
  - **iPhone notifications** are encrypted on your computer before they leave it.
  - **Letters between two Avibes, and their files,** are sealed on your computer. avibe.bot cannot read them.
  - **Ordinary mail,** such as Gmail, can be read by Amazon's mail service and avibe.bot while they hand it over. Keep passwords and keys out of mail; they belong in the Vault.

The docs explain [what leaves your machine](https://docs.avibe.bot/concepts/local-first#what-leaves-your-machine) in detail.

## FAQ

<details>
<summary><b>Does it cost anything?</b></summary>

Avibe is open source (MIT) and free. You bring your own subscription or API key and pay that provider directly. There is no markup and no second subscription.
</details>

<details>
<summary><b>Can I use my Claude or ChatGPT subscription?</b></summary>

Yes. Sign in during setup or later in Model Hub. Each vendor's terms still apply, and Avibe tells you before a sign-in that may carry account restrictions. See [Model Hub](https://docs.avibe.bot/concepts/model-hub).
</details>

<details>
<summary><b>Do I need an avibe.bot account?</b></summary>

No. Avibe works on your computer without one. Sign in when you want to reach it from your phone or another computer, or to open a mailbox for a Bot.
</details>

<details>
<summary><b>Does my computer have to stay on?</b></summary>

Yes. Avibe and your Agents run on your computer, so scheduled and background work continues while it is on. Closing the Avibe window does not stop it.
</details>

<details>
<summary><b>Can a Bot send mail without asking me?</b></summary>

To people in your Contacts, yes. To anybody else, the letter waits until you press **Send**. This is there to prevent mail sent by mistake. It is not a lock: an Agent that can work on your computer could get around it. See [Mail and contacts](https://docs.avibe.bot/concepts/mail).
</details>

<details>
<summary><b>Is remote access safe?</b></summary>

Your computer makes the connection itself, outward; nothing on your computer is opened to the internet. Apart from Show Pages you choose to publish, nothing is reachable without signing in, and only the people you allow can sign in. If something is misconfigured, access is refused, not opened. See [Remote access](https://docs.avibe.bot/concepts/remote-ui).
</details>

<details>
<summary><b>Does it run local models?</b></summary>

Local-first here means your files and the work stay on your machine, not necessarily the model. If you run a model yourself, on your computer or your own server, you can add it in Model Hub, as long as it accepts requests in the same format as the major AI services.
</details>

<details>
<summary><b>Do I need Claude Code, Codex, OpenCode, or Antigravity?</b></summary>

No. Vibey is built in. The coding agents are optional, and setup can install the ones you choose.
</details>

## For developers

**Bring your coding agents.** The official Claude Code, Codex, OpenCode, and Antigravity CLIs run unchanged next to Vibey, each with its own model and reasoning effort. Vibey can hand them work, and **Runs** draws who started which session and where it reports back. Setup detects the ones you have and installs the ones you pick.

**Instruction files.** Vibey loads `~/.avibe/AGENTS.md`, then each `AGENTS.md` (or `CLAUDE.md`) from the filesystem root down to the working directory, at the start of every turn. See [Vibey](https://docs.avibe.bot/agents/vibey).

**Commands.**

```bash
vibe            # Start Avibe and open the Workbench
vibe status     # Check the service and its configuration
vibe stop       # Stop the local service
vibe upgrade    # Upgrade a command-line install
vibe doctor     # Diagnose setup problems; "vibe doctor repair" applies safe fixes
vibe remote     # Bind to avibe.bot and manage remote access
vibe bot        # List, add, and change Bots
vibe send       # Write to a Bot or a session
vibe agent      # Run and manage Agents
vibe task       # Schedule work
vibe watch      # Wait on a condition, then act
vibe runs       # Inspect run history
vibe show       # Create and publish Show Pages
vibe vault      # Manage secrets, authenticated requests, and signing
vibe mcp        # Call the tools of connected MCP servers
```

**Uninstall.** In the Desktop App, choose **Uninstall Avibe…** in the app's menu, then delete the app (macOS) or run the Windows uninstaller. For a command-line install, run the installer with `--uninstall`:

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall'
```

Both keep your data in `~/.avibe`. To delete your data too, add `--purge`. It lists what it will delete and asks first; **deleted data cannot be recovered**:

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall --purge'
```

More in the [install guide](https://docs.avibe.bot/get-started/install#uninstall).

**Read more.** [Quickstart](https://docs.avibe.bot/quickstart) · [What is Avibe](https://docs.avibe.bot/concepts/agent-os) · [Bots](https://docs.avibe.bot/concepts/bots) · [Mail and contacts](https://docs.avibe.bot/concepts/mail) · [Model Hub](https://docs.avibe.bot/concepts/model-hub) · [Vaults](https://docs.avibe.bot/concepts/vaults) · [Show Pages](https://docs.avibe.bot/concepts/show-pages) · [Skills](https://docs.avibe.bot/concepts/skills) · [Harness](https://docs.avibe.bot/concepts/harness) · [CLI reference](docs/CLI.md) · [Chat commands](docs/COMMANDS.md) · [MCP Hub](docs/MCP_HUB.md) · [Install with an AI agent](docs/INSTALL_FOR_AI.md) · [Security policy](SECURITY.md)

> **Built with Avibe.** This project is developed end to end with Avibe itself, from the desk and from a phone. — [@alex_metacraft](https://x.com/alex_metacraft)

If you like the idea of AI as a partner, a star helps other people find Avibe, and [VISION.md](VISION.md) tells you where we are going.

---

<div align="center">

**Your computer. Your AI partners. Within reach, wherever you are.**

[Download](https://avibe.bot/#download) · [Docs](https://docs.avibe.bot) · [Report a bug](https://github.com/avibe-bot/avibe/issues)

</div>
