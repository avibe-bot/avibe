"""Temporary (this PR only): put each App Store screenshot under its caption, 1320x2868."""
import glob, json, os, sys
from PIL import Image, ImageDraw, ImageFont

CAPTIONS = json.load(open(os.path.join(os.path.dirname(__file__), "captions.json")))
W, H = 1320, 2868
SAFE_TOP = 62 * 3            # the frame's empty status-bar area, in pixels at 3x
BAND = 430                   # caption band height
MARGIN = 96
FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"

def font(size):
    return ImageFont.truetype(FONT, size)

def compose(shot_path, caption, out_path):
    shot = Image.open(shot_path).convert("RGB")
    shot = shot.crop((0, SAFE_TOP, shot.width, shot.height))
    width = W - 2 * MARGIN
    height = round(shot.height * width / shot.width)
    shot = shot.resize((width, height), Image.LANCZOS)
    canvas = Image.new("RGB", (W, H), (242, 242, 247))
    mask = Image.new("L", shot.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=56, fill=255)
    canvas.paste(shot, (MARGIN, BAND), mask)
    draw = ImageDraw.Draw(canvas)
    size = 92
    while draw.textlength(caption, font=font(size)) > W - 2 * MARGIN and size > 56:
        size -= 4
    f = font(size)
    box = draw.textbbox((0, 0), caption, font=f)
    x = (W - (box[2] - box[0])) / 2 - box[0]
    y = (BAND - (box[3] - box[1])) / 2 - box[1]
    draw.text((x, y), caption, font=f, fill=(17, 17, 17))
    canvas.save(out_path, optimize=True)

def main(shots_dir, lang, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    for path in sorted(glob.glob(os.path.join(shots_dir, "**", "*.png"), recursive=True)):
        name = os.path.basename(path)
        stem = name.split(".")[0].split("__")[-1]
        frame = stem.rsplit("/", 1)[-1]
        if frame.endswith("-en") and lang != "en" or frame.endswith("-zh") and lang != "zh":
            continue
        number = frame.split("-")[0]
        caption = CAPTIONS.get(number, {}).get(lang)
        if not caption:
            print("no caption for", name, file=sys.stderr)
            continue
        compose(path, caption, os.path.join(out_dir, f"{lang}-{number}.png"))
        print("composed", lang, number, name)
        alt = CAPTIONS.get(f"{number}-alt", {}).get(lang)
        if alt:
            compose(path, alt, os.path.join(out_dir, f"{lang}-{number}-alt.png"))
            print("composed", lang, number, "alt", name)

if __name__ == "__main__":
    main(*sys.argv[1:4])
