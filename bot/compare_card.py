"""The /compare image: two players side by side (Pillow, no Discord)."""
from __future__ import annotations

from io import BytesIO
from typing import Mapping

from PIL import Image

from .clubs import ranked_tier
from .profile import Stats
from .profile_card import INNER, M, TRACK, W, _canvas, _done, _picture, _shrink
from .rank_card import DIM, GOLD, PANEL, TEXT, _centered, _fit, _font, _paste_rounded, _readable, _rounded_mask, drawable

ROW = 54
FACE = 132


def _best(s: Stats) -> str:
    tier = ranked_tier(s.best_ranked)
    return f"{tier[0].capitalize()} {tier[1]}".strip() if tier else "Unranked"


def compare_rows(a: Stats, b: Stats) -> list[tuple[str, str, str, int]]:
    """(label, left, right, who's ahead: -1 left, 1 right, 0 tied)"""
    def unlocked(s: Stats, what: str) -> int:
        return next((have for label, have, _ in s.collection if label == what), 0)

    numbers = [
        ("Trophies", a.trophies, b.trophies), ("Best trophies", a.best_trophies, b.best_trophies),
        ("Prestige", a.prestige, b.prestige), ("3v3 wins", a.wins_3v3, b.wins_3v3),
        ("Duo wins", a.wins_duo, b.wins_duo), ("Solo wins", a.wins_solo, b.wins_solo),
        ("Best win streak", a.streak, b.streak), ("Brawlers", len(a.brawlers), len(b.brawlers)),
        ("Power 11", unlocked(a, "Power 11"), unlocked(b, "Power 11")),
        ("Hypercharges", unlocked(a, "Hypercharges"), unlocked(b, "Hypercharges")),
        ("Hours played", a.hours, b.hours),
    ]
    rows = [(label, f"{x:,}", f"{y:,}", (y > x) - (x > y)) for label, x, y in numbers]
    left, right = (a.best_ranked or 0, a.best_elo), (b.best_ranked or 0, b.best_elo)
    rows.insert(2, ("Best rank", _best(a), _best(b), (right > left) - (left > right)))
    rows.insert(3, ("Ranked elo", f"{a.elo:,}", f"{b.elo:,}", (b.elo > a.elo) - (a.elo > b.elo)))
    return rows


def render_compare_card(a: Stats, b: Stats, art: tuple[Mapping[str, bytes | None], Mapping[str, bytes | None]]) -> BytesIO:
    rows = compare_rows(a, b)
    img, draw = _canvas(M + FACE + 92 + len(rows) * ROW + 20 + M)
    half = INNER // 2
    score = [sum(r[3] == side for r in rows) for side in (-1, 1)]
    for i, (s, pictures) in enumerate(zip((a, b), art)):
        cx, color = M + half // 2 + i * half, _readable(s.color)
        x0 = cx - FACE // 2 + (-40 if i == 0 else 40)
        _paste_rounded(img, color, (x0 - 5, M - 5, x0 + FACE + 5, M + FACE + 5), 32)
        icon = _picture(pictures.get("icon"), FACE) or Image.new("RGBA", (FACE, FACE), TRACK)
        img.paste(Image.alpha_composite(Image.new("RGBA", icon.size, TRACK), icon), (x0, M), _rounded_mask(icon.size, 28))
        font = _shrink(draw, drawable(s.name, _font(36, bold=True)), 36, half - 60)
        mid = x0 + FACE // 2
        _centered(draw, mid - half // 2, mid + half // 2, M + FACE + 48,
                  [(_fit(draw, drawable(s.name, font), font, half - 60), font, color)])
    big = _font(56, bold=True)
    _centered(draw, 0, W, M + FACE // 2 + 20, [
        (str(score[0]), big, GOLD if score[0] >= score[1] else TEXT), ("  :  ", big, DIM),
        (str(score[1]), big, GOLD if score[1] >= score[0] else TEXT)])

    y = M + FACE + 76
    _paste_rounded(img, PANEL, (M, y, W - M, y + len(rows) * ROW + 20), 22)
    for i, (label, left, right, ahead) in enumerate(rows):
        mid = y + 10 + i * ROW + ROW // 2
        if i:
            draw.line((M + 24, mid - ROW // 2, W - M - 24, mid - ROW // 2), fill=TRACK, width=1)
        draw.text((W // 2, mid), label, font=_font(22), fill=DIM, anchor="mm")
        for x, text, side, anchor in ((M + 32, left, -1, "lm"), (W - M - 32, right, 1, "rm")):
            draw.text((x, mid), text, font=_font(28, bold=True), fill=GOLD if ahead == side else TEXT, anchor=anchor)
    return _done(img)
