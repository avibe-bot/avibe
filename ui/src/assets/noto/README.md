# Emoji drawings

247 drawings of Google's animated [Noto Emoji](https://googlefonts.github.io/noto-emoji-animation/), licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The page credits them below Settings → Dependencies.

`<code points>.json` is the moving drawing (Lottie), `<code points>.webp` the frame it stands on. Changed from the originals:

- numbers rounded to two decimals, layer names removed;
- `stand` added: the frame closest to Google's still picture of the same emoji, where the drawing begins and ends;
- `opens` added where the original begins empty or folded: it plays from there up to `stand` and stops;
- the eyes are shown mirrored.

Which emojis there are: `src/lib/reactionEmojis.ts`, and the eyes. Played by [lottie-web](https://github.com/airbnb/lottie-web) (MIT).
