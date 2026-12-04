"""
make_icons.py — Render the app mark ("Iris") to assets/icon.png and assets/icon.ico.

Same geometry and chrome finish as the SVG #mark in web/index.html:
a gauge-bezel ring open at the lower right, and a pupil, both chrome,
on a gunmetal disc so the icon reads on light and dark taskbars.

Run:  python assets/make_icons.py
"""

import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
SS = 1024  # supersampled canvas; downscaled for smooth edges

GUNMETAL = (24, 27, 32, 255)
STEEL = (59, 66, 76, 255)
CHROME_STOPS = [  # (offset, rgb) — matches the SVG #chrome gradient
    (0.00, (0xF7, 0xF9, 0xFB)),
    (0.22, (0xC3, 0xC9, 0xD1)),
    (0.48, (0x5E, 0x67, 0x73)),
    (0.56, (0x2E, 0x34, 0x3C)),
    (0.64, (0xC9, 0xCF, 0xD6)),
    (0.82, (0x8E, 0x97, 0xA3)),
    (1.00, (0xEE, 0xF1, 0xF4)),
]


def _lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def chrome_at(t):
    for (o1, c1), (o2, c2) in zip(CHROME_STOPS, CHROME_STOPS[1:]):
        if t <= o2:
            return _lerp(c1, c2, (t - o1) / (o2 - o1) if o2 > o1 else 0)
    return CHROME_STOPS[-1][1]


def chrome_fill(size, top, bottom):
    """Vertical chrome gradient spanning y=top..bottom (the mark's bounding box)."""
    img = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(img)
    for y in range(size):
        t = min(1.0, max(0.0, (y - top) / (bottom - top)))
        draw.line([(0, y), (size, y)], fill=chrome_at(t) + (255,))
    return img


def render(size=256, disc=True):
    s = SS / 64.0  # SVG viewBox is 64x64
    canvas = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))

    if disc:
        d = ImageDraw.Draw(canvas)
        d.ellipse([1 * s, 1 * s, 63 * s, 63 * s], fill=GUNMETAL, outline=STEEL, width=round(1.2 * s))

    # Mark mask: ring r=24 (stroke 6.5) from 60° to 360° clockwise, round caps; pupil r=8
    mask = Image.new("L", (SS, SS), 0)
    m = ImageDraw.Draw(mask)
    cx = cy = 32 * s
    r, w = 24 * s, 6.5 * s
    m.arc([cx - r - w / 2, cy - r - w / 2, cx + r + w / 2, cy + r + w / 2],
          start=60, end=360, fill=255, width=round(w))
    import math
    for angle in (60, 360):
        ex = cx + r * math.cos(math.radians(angle))
        ey = cy + r * math.sin(math.radians(angle))
        m.ellipse([ex - w / 2, ey - w / 2, ex + w / 2, ey + w / 2], fill=255)
    pr = 8 * s
    m.ellipse([cx - pr, cy - pr, cx + pr, cy + pr], fill=255)

    chrome = chrome_fill(SS, top=cy - r - w / 2, bottom=cy + r + w / 2)
    canvas.paste(chrome, (0, 0), mask)
    return canvas.resize((size, size), Image.LANCZOS)


def main():
    icon = render(256)
    icon.save(os.path.join(HERE, "icon.png"))
    icon.save(os.path.join(HERE, "icon.ico"),
              sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    render(64).save(os.path.join(HERE, "tray.png"))
    print("Wrote icon.png, icon.ico, tray.png to", HERE)


if __name__ == "__main__":
    main()
