"""Lichess daily puzzle, from the perspective of the player to move."""

import json
from functools import partial
from pathlib import Path

from pgn_read.core.parser import PGN
from PIL import Image, ImageDraw, ImageOps

from phoenix.cache import cache_get_meta
from phoenix.models import DataIngressError, PreparedRender
from phoenix.panel_render import FONT_3X5, draw_text, measure_text
from phoenix.settings import Settings

DAILY_URL = "https://lichess.org/api/puzzle/daily"
SETTINGS_SCHEMA = [
    {
        "type": "dropdown", "id": "orientation", "name": "Board orientation", "default": "auto",
        "options": [
            {"value": "auto", "display": "Side to move at bottom"},
            {"value": "white", "display": "White at bottom"},
            {"value": "black", "display": "Black at bottom"},
        ],
    },
]

# Five pixels across leaves a gutter on each side of a seven-pixel square.
PIECES = {
    "K": ("..#..", ".###.", "..#..", "#####", ".###.", "#####"),
    "Q": ("#.#.#", "#.#.#", "#####", ".###.", "..#..", "#####"),
    "R": ("#.#.#", "#####", ".###.", ".###.", ".###.", "#####"),
    "B": ("..#..", ".#.#.", ".###.", "..#..", ".###.", "#####"),
    "N": (".#.#.", ".####", "##.##", "#..##", "..###", ".####"),
    "P": (".....", "..#..", ".###.", ".###.", "..#..", ".###."),
}


def _position(pgn: str) -> tuple[dict[str, str], str]:
    # Lichess returns a main line of SAN moves without a result marker.
    # The last ply sets up the puzzle: play it, but never apply puzzle.solution.
    text = pgn.strip()
    if not text.endswith(("*", "1-0", "0-1", "1/2-1/2")):
        text += "\n*"
    game, = PGN().read_games(text)
    if not game.game_ok or not any(game.position_deltas):
        raise ValueError("Incomplete or illegal puzzle game")
    pieces = {square: piece.name for square, piece in game.piece_placement_data.items()}
    return pieces, "white" if game.active_color == "w" else "black"


def prepare(settings: Settings, config: dict[str, str]) -> PreparedRender:
    try:
        response = cache_get_meta(DAILY_URL, ttl=3600)
    except Exception as exc:
        raise DataIngressError("Could not reach Lichess") from exc
    if response.status_code != 200 or response.stale:
        raise DataIngressError("No fresh daily puzzle from Lichess")
    try:
        data = json.loads(response.body)
        pieces, turn = _position(data["game"]["pgn"])
        move = data["puzzle"].get("lastMove") or ""
        highlights = (move[:2], move[2:4])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise DataIngressError("Invalid Lichess daily puzzle") from exc

    orientation = config.get("orientation")
    bottom = orientation if orientation in ("white", "black") else turn
    inputs = (pieces, turn, bottom, highlights)
    return PreparedRender(inputs, partial(_write, settings, *inputs))


def render(settings: Settings, config: dict[str, str], output: Path, output_large: Path) -> None:
    prepare(settings, config).render(output, output_large)


def _write(
    settings: Settings, pieces: dict[str, str], turn: str, bottom: str,
    highlights: tuple[str, str], output: Path, output_large: Path,
) -> None:
    image = Image.new("RGB", (64, 64), "#0b1826")
    draw = ImageDraw.Draw(image)
    label = f"{turn.upper()} TO MOVE"
    x = (64 - measure_text(label, FONT_3X5)[0]) // 2
    draw_text(image, x, 1, label, (255, 216, 114))

    files, ranks = "abcdefgh", "87654321"
    if bottom == "black":
        files, ranks = files[::-1], ranks[::-1]
    for row, rank in enumerate(ranks):
        y = 8 + row * 7
        draw_text(image, 0, y + 1, rank, (123, 153, 170))
        for col, file in enumerate(files):
            x = 4 + col * 7
            square = file + rank
            colors = ("#d9b44f", "#c3973d") if square in highlights else ("#89b8bb", "#477487")
            draw.rectangle((x, y, x + 6, y + 6), fill=colors[(row + col) % 2])
            piece = pieces.get(square)
            if not piece:
                continue
            color = "#ffffff" if piece.isupper() else "#030915"
            for dy, line in enumerate(PIECES[piece.upper()]):
                for dx, pixel in enumerate(line):
                    if pixel == "#":
                        draw.point((x + 1 + dx, y + dy), fill=color)

    size = settings.render_width, settings.render_height
    image = ImageOps.pad(image, size, method=Image.Resampling.NEAREST)
    image.save(output, "WEBP", lossless=True)
    large = tuple(n * settings.magnification for n in size)
    image.resize(large, Image.Resampling.NEAREST).save(output_large, "WEBP", lossless=True)
