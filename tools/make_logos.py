"""Build the web / PDF logo files in shuttle/static/img from the two brand images.

    .venv\\Scripts\\python.exe tools\\make_logos.py <wide-banner.jpg> <round-logo.jpg>

The source JPEGs are line art on white. White is turned into transparency ("unmultiply"),
so the logos sit cleanly on the warm page background.
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parents[1] / "shuttle" / "static" / "img"


def unwhite(im: Image.Image, floor: float = 0.08) -> Image.Image:
    """White -> transparent, keeping the ink colours exact where they are solid."""
    im = im.convert("RGB")
    out = Image.new("RGBA", im.size)
    src, dst = im.load(), out.load()
    for y in range(im.height):
        for x in range(im.width):
            r, g, b = src[x, y]
            a = max(255 - r, 255 - g, 255 - b) / 255
            if a < floor:
                dst[x, y] = (255, 255, 255, 0)
                continue
            a = min(1.0, (a - floor) / (1 - floor) * 1.15)
            px = [max(0, min(255, round(255 - (255 - c) / a))) for c in (r, g, b)]
            dst[x, y] = (*px, round(a * 255))
    return out


def trim(im: Image.Image, pad: int = 4) -> Image.Image:
    box = im.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    l, t, r, b = box
    return im.crop((max(0, l - pad), max(0, t - pad), min(im.width, r + pad), min(im.height, b + pad)))


def fit_width(im: Image.Image, width: int) -> Image.Image:
    return im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)


def main(wide_path: str, round_path: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    wide = Image.open(wide_path).convert("RGB")
    rnd = Image.open(round_path).convert("RGB")

    # full banner (swoosh, wordmark, tagline, bus)
    banner = trim(unwhite(wide.crop((30, 140, 1550, 500))))
    fit_width(banner, 1200).save(OUT / "logo-wide.png", optimize=True)

    # wordmark + tagline only, for narrow places (sidebar, PDF)
    word = trim(unwhite(wide.crop((236, 215, 1085, 430))))
    fit_width(word, 600).save(OUT / "logo-wordmark.png", optimize=True)
    # name alone (no tagline) for the small sidebar wordmark
    name = trim(unwhite(wide.crop((236, 215, 1085, 368))))
    fit_width(name, 480).save(OUT / "logo-name.png", optimize=True)

    # bus + route + pin from the round logo, the compact mark
    w, h = rnd.size
    sx, sy = w / 1370, h / 1380
    bus = trim(unwhite(rnd.crop((int(255 * sx), int(335 * sy), int(1115 * sx), int(885 * sy)))))
    fit_width(bus, 360).save(OUT / "logo-bus.png", optimize=True)

    # round badge: inside of the circle kept white, outside transparent
    l, t, r, b = 14, 19, 1354, 1359
    badge = rnd.crop((int(l * sx), int(t * sy), int(r * sx), int(b * sy))).convert("RGBA")
    mask = Image.new("L", (badge.width * 4, badge.height * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
    badge.putalpha(mask.resize(badge.size, Image.LANCZOS))
    badge.resize((512, 512), Image.LANCZOS).save(OUT / "logo-round.png", optimize=True)

    # favicons: the bus in white on a navy tile; lines are thickened so they survive 32 px
    navy = (19, 40, 90, 255)
    for size, name, grow in ((32, "favicon-32.png", 9), (180, "apple-touch-icon.png", 3), (192, "icon-192.png", 3)):
        alpha = bus.getchannel("A").filter(ImageFilter.MaxFilter(grow))
        white = Image.new("RGBA", bus.size, (255, 255, 255, 0))
        white.putalpha(alpha)
        tile = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
        ImageDraw.Draw(tile).rounded_rectangle((0, 0, tile.width - 1, tile.height - 1), radius=size * 4 // 5, fill=navy)
        inner = round(tile.width * 0.8)
        white.thumbnail((inner, inner), Image.LANCZOS)
        tile.alpha_composite(white, ((tile.width - white.width) // 2, (tile.height - white.height) // 2))
        tile.resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)
    print("written to", OUT)


if __name__ == "__main__":
    main(*sys.argv[1:3])
