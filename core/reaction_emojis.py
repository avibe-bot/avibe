"""Which emojis can be put on a message: those the page has a moving drawing for.

The page shows one set of drawings (Noto, animated), so another emoji would stand there as a different system's.
The same list, in the same order, is ``ui/src/lib/reactionEmojis.ts``; a test holds the two together.
"""
from __future__ import annotations

GROUPS = (
    "😀 😃 😄 😁 😆 😅 😂 🤣 😭 😉 😗 😘 🥰 😍 🤩 🥳 🫠 🙃 🙂 🥲 🥹 😊 😌 🙂‍↕️ 🙂‍↔️ 😏 🤤 😋 😛 😜 🤪 😔 🥺 😬 😑 😐 😶 🫥 🤐 🫡 🤔 🤫 🫢 🤭 🥱 🤗 🫣 😱 "
    "🤨 🧐 😒 🙄 😮‍💨 😤 😠 😡 🤬 😞 😓 😟 😥 😢 ☹️ 🫤 😕 😰 😨 😮 😲 😳 🤯 😖 😩 😫 😵‍💫 🫨 🥴 🥵 🥶 🤢 🤮 😴 😪 🤧 🤒 🤕 😷 😇 🤠 🤑 🤓 😎 "
    "🤡 💩 😈 👻 💀 🤖 👽 🌚 🌝 🌞 😺 😹 😻 😿 🙈 🙉 🙊",
    "❤️ 🧡 💛 💚 💙 💜 🖤 🤍 🩷 💖 💗 💕 💔 ❤️‍🔥 ❤️‍🩹 💋 ⭐ 🌟 ✨ ⚡ 💥 🔥 💯 🎉 🎊",
    "👍 👎 👏 🙌 🫶 🙏 🤝 💪 👌 ✌️ 🤞 🫰 🤟 🤘 🤙 🤌 ✊ 👊 👋 ✋ 🖖 🤲 👉 👈 ☝️ 👆 👇 ✍️ 💅 🫂 🧠",
    "💐 🌹 🌸 🍀 🌱 ❄️ 🌈 🌍 🦄 🐢 🐼 🦊 🐧 🦋 🐝 🐳 🐌",
    "🍎 🍕 🍔 🍿 🍩 🍪 🎂 ☕ 🍵 🧋 🍻 🥂 🍾",
    "🚀 ✈️ 🎈 🎁 🏆 🥇 🥈 🥉 ⚽ 🎯 🎸 🎶 📷 🎬 💻 💎 💸 💡 🎓 👑 🛠️ ⚙️ ✂️ ✏️ 📚 📊 📈 📉 📦 ⏰ ⏳ 🔔 📣 🔎 💣 🔒 🔋",
    "✅ ❌ ❗ ❓ ⚠️ 💬 🆕 🆗 🚧 🚨 🛑 ➕ 🏁 🚩",
)
AT_HAND = ("👍", "❤️", "😂", "🎉", "✅")
#: It says "seen", and the page puts it there by itself.
EYES = "👀"

#: A skin tone and the mark that asks for a picture change nothing about which drawing is meant.
_IGNORED = {0xFE0F: None, **{tone: None for tone in range(0x1F3FB, 0x1F400)}}


def _bare(emoji: str) -> str:
    return emoji.strip().translate(_IGNORED)


_KNOWN = {_bare(emoji): emoji for group in GROUPS for emoji in group.split()}


def known(emoji: object) -> str | None:
    """The emoji as the page draws it, or None."""
    return _KNOWN.get(_bare(emoji)) if isinstance(emoji, str) else None
