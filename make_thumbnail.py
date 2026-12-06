"""make_thumbnail.py - CTR-friendly 1280x720 thumbnails without paid APIs.

Two modes:
  * --bg PATH    overlay text on an existing image
  * --prompt ... fetch a free Pollinations image (no API key, 1 req/45s) then overlay

The overlay keeps the left third dark and readable, which is what small
thumbnails need. Text is auto-shrunk so a long arc name never overflows.
"""
import argparse
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.stdout.reconfigure(encoding="utf-8")

W, H = 1280, 720
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def font(size):
    for p in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fit(draw, text, max_width, start, minimum=44):
    size = start
    while size > minimum:
        f = font(size)
        box = draw.textbbox((0, 0), text, font=f)
        if box[2] - box[0] <= max_width:
            return f
        size -= 4
    return font(minimum)


def _cover(img, w=W, h=H):
    img = img.convert("RGB")
    scale = max(w / img.width, h / img.height)
    nw, nh = int(img.width * scale + 0.5), int(img.height * scale + 0.5)
    img = img.resize((nw, nh), Image.LANCZOS)
    left = (nw - w) // 2
    top = (nh - h) // 2
    return img.crop((left, top, left + w, top + h))


def _gradient_bg():
    img = Image.new("RGB", (W, H))
    px = img.load()
    for y in range(H):
        t = y / H
        r = int(26 * (1 - t) ** 1.4 + 6 * t)
        g = int(18 * (1 - t) + 4 * t)
        b = int(48 * (1 - t) ** 1.2 + 10 * t)
        for x in range(W):
            px[x, y] = (r, g, b)
    return img


def create_thumbnail(out, bg=None, line1="", line2="", line3="",
                     accent="#FFD166", tag="MOTION-DRAFT STUDIO"):
    """Write a 1280x720 JPEG. bg may be a path or a PIL image."""
    if bg is None:
        img = _gradient_bg()
    elif isinstance(bg, Image.Image):
        img = _cover(bg)
    else:
        with Image.open(bg) as im:
            img = _cover(im)

    # Darken the left half and the bottom so text always reads.
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(shade)
    for x in range(W):
        a = int(max(0, 205 - x * 0.34))
        if a:
            d.line([(x, 0), (x, H)], fill=(0, 0, 0, a))
    for y in range(H):
        a = int(max(0, (y - H * 0.62) * 0.75))
        if a:
            d.line([(0, y), (W, y)], fill=(0, 0, 0, min(a, 190)))
    img = Image.alpha_composite(img.convert("RGBA"), shade)

    d = ImageDraw.Draw(img, "RGBA")
    tx, ty = 64, 92
    max_w = 790

    if line1:
        f1 = _fit(d, line1, max_w, 148, 66)
        d.text((tx + 3, ty + 3), line1, font=f1, fill=(0, 0, 0, 190))
        d.text((tx, ty), line1, font=f1, fill=(255, 255, 255))
        box = d.textbbox((tx, ty), line1, font=f1)
        ty = box[3] + 18

    if line2:
        f2 = _fit(d, line2, max_w, 76, 40)
        d.text((tx + 2, ty + 2), line2, font=f2, fill=(0, 0, 0, 170))
        d.text((tx, ty), line2, font=f2, fill=accent)
        box = d.textbbox((tx, ty), line2, font=f2)
        ty = box[3] + 16

    d.rectangle([tx, ty, tx + 470, ty + 7], fill=accent)
    ty += 30

    if line3:
        f3 = _fit(d, line3, max_w, 46, 26)
        d.text((tx + 2, ty + 2), line3, font=f3, fill=(0, 0, 0, 170))
        d.text((tx, ty), line3, font=f3, fill=(232, 232, 240))

    # Cover the Pollinations watermark at bottom-right and add a channel tag.
    tag_f = font(27)
    tb = d.textbbox((0, 0), tag, font=tag_f)
    tw = tb[2] - tb[0]
    d.rectangle([W - tw - 96, H - 62, W, H], fill=(0, 0, 0, 150))
    d.text((W - tw - 58, H - 50), tag, font=tag_f, fill=(220, 220, 230, 220))

    # Subtle vignette.
    vig = Image.new("L", (W, H), 0)
    vd = ImageDraw.Draw(vig)
    vd.ellipse([-W * 0.15, -H * 0.2, W * 1.15, H * 1.2], fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(120))
    black = Image.new("RGB", (W, H), (0, 0, 0))
    img = Image.composite(img.convert("RGB"), black, vig)

    out = str(out)
    pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True)
    img.save(out, quality=93)
    print("saved", out, img.size, flush=True)
    return out


def fetch_free_image(prompt, out, seed=7, retries=4):
    """Fetch a free Pollinations image (no model parameter)."""
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
           + f"?width={W}&height={H}&nologo=true&seed={seed}")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
            if len(data) < 15000:
                raise RuntimeError(f"tiny image ({len(data)} bytes)")
            pathlib.Path(out).write_bytes(data)
            print(f"fetched {len(data)} bytes -> {out}", flush=True)
            return out
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            if e.code == 402 and "FREE_LIMIT" in body:
                m = re.search(r"Retry after (\d+)s", body)
                wait = (int(m.group(1)) + 3) if m else 46
                print(f"free limit - waiting {wait}s", flush=True)
                time.sleep(wait)
                continue
            if 500 <= e.code < 600:
                m = re.search(r"Retry after (\d+)s", body)
                wait = (int(m.group(1)) + 3) if m else 12
                print(f"transient HTTP {e.code} - waiting {wait}s", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"HTTP {e.code}: {body[:200]}")
        except Exception as e:
            print(f"attempt {attempt + 1}/{retries} failed: {str(e)[:120]}", flush=True)
            if attempt + 1 < retries:
                time.sleep(8)
    raise RuntimeError("could not fetch a free image")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--bg", default="")
    p.add_argument("--prompt", default="")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--line1", default="")
    p.add_argument("--line2", default="")
    p.add_argument("--line3", default="")
    p.add_argument("--accent", default="#FFD166")
    p.add_argument("--tag", default="MOTION-DRAFT STUDIO")
    a = p.parse_args()

    bg = a.bg or None
    if not bg and a.prompt:
        tmp = str(pathlib.Path(a.out).with_suffix(".bg.jpg"))
        bg = fetch_free_image(a.prompt, tmp, seed=a.seed)
    create_thumbnail(a.out, bg=bg, line1=a.line1, line2=a.line2,
                     line3=a.line3, accent=a.accent, tag=a.tag)


if __name__ == "__main__":
    main()
