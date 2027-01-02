"""The images behind /me: the profile card and the season chart (Pillow, no Discord)."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Mapping

from PIL import Image, ImageChops, ImageDraw

from .clubs import ranked_tier
from .profile import Gains, Stats
from .rank_card import (
    CARD, DIM, GOLD, PANEL, TEXT, TRACK, Rgb, _centered, _fit, _font, _gradient, _paste_rounded, _readable,
    _rounded_mask, drawable,
)

W, M, GUTTER = 1000, 36, 16
INNER = W - 2 * M
TILE = 158
GREEN, RED, AMBER = (87, 215, 135), (240, 104, 104), (226, 154, 36)
ICONS = Path(__file__).resolve().parent / "data" / "assets" / "emojis"
TIER_COLOR: dict[str, Rgb] = {
    "bronze": (205, 140, 95), "silver": (190, 205, 225), "gold": (250, 205, 90), "diamond": (95, 205, 250),
    "mythic": (222, 120, 250), "legendary": (250, 95, 95), "masters": (250, 165, 70), "pro": (130, 235, 150),
}


def _picture(data: bytes | None, size: int) -> Image.Image | None:
    """An image scaled to fit a square, None if it can't be read."""
    try:
        img = Image.open(BytesIO(data)).convert("RGBA") if data else None
    except Exception:
        return None
    if img:
        img.thumbnail((size, size), Image.LANCZOS) if max(img.size) > size else None
        if max(img.size) < size:
            scale = size / max(img.size)
            img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    return img


def _local(name: str, size: int) -> Image.Image | None:
    path = ICONS / f"{name}.png"
    return _picture(path.read_bytes(), size) if path.exists() else None


def _place(img: Image.Image, pic: Image.Image | None, cx: int, cy: int) -> None:
    if pic:
        img.alpha_composite(pic, (cx - pic.width // 2, cy - pic.height // 2))


def _shrink(draw: ImageDraw.ImageDraw, text: str, size: int, width: int):
    """The biggest bold font up to `size` that fits the text in the width."""
    while size > 18 and draw.textlength(text, font=_font(size, bold=True)) > width:
        size -= 2
    return _font(size, bold=True)


def _canvas(height: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGBA", (W, height))
    _paste_rounded(img, CARD, (0, 0, W, height), 34)
    return img, ImageDraw.Draw(img)


def _done(img: Image.Image) -> BytesIO:
    out = BytesIO()
    img.save(out, "PNG")
    out.seek(0)
    return out


def _signed(n: int | None) -> tuple[str, Rgb]:
    if n is None:
        return "-", DIM
    return (f"+{n:,}", GREEN) if n > 0 else (f"{n:,}", RED) if n < 0 else ("0", TEXT)


def _rank(ranked: int | None) -> tuple[str, str, Rgb]:
    """(tier, 'Mythic III', colour)"""
    tier = ranked_tier(ranked)
    if tier is None:
        return "", "Unranked", DIM
    return tier[0], f"{tier[0].capitalize()} {tier[1]}".strip(), TIER_COLOR[tier[0]]


def _header(img: Image.Image, draw: ImageDraw.ImageDraw, s: Stats, place: str, art: Mapping[str, bytes | None]) -> None:
    size = 156
    color = _readable(s.color)
    _paste_rounded(img, color, (M - 5, M - 5, M + size + 5, M + size + 5), 34)
    icon = _picture(art.get("icon"), size) or Image.new("RGBA", (size, size), TRACK)
    img.paste(Image.alpha_composite(Image.new("RGBA", icon.size, TRACK), icon), (M, M), _rounded_mask(icon.size, 30))

    x, width = M + size + 34, INNER - size - 34
    font = _shrink(draw, drawable(s.name, _font(54, bold=True)), 54, width)
    draw.text((x, M + 50), _fit(draw, drawable(s.name, font), font, width), font=font, fill=color, anchor="ls")
    facts = [s.tag, f"Level {s.level}" if s.level else "", f"Since {s.since}" if s.since else "",
             f"{s.hours:,} hours" if s.hours else ""]
    small, fx = _font(24), x
    for fact in filter(None, facts):
        draw.text((fx, M + 92), fact, font=small, fill=DIM, anchor="ls")
        fx += draw.textlength(fact, font=small) + 30

    bold = _font(26, bold=True)
    club = _fit(draw, drawable(s.club, bold, "Club"), bold, width - 260) if s.club else "No club"
    badge = _picture(art.get("badge"), 36) if s.club else None
    bx, top = x + (62 if badge else 20), M + 112
    end = bx + draw.textlength(club, font=bold) + (draw.textlength(place, font=small) + 18 if place else 0) + 22
    _paste_rounded(img, PANEL, (x, top, int(end), top + 46), 23)
    _place(img, badge, x + 36, top + 23)
    draw.text((bx, top + 23), club, font=bold, fill=TEXT if s.club else DIM, anchor="lm")
    if place:
        draw.text((bx + draw.textlength(club, font=bold) + 18, top + 23), place, font=small, fill=DIM, anchor="lm")


def _tile(img: Image.Image, draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], label: str, value: str,
          note: str, color: Rgb, pic: Image.Image | None) -> None:
    x0, y0, x1, y1 = box
    _paste_rounded(img, PANEL, box, 22)
    _centered(draw, x0, x1, y0 + 36, [(label, _font(20, bold=True), DIM)])
    room = x1 - x0 - 36 - (64 if pic else 0)
    font = _shrink(draw, value, 44, room)
    width = draw.textlength(value, font=font) + (64 if pic else 0)
    left = (x0 + x1 - width) / 2
    _place(img, pic, int(left + 26), y0 + 80)
    draw.text((left + (64 if pic else 0), y0 + 80), value, font=font, fill=color, anchor="lm")
    _centered(draw, x0, x1, y1 - 20, [(note, _font(22), DIM)])


def _strip(img: Image.Image, draw: ImageDraw.ImageDraw, y: int, cells: list[tuple[str, str, Rgb]]) -> int:
    """A row of numbers with their labels; returns where the next row starts."""
    _paste_rounded(img, PANEL, (M, y, W - M, y + 104), 22)
    step = INNER / len(cells)
    for i, (label, value, color) in enumerate(cells):
        x0, x1 = int(M + i * step), int(M + (i + 1) * step)
        _centered(draw, x0, x1, y + 35, [(label, _font(19, bold=True), DIM)])
        _centered(draw, x0, x1, y + 80, [(value, _shrink(draw, value, 36, int(step) - 20), color)])
    return y + 104 + GUTTER


def _bars(img: Image.Image, draw: ImageDraw.ImageDraw, y: int, rows: tuple[tuple[str, int, int], ...]) -> int:
    """Unlocked so far, four to a row."""
    height = 20 + 84 * ((len(rows) + 3) // 4)
    _paste_rounded(img, PANEL, (M, y, W - M, y + height), 22)
    step = INNER / 4
    for i, (label, have, total) in enumerate(rows):
        x0, x1 = int(M + (i % 4) * step) + 20, int(M + (i % 4 + 1) * step) - 20
        top, full = y + 14 + 84 * (i // 4), total > 0 and have >= total
        draw.text((x0, top + 24), label, font=_font(19, bold=True), fill=DIM, anchor="ls")
        count = f"{have}/{total}" if total else f"{have}"
        draw.text((x0, top + 52), count, font=_font(24, bold=True), fill=GOLD if full else TEXT, anchor="ls")
        if not total:
            continue
        draw.text((x1, top + 52), f"{100 * have // total}%", font=_font(19), fill=DIM, anchor="rs")
        _paste_rounded(img, TRACK, (x0, top + 62, x1, top + 70), 4)
        if have:
            filled = max(8, round((x1 - x0) * min(1, have / total)))
            _paste_rounded(img, _gradient((filled, 8), *((GOLD, AMBER) if full else ((120, 150, 255), (88, 101, 242)))),
                           (x0, top + 62, x0 + filled, top + 70), 4)
    return y + height + GUTTER


def render_profile_card(s: Stats, gains: Gains, place: str, art: Mapping[str, bytes | None]) -> BytesIO:
    """art holds the downloaded pictures: 'icon', 'badge' and one per brawler id."""
    height = M + 156 + 28 + TILE + GUTTER + 2 * (104 + GUTTER) + 20 + 84 * ((len(s.collection) + 3) // 4) + GUTTER
    top = s.brawlers[:5]
    img, draw = _canvas(height + (196 if top else 0) + M - GUTTER)
    _header(img, draw, s, place, art)

    y, tile = M + 156 + 28, (INNER - 2 * GUTTER) // 3
    tier, rank, color = _rank(s.ranked)
    best_tier, best_rank, best_color = _rank(s.best_ranked)
    for i, (label, value, note, tint, pic) in enumerate((
        ("TROPHIES", f"{s.trophies:,}", f"Best {s.best_trophies:,}", GOLD, "trophy"),
        ("RANKED", rank, f"{s.elo:,} elo" if tier else "Not played yet", color, tier),
        ("BEST RANK", best_rank, f"{s.best_elo:,} elo" if best_tier else "Not played yet", best_color, best_tier),
    )):
        x = M + i * (tile + GUTTER)
        _tile(img, draw, (x, y, x + tile, y + TILE), label, value, note, tint, _local(pic, 54) if pic else None)
    y += TILE + GUTTER

    y = _strip(img, draw, y, [(label, *_signed(n)) for label, n in (
        ("TODAY", gains.today), ("THIS WEEK", gains.week), ("THIS SEASON", gains.season),
        ("LAST SEASON", gains.last_season))])
    y = _strip(img, draw, y, [(label, f"{n:,}", TEXT) for label, n in (
        ("3V3 WINS", s.wins_3v3), ("DUO WINS", s.wins_duo), ("SOLO WINS", s.wins_solo),
        ("BEST STREAK", s.streak), ("PRESTIGE", s.prestige))])
    y = _bars(img, draw, y, s.collection)

    step = (INNER - 4 * GUTTER) / 5
    for i, b in enumerate(top):
        x0 = int(M + i * (step + GUTTER))
        x1 = int(x0 + step)
        _paste_rounded(img, PANEL, (x0, y, x1, y + 180), 22)
        if face := _picture(art.get(str(b.id)), 92):
            img.paste(face, ((x0 + x1 - face.width) // 2, y + 16),
                      ImageChops.multiply(face.getchannel("A"), _rounded_mask(face.size, 18)))
        font = _shrink(draw, b.name, 21, int(step) - 20)
        _centered(draw, x0, x1, y + 134, [(_fit(draw, b.name, font, int(step) - 16), font, TEXT)])
        _centered(draw, x0, x1, y + 163, [(f"{b.trophies:,}", _font(22, bold=True), GOLD)])
    return _done(img)


def render_season_chart(name: str, seasons: list[tuple[str, int]]) -> BytesIO:
    """Trophies gained per season, oldest first. The last one is still running."""
    top, floor, height = 130, 470, 540
    img, draw = _canvas(height)
    font = _font(34, bold=True)
    draw.text((M, 62), _fit(draw, drawable(name, font), font, INNER), font=font, fill=TEXT, anchor="ls")
    draw.text((M, 94), "Trophies gained each season", font=_font(22), fill=DIM, anchor="ls")
    peak = max([abs(n) for _, n in seasons] + [1])
    step = INNER / max(1, len(seasons))
    bar = int(min(64, step - 14))
    for i, (label, n) in enumerate(seasons):
        x0, x1, now = int(M + i * step), int(M + (i + 1) * step), i == len(seasons) - 1
        tall = max(6, round((floor - top - 36) * abs(n) / peak))
        left = (x0 + x1 - bar) // 2
        colors = (TRACK, TRACK) if n == 0 else (RED, (150, 60, 60)) if n < 0 else (
            (GOLD, AMBER) if now else ((120, 150, 255), (88, 101, 242)))
        fill = _gradient((tall, bar), *colors).rotate(-90, expand=True)
        _paste_rounded(img, fill, (left, floor - tall, left + bar, floor), min(10, tall // 2))
        text = f"{n / 1000:.1f}k" if abs(n) >= 1000 else str(n)
        _centered(draw, x0, x1, floor - tall - 12, [(text, _shrink(draw, text, 22, int(step) - 4), TEXT)])
        _centered(draw, x0, x1, floor + 34, [(label, _font(21, bold=now), GOLD if now else DIM)])
    draw.rectangle((M, floor, W - M, floor + 2), fill=TRACK)
    return _done(img)
