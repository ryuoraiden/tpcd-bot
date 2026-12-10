"""Rank card image, modelled on AmariBot's /rank card (Pillow, no Discord).

Same pieces as Amari's (avatar, name, server rank, weekly rank, weekly XP,
level, XP) plus a real progress bar, XP left to the next level and the
member's reward role, tinted with that role's colours.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1100, 300
CARD = (35, 36, 40)
PANEL = (26, 27, 30)
TEXT = (242, 243, 245)
DIM = (148, 155, 164)
GOLD = (250, 222, 140)
TRACK = (55, 57, 63)
Rgb = tuple[int, int, int]

FONT_DIR = Path(__file__).resolve().parent / "data" / "assets" / "fonts"
# (regular, bold), first one found wins. DejaVu is on the server.
FONT_CANDIDATES = [
    (FONT_DIR / "NotoSans-Regular.ttf", FONT_DIR / "NotoSans-Bold.ttf"),
    (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
     Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
    (Path(r"C:\Windows\Fonts\segoeui.ttf"), Path(r"C:\Windows\Fonts\segoeuib.ttf")),
]


@dataclass(frozen=True)
class RankCard:
    name: str
    avatar: bytes | None
    level: int
    xp: int
    level_start: int  # total XP where this level began
    level_end: int  # total XP for the next level
    server_rank: int | None
    weekly_rank: int | None
    weekly_xp: int
    role_name: str | None = None
    colors: tuple[Rgb, Rgb] = (GOLD, GOLD)


@lru_cache(maxsize=32)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for regular, bold_path in FONT_CANDIDATES:
        path = bold_path if bold else regular
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size=size)


@lru_cache(maxsize=8192)
def _glyph(font: ImageFont.FreeTypeFont, ch: str) -> bytes:
    side = int(getattr(font, "size", 20)) * 2
    im = Image.new("L", (side, side))
    ImageDraw.Draw(im).text((0, 0), ch, font=font, fill=255)
    return im.tobytes()


def _has_glyph(font: ImageFont.FreeTypeFont, ch: str) -> bool:
    """True unless the font would draw its 'missing glyph' box for ch."""
    return _glyph(font, ch) != _glyph(font, "\U000F0000")  # private use, in no text font


def drawable(text: str, font: ImageFont.FreeTypeFont, fallback: str = "?") -> str:
    """Keep what the font can draw. Fancy letters (𝑬𝒙) become plain ones;
    anything else it can't draw (CJK, emoji) is dropped instead of boxed."""
    out = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        elif _has_glyph(font, ch):
            out.append(ch)
        else:
            plain = unicodedata.normalize("NFKC", ch)
            if plain != ch and all(c.isspace() or _has_glyph(font, c) for c in plain):
                out.append(plain)
    return " ".join("".join(out).split()) or fallback


def _fit(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _gradient(size: tuple[int, int], a: Rgb, b: Rgb) -> Image.Image:
    """Left to right blend from a to b."""
    w, h = size
    strip = Image.new("RGB", (max(w, 1), 1))
    for x in range(strip.width):
        t = x / max(1, strip.width - 1)
        strip.putpixel((x, 0), tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3)))
    return strip.resize((max(w, 1), max(h, 1)))


def _rounded_mask(size: tuple[int, int], radius: int, scale: int = 4) -> Image.Image:
    big = Image.new("L", (size[0] * scale, size[1] * scale), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * scale, fill=255)
    return big.resize(size, Image.LANCZOS)


def _paste_rounded(base: Image.Image, fill: Image.Image | Rgb, box: tuple[int, int, int, int], radius: int) -> None:
    x0, y0, x1, y1 = box
    size = (x1 - x0, y1 - y0)
    layer = fill if isinstance(fill, Image.Image) else Image.new("RGB", size, fill)
    base.paste(layer.resize(size), (x0, y0), _rounded_mask(size, radius))


def _avatar(data: bytes | None, size: int) -> Image.Image:
    try:
        img = Image.open(BytesIO(data)).convert("RGB") if data else None
    except Exception:
        img = None
    img = (img or Image.new("RGB", (size, size), TRACK)).resize((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size))
    out.paste(img, (0, 0), _rounded_mask((size, size), size // 2))
    return out


def _readable(*colors: Rgb) -> Rgb:
    """The brightest colour, lifted towards white until it reads on the dark card."""
    def light(c: Rgb) -> float:
        return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]

    c = max(colors, key=light)
    while light(c) < 150:
        c = tuple(round(v + (255 - v) * 0.25) for v in c)
    return c


def _centered(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int, parts: list[tuple[str, ImageFont.FreeTypeFont, Rgb]]) -> None:
    """Draw text pieces side by side, centred between x0 and x1, sharing a baseline."""
    width = sum(draw.textlength(t, font=f) for t, f, _ in parts)
    x = (x0 + x1 - width) / 2
    for text, font, color in parts:
        draw.text((x, y), text, font=font, fill=color, anchor="ls")
        x += draw.textlength(text, font=font)


def render_rank_card(card: RankCard) -> BytesIO:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _paste_rounded(img, CARD, (0, 0, W, H), 34)
    draw = ImageDraw.Draw(img)
    c1, c2 = card.colors

    # avatar with a ring in the member's role colours
    ring, size = 8, 196
    ax, ay = 46, (H - size) // 2
    _paste_rounded(img, _gradient((size + 2 * ring, size + 2 * ring), c1, c2),
                   (ax - ring, ay - ring, ax + size + ring, ay + size + ring), size)
    av = _avatar(card.avatar, size)
    img.paste(av, (ax, ay), av)

    # name, reward role, stats
    x0, mid_w = 300, 430
    name_font = _font(44, bold=True)
    name = _fit(draw, drawable(card.name, name_font), name_font, mid_w)
    draw.text((x0, 84), name, font=name_font, fill=GOLD, anchor="ls")
    if card.role_name:
        role_font = _font(21, bold=True)
        role = _fit(draw, drawable(card.role_name, role_font), role_font, mid_w - 30)
        pill_w = int(draw.textlength(role, font=role_font)) + 30
        tint = tuple(round(CARD[i] + (c1[i] - CARD[i]) * 0.25) for i in range(3))
        _paste_rounded(img, tint, (x0, 100, x0 + pill_w, 136), 18)
        draw.text((x0 + 15, 126), role, font=role_font, fill=_readable(c1, c2), anchor="ls")

    label_font, value_font = _font(16, bold=True), _font(34, bold=True)
    stats = (
        ("SERVER RANK", f"#{card.server_rank}" if card.server_rank else "-"),
        ("WEEKLY RANK", f"#{card.weekly_rank}" if card.weekly_rank else "-"),
        ("WEEKLY XP", f"{card.weekly_xp:,}"),
    )
    for i, (label, value) in enumerate(stats):
        x = x0 + i * 150
        draw.text((x, 176), label, font=label_font, fill=DIM, anchor="ls")
        draw.text((x, 216), value, font=value_font, fill=TEXT, anchor="ls")

    # progress to the next level
    span = max(1, card.level_end - card.level_start)
    done = min(1.0, max(0.0, (card.xp - card.level_start) / span))
    small = _font(18, bold=True)
    draw.text((x0, 250), f"{card.level_end - card.xp:,} XP to level {card.level + 1}", font=small, fill=DIM, anchor="ls")
    draw.text((x0 + mid_w, 250), f"{int(done * 100)}%", font=small, fill=TEXT, anchor="rs")
    _paste_rounded(img, TRACK, (x0, 262, x0 + mid_w, 276), 7)
    if done > 0:
        fill_w = max(14, int(mid_w * done))
        _paste_rounded(img, _gradient((fill_w, 14), c1, c2), (x0, 262, x0 + fill_w, 276), 7)

    # level and XP panels, like Amari's
    px0, px1 = 776, W - 40
    _paste_rounded(img, PANEL, (px0, 40, px1, 142), 18)
    _paste_rounded(img, PANEL, (px0, 158, px1, 260), 18)
    _centered(draw, px0, px1, 72, [("LEVEL", label_font, DIM)])
    _centered(draw, px0, px1, 124, [(f"{card.level}", _font(46, bold=True), GOLD)])
    _centered(draw, px0, px1, 190, [("XP", label_font, DIM)])
    _centered(draw, px0, px1, 238, [
        (f"{card.xp:,}", _font(32, bold=True), TEXT),
        (f" / {card.level_end:,}", _font(22), DIM),
    ])

    out = BytesIO()
    img.save(out, "PNG")
    out.seek(0)
    return out
