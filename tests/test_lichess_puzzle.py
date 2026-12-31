import json

import pytest
from PIL import Image

from phoenix.apps import lichess_puzzle
from phoenix.cache import CacheResponse
from phoenix.models import DataIngressError
from phoenix.settings import Settings


def puzzle(pgn="e4 e5 Nf3"):
    return json.dumps({
        "game": {"pgn": pgn},
        "puzzle": {"initialPly": 2, "lastMove": "g1f3", "solution": ["b8c6"]},
    }).encode()


def test_plays_final_ply_not_solution_and_orients_for_player(monkeypatch):
    def fetch(url, ttl):
        assert url == "https://lichess.org/api/puzzle/daily"
        assert ttl == 3600
        return CacheResponse(200, puzzle(), "application/json", 0)

    monkeypatch.setattr(lichess_puzzle, "cache_get_meta", fetch)
    settings = Settings(_env_file=None)
    auto = lichess_puzzle.prepare(settings, {})
    pieces, turn, bottom, highlights = auto.inputs
    assert pieces["f3"] == "N" and "g1" not in pieces
    assert pieces["b8"] == "n" and "c6" not in pieces
    assert turn == bottom == "black"
    assert highlights == ("g1", "f3")
    fixed = lichess_puzzle.prepare(settings, {"orientation": "white"})
    assert fixed.inputs == (pieces, "black", "white", highlights)


def test_castling_capture_check_and_en_passant():
    pieces, turn = lichess_puzzle._position("e4 e5 Nf3 Nc6 Bc4 Bc5 O-O Nf6 d3 O-O")
    assert turn == "white"
    assert [pieces[s] for s in ("g1", "f1", "g8", "f8")] == ["K", "R", "k", "r"]
    assert not {"e1", "h1", "e8", "h8"}.intersection(pieces)
    pieces, turn = lichess_puzzle._position(
        "1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5 Qg5 5. Nxf7 Qxg2 6. Rf1 Qxe4+ *"
    )
    assert turn == "white"
    assert pieces["e4"] == "q" and "g2" not in pieces
    pieces, turn = lichess_puzzle._position("e4 a5 e5 d5 exd6")
    assert turn == "black"
    assert pieces["d6"] == "P" and "d5" not in pieces and "e5" not in pieces


def test_board_flips_but_side_to_move_does_not(tmp_path, monkeypatch):
    response = CacheResponse(200, puzzle(), "application/json", 0)
    monkeypatch.setattr(lichess_puzzle, "cache_get_meta", lambda *a, **kw: response)
    settings = Settings(_env_file=None, magnification=2)
    output, large = tmp_path / "puzzle.webp", tmp_path / "big.webp"
    lichess_puzzle.render(settings, {}, output, large)
    with Image.open(output) as image, Image.open(large) as preview:
        assert image.size == (64, 64)
        assert preview.size == (128, 128)
        assert image.resize(preview.size, Image.Resampling.NEAREST).tobytes() == preview.tobytes()
        label = image.crop((0, 0, 64, 8))
        # From Black's perspective f3 is the third file and third rank from top left.
        knight = image.crop((18, 22, 25, 29))
        assert (255, 255, 255) in set(knight.get_flattened_data())
    lichess_puzzle.render(settings, {"orientation": "white"}, output, large)
    with Image.open(output) as image:
        assert image.crop((0, 0, 64, 8)) == label
        assert image.crop((39, 43, 46, 50)) == knight


@pytest.mark.parametrize("status,body,stale", [
    (429, b"", False), (200, puzzle(), True), (200, b"bad json", False),
    (200, b"{}", False), (200, puzzle(""), False), (200, puzzle("e4 e5 e5"), False),
])
def test_failed_refresh_never_writes_a_partial_game(monkeypatch, tmp_path, status, body, stale):
    response = CacheResponse(status, body, "application/json", 0, stale=stale)
    monkeypatch.setattr(lichess_puzzle, "cache_get_meta", lambda *a, **kw: response)
    output, large = tmp_path / "puzzle.webp", tmp_path / "big.webp"
    output.write_bytes(b"previous")
    with pytest.raises(DataIngressError):
        lichess_puzzle.render(Settings(_env_file=None), {}, output, large)
    assert output.read_bytes() == b"previous" and not large.exists()
