#!/usr/bin/env python3
"""Builds animated Telegram custom-emoji files (100x100 WEBM, VP9 with transparency, 2 s loop, no audio)
for every avatar in bot.py, using the Noto Color Emoji font (SIL OFL 1.1 / Apache 2.0, free to use).

    python3 tools/make_avatar_emoji.py OUT_DIR [--bot bot.py] [--font /path/NotoColorEmoji.ttf]

Writes OUT_DIR/<codepoints>.webm (e.g. 1f525.webm, 1f62e-200d-1f4a8.webm) plus two zips of at most 200
files each (a custom emoji set holds 200): avatar_emoji_1.zip, avatar_emoji_2.zip. Send those zips to the
bot with /buildemojipack (admin) and it creates the sets and starts using them.
Telegram limits for video emoji: exactly 100x100, <= 3 s, <= 256 KB, VP9, no audio, <= 30 fps."""
import argparse, math, os, re, shutil, subprocess, sys, tempfile, zipfile
from concurrent.futures import ProcessPoolExecutor
from PIL import Image, ImageDraw, ImageFont

FPS, SECONDS, SIZE = 30, 2, 100
HEARTS = set("❤🧡💛💚💙💜🖤🤍🤎🩷🩵🩶💖💝💕💞💗💓💘💟")
FONT_PATH = '/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf'


def avatar_list(bot_py):
    s = open(bot_py, encoding='utf-8').read()
    m = re.search(r'AVATAR_EMOJIS = \[(.*?)\n\]', s, re.S)
    out, seen = [], set()
    for e in re.findall(r'"([^"]+)"', m.group(1)):
        key = e.replace('️', '')
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def fname(e):
    return '-'.join(f"{ord(c):x}" for c in e if c != '️')


def render_emoji(e, font_path):
    font = ImageFont.truetype(font_path, 109)
    img = Image.new('RGBA', (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((12, 12), e + ('️' if len(e) == 1 else ''), font=font, embedded_color=True)
    bbox = img.getbbox()
    if not bbox:
        return None
    img = img.crop(bbox)
    w, h = img.size
    if w > h * 1.5:        # the font drew two glyphs side by side instead of one sequence
        return None
    side = max(w, h)
    sq = Image.new('RGBA', (side, side), (0, 0, 0, 0))
    sq.paste(img, ((side - w) // 2, (side - h) // 2))
    return sq


def style_for(e, idx):
    if e in HEARTS:
        return 'pulse'
    cp = ord(e[0])
    if 0x1F600 <= cp <= 0x1F64F or 0x1F910 <= cp <= 0x1F97F or 0x1FAE0 <= cp <= 0x1FAE8:
        return 'wobble' if idx % 2 == 0 else 'bounce'
    return ('bounce', 'float', 'wobble')[idx % 3]


def frame(base, style, t):
    """t in [0,1). Returns a SIZExSIZE RGBA frame with the emoji transformed."""
    s = 2 * math.pi * t
    scale, dy, rot = 1.0, 0.0, 0.0
    if style == 'bounce':
        b = abs(math.sin(s))
        dy = -9 * b
        scale = 1 + 0.05 * (1 - b)
    elif style == 'pulse':
        beat = max(0.0, math.sin(2 * s)) ** 2
        scale = 1 + 0.16 * beat
    elif style == 'wobble':
        rot = 9 * math.sin(s)
        scale = 1 + 0.03 * math.sin(2 * s)
    else:  # float
        dy = 5 * math.sin(s)
        scale = 1 + 0.04 * math.sin(s + 1)
    box = 78
    sz = max(8, int(round(box * scale)))
    im = base.resize((sz, sz), Image.LANCZOS)
    if rot:
        im = im.rotate(rot, resample=Image.BICUBIC, expand=True)
    canvas = Image.new('RGBA', (SIZE, SIZE), (0, 0, 0, 0))
    canvas.paste(im, ((SIZE - im.width) // 2, int((SIZE - im.height) // 2 + dy)), im)
    return canvas


def build_one(args):
    e, idx, out_dir, font_path = args
    base = render_emoji(e, font_path)
    if base is None:
        return e, None, 'could not render'
    tmp = tempfile.mkdtemp(prefix='emo_')
    try:
        n = FPS * SECONDS
        style = style_for(e, idx)
        for i in range(n):
            frame(base, style, i / n).save(os.path.join(tmp, f"{i:03d}.png"))
        out = os.path.join(out_dir, fname(e) + '.webm')
        for crf in (34, 40, 46):       # raise compression until it fits Telegram's 256 KB limit
            subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-framerate', str(FPS), '-i', os.path.join(tmp, '%03d.png'),
                            '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-b:v', '0', '-crf', str(crf),
                            '-auto-alt-ref', '0', '-an', '-t', str(SECONDS), out], check=True)
            if os.path.getsize(out) <= 250 * 1024:
                break
        return e, out, style
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('out_dir')
    ap.add_argument('--bot', default='bot.py')
    ap.add_argument('--font', default=FONT_PATH)
    ap.add_argument('--only', default='', help='build just these emoji (e.g. 👨👩) into avatar_emoji_<zipnum>.zip')
    ap.add_argument('--zipnum', type=int, default=0)
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    emojis = [c for c in a.only if c != '\ufe0f'] if a.only else avatar_list(a.bot)
    jobs = [(e, i, a.out_dir, a.font) for i, e in enumerate(emojis)]
    done, failed = [], []
    with ProcessPoolExecutor() as ex:
        for e, out, info in ex.map(build_one, jobs):
            (done if out else failed).append((e, out, info))
    print(f"built {len(done)} emoji, skipped {len(failed)}: {' '.join(e for e, _, _ in failed)}")
    files = [out for _, out, _ in done]
    big = [f for f in files if os.path.getsize(f) > 256 * 1024]
    print('files over 256 KB:', big)
    for n, i in enumerate(range(0, len(files), 200), a.zipnum or 1):
        zp = os.path.join(a.out_dir, f"avatar_emoji_{n}.zip")
        with zipfile.ZipFile(zp, 'w', zipfile.ZIP_STORED) as z:
            for f in files[i:i + 200]:
                z.write(f, os.path.basename(f))
        print(zp, round(os.path.getsize(zp) / 1e6, 1), 'MB')


if __name__ == '__main__':
    main()
