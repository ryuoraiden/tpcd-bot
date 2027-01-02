"""The podium image for the Monday posts: weekly XP and trophy pushes (Pillow, no Discord)."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageDraw, ImageFilter

from .rank_card import (
    CARD, DIM, GOLD, PANEL, TEXT, Rgb, _avatar, _centered, _fit, _font, _gradient, _paste_rounded, _readable,
    _rounded_mask, drawable,
)

W = 1100
FLOOR = 638  # where the podium stands
ROW, ROW_GAP = 76, 12
SLOTS = (W // 2, 215, W - 215)  # first in the middle, second left, third right
COLUMN = 296
MEDAL: dict[int, tuple[Rgb, Rgb]] = {
    1: ((255, 226, 130), (226, 154, 36)),
    2: ((232, 237, 245), (148, 160, 178)),
    3: ((240, 176, 128), (168, 98, 56)),
}
HEIGHT = {1: 246, 2: 204, 3: 178}  # of the podium blocks
FACE = {1: 172, 2: 144, 3: 144}  # avatar sizes


@dataclass(frozen=True)
class Winner:
    place: int
    name: str
    avatar: bytes | None
    xp: int  # or trophies, see render_winners_card
    level: int
    detail: str = ""  # shown instead of the level


def _mix(a: Rgb, b: Rgb, t: float) -> Rgb:
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _smooth(size: tuple[int, int], paint, scale: int = 3) -> Image.Image:
    """Shapes painted bigger and scaled down, so their edges aren't jagged."""
    big = Image.new("RGBA", (size[0] * scale, size[1] * scale))
    paint(ImageDraw.Draw(big), scale)
    return big.resize(size, Image.LANCZOS)


def _backdrop(img: Image.Image) -> None:
    glow = Image.new("RGBA", img.size)
    ImageDraw.Draw(glow).ellipse((W // 2 - 300, 40, W // 2 + 300, 520), fill=(*MEDAL[1][1], 62))
    layer = glow.filter(ImageFilter.GaussianBlur(90))
    rng = random.Random(7)  # the same confetti every week

    def confetti(d: ImageDraw.ImageDraw, s: int) -> None:
        colors = [MEDAL[1][0], MEDAL[1][1], MEDAL[2][0], MEDAL[3][0], (138, 122, 255)]
        for _ in range(64):
            x, y = rng.uniform(24, W - 24), rng.uniform(16, 330)
            if abs(x - W / 2) < 300 and y < 140:  # behind the title
                continue
            a, w, h = rng.uniform(0, math.pi), rng.uniform(4, 8), rng.uniform(2, 4)
            corners = [(x + dx * math.cos(a) - dy * math.sin(a), y + dx * math.sin(a) + dy * math.cos(a))
                       for dx, dy in ((-w, -h), (w, -h), (w, h), (-w, h))]
            d.polygon([(px * s, py * s) for px, py in corners], fill=(*rng.choice(colors), int(215 - y * 0.45)))

    layer.alpha_composite(_smooth(img.size, confetti, 2))
    shape = img.getchannel("A")
    img.alpha_composite(layer)
    img.putalpha(shape)  # keep the card's round corners


def _crown(width: int) -> Image.Image:
    height = round(width * 0.72)

    def paint(d: ImageDraw.ImageDraw, s: int) -> None:
        w, h = width * s, height * s
        tips = [(0.09, 0.30), (0.5, 0.12), (0.91, 0.30)]
        d.polygon([(w * x, h * y) for x, y in
                   ((0.16, 0.80), tips[0], (0.31, 0.54), tips[1], (0.69, 0.54), tips[2], (0.84, 0.80))], fill=MEDAL[1][0])
        d.rounded_rectangle((w * 0.16, h * 0.84, w * 0.84, h * 0.98), h * 0.05, fill=MEDAL[1][1])
        for x, y in tips:
            r = w * 0.075
            d.ellipse((w * x - r, h * y - r, w * x + r, h * y + r), fill=MEDAL[1][0])

    return _smooth((width, height), paint, 4)


def _stand(img: Image.Image, winner: Winner, cx: int, sign: str, unit: str) -> None:
    light, dark = MEDAL[winner.place]
    top, size, ring = FLOOR - HEIGHT[winner.place], FACE[winner.place], 7
    x0, x1 = cx - COLUMN // 2, cx + COLUMN // 2

    # the block, fading out towards the floor
    block = _gradient((FLOOR - top, COLUMN), _mix(CARD, dark, 0.42), PANEL).rotate(-90, expand=True)
    mask = _rounded_mask((COLUMN, FLOOR - top + 30), 24).crop((0, 0, COLUMN, FLOOR - top))
    img.paste(block, (x0, top), mask)
    _paste_rounded(img, _gradient((COLUMN - 48, 4), light, dark), (x0 + 24, top, x1 - 24, top + 4), 2)

    # avatar, place and crown
    ax, ay = cx - size // 2, top - 28 - size
    _paste_rounded(img, _gradient((size + 2 * ring, size + 2 * ring), light, dark),
                   (ax - ring, ay - ring, ax + size + ring, ay + size + ring), size)
    face = _avatar(winner.avatar, size)
    img.paste(face, (ax, ay), face)
    if winner.place == 1:
        crown = _crown(84)
        img.alpha_composite(crown, (cx - crown.width // 2, ay - ring - crown.height + 6))
    by = ay + size + ring - 4
    _paste_rounded(img, CARD, (cx - 28, by - 28, cx + 28, by + 28), 28)
    _paste_rounded(img, _gradient((46, 46), light, dark), (cx - 23, by - 23, cx + 23, by + 23), 23)
    draw = ImageDraw.Draw(img)
    draw.text((cx, by), str(winner.place), font=_font(28, bold=True), fill=(38, 30, 14), anchor="mm")

    name_font, small = _font(30, bold=True), _font(21, bold=True)
    name = _fit(draw, drawable(winner.name, name_font), name_font, COLUMN - 32)
    _centered(draw, x0, x1, top + 62, [(name, name_font, TEXT)])
    _centered(draw, x0, x1, top + 114, [(f"{sign}{winner.xp:,}", _font(44, bold=True), _readable(light, dark)), (unit, small, DIM)])
    _centered(draw, x0, x1, top + 148, [(winner.detail or f"Level {winner.level}", _font(20), DIM)])


def _row(img: Image.Image, winner: Winner, y: int, sign: str, unit: str) -> None:
    x0, x1, mid = 67, W - 67, y + ROW // 2
    _paste_rounded(img, PANEL, (x0, y, x1, y + ROW), 20)
    draw, bold = ImageDraw.Draw(img), _font(28, bold=True)
    draw.text((x0 + 48, mid), f"#{winner.place}", font=bold, fill=DIM, anchor="mm")
    face = _avatar(winner.avatar, 52)
    img.paste(face, (x0 + 92, mid - 26), face)
    detail = winner.detail or f"Level {winner.level}"
    room = min(470, x1 - 190 - round(draw.textlength(detail, font=_font(20))) - 24 - (x0 + 166))
    draw.text((x0 + 166, mid), _fit(draw, drawable(winner.name, bold), bold, room), font=bold, fill=TEXT, anchor="lm")
    draw.text((x1 - 28, mid), f"{sign}{winner.xp:,}{unit}", font=bold, fill=GOLD, anchor="rm")
    draw.text((x1 - 190, mid), detail, font=_font(20), fill=DIM, anchor="rm")


def render_winners_card(winners: list[Winner], subtitle: str, *, title: str = "WEEKLY WINNERS",
                        sign: str = "", unit: str = " XP") -> BytesIO:
    """The first three on a podium, everyone after that in a list below."""
    rows = winners[3:]
    height = FLOOR + (26 + len(rows) * (ROW + ROW_GAP) + 20 if rows else 30)
    img = Image.new("RGBA", (W, height))
    _paste_rounded(img, CARD, (0, 0, W, height), 34)
    _backdrop(img)

    heading = Image.new("L", (W, 80))
    ImageDraw.Draw(heading).text((W // 2, 58), title, font=_font(50, bold=True), fill=255, anchor="ms")
    img.paste(_gradient((W, 80), *MEDAL[1]), (0, 14), heading)
    draw = ImageDraw.Draw(img)
    draw.text((W // 2, 104), subtitle, font=_font(22), fill=DIM, anchor="ms")

    _paste_rounded(img, _mix(CARD, TEXT, 0.12), (40, FLOOR, W - 40, FLOOR + 4), 2)
    for winner, cx in zip(winners, SLOTS):
        _stand(img, winner, cx, sign, unit)
    for i, winner in enumerate(rows):
        _row(img, winner, FLOOR + 26 + i * (ROW + ROW_GAP), sign, unit)

    out = BytesIO()
    img.save(out, "PNG")
    out.seek(0)
    return out
