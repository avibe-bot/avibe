// Which emojis can be put on a message. The same list, in the same order, is `core/reaction_emojis.py`, which says why.
const GROUPS = [
  '😀 😃 😄 😁 😆 😅 😂 🤣 😭 😉 😗 😘 🥰 😍 🤩 🥳 🫠 🙃 🙂 🥲 🥹 😊 😌 🙂‍↕️ 🙂‍↔️ 😏 🤤 😋 😛 😜 🤪 😔 🥺 😬 😑 😐 😶 🫥 🤐 🫡 🤔 🤫 🫢 🤭 🥱 🤗 🫣 😱 🤨 🧐 😒 🙄 😮‍💨 😤 😠 😡 🤬 😞 😓 😟 😥 😢 ☹️ 🫤 😕 😰 😨 😮 😲 😳 🤯 😖 😩 😫 😵‍💫 🫨 🥴 🥵 🥶 🤢 🤮 😴 😪 🤧 🤒 🤕 😷 😇 🤠 🤑 🤓 😎 🤡 💩 😈 👻 💀 🤖 👽 🌚 🌝 🌞 😺 😹 😻 😿 🙈 🙉 🙊',
  '❤️ 🧡 💛 💚 💙 💜 🖤 🤍 🩷 💖 💗 💕 💔 ❤️‍🔥 ❤️‍🩹 💋 ⭐ 🌟 ✨ ⚡ 💥 🔥 💯 🎉 🎊',
  '👍 👎 👏 🙌 🫶 🙏 🤝 💪 👌 ✌️ 🤞 🫰 🤟 🤘 🤙 🤌 ✊ 👊 👋 ✋ 🖖 🤲 👉 👈 ☝️ 👆 👇 ✍️ 💅 🫂 🧠',
  '💐 🌹 🌸 🍀 🌱 ❄️ 🌈 🌍 🦄 🐢 🐼 🦊 🐧 🦋 🐝 🐳 🐌',
  '🍎 🍕 🍔 🍿 🍩 🍪 🎂 ☕ 🍵 🧋 🍻 🥂 🍾',
  '🚀 ✈️ 🎈 🎁 🏆 🥇 🥈 🥉 ⚽ 🎯 🎸 🎶 📷 🎬 💻 💎 💸 💡 🎓 👑 🛠️ ⚙️ ✂️ ✏️ 📚 📊 📈 📉 📦 ⏰ ⏳ 🔔 📣 🔎 💣 🔒 🔋',
  '✅ ❌ ❗ ❓ ⚠️ 💬 🆕 🆗 🚧 🚨 🛑 ➕ 🏁 🚩',
];

export const REACTION_EMOJIS: ReadonlySet<string> = new Set(GROUPS.flatMap((group) => group.split(' ')));
/** The ones in the bar. */
export const AT_HAND = ['👍', '❤️', '😂', '🎉', '✅'] as const;
