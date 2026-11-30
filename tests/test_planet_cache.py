import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count

import pytest

from phoenix.apps import procedural_planet
from phoenix.preprocessors import pixel_planet
from phoenix.procedural import planet_cache
from phoenix.settings import Settings


@pytest.fixture
def library(tmp_path, monkeypatch):
    path = tmp_path / "planets"
    monkeypatch.setattr(planet_cache, "CACHE_DIR", path)
    return path


def test_applets_share_compatible_generations(library, tmp_path, monkeypatch):
    calls = []

    def generate(**options):
        calls.append(options)
        return b"shared animation"

    monkeypatch.setattr(procedural_planet, "generate_planet_gif", generate)
    monkeypatch.setattr(pixel_planet, "planet_animation", lambda: planet_cache.planet_animation(generate=generate))
    monkeypatch.setattr(pixel_planet.random, "random", lambda: 0)
    monkeypatch.setattr(pixel_planet, "data_path", lambda _: tmp_path / "pixel_planet.json")
    settings = Settings(_env_file=None)
    first = procedural_planet.prepare(settings, {})
    pixel_planet.run(settings)
    last = procedural_planet.prepare(settings, {})
    assert len(calls) == 1
    assert first.inputs == last.inputs
    payload = json.loads((tmp_path / "pixel_planet.json").read_text())
    assert base64.b64decode(payload["image"]) == b"shared animation"

    custom = procedural_planet.prepare(settings, {"time_speed": "0.2"})
    assert len(calls) == 2
    assert calls[-1]["time_speed"] == 0.2
    assert custom.inputs == first.inputs  # The stub emits the same pixels for both profiles.


def test_random_refresh_rotates_cached_entries_and_only_generates_when_due(library, monkeypatch):
    now = 0
    monkeypatch.setattr(planet_cache, "time", lambda: now)
    monkeypatch.setattr(planet_cache.random, "choice", lambda _: "ice")
    monkeypatch.setattr(planet_cache.random, "randint", lambda *_: 3)
    calls = []

    def generate(**options):
        calls.append(options["seed"])
        return bytes([options["seed"]])

    assert planet_cache.planet_animation("ice", 1, generate=generate).seed == 1
    now = 1
    assert planet_cache.planet_animation("ice", 2, generate=generate).seed == 2
    now = 1300
    assert planet_cache.planet_animation(generate=generate).seed == 1
    now = 2400
    assert planet_cache.planet_animation(generate=generate).seed == 2
    assert calls == [1, 2]

    now = planet_cache.GENERATION_INTERVAL + 1
    assert planet_cache.planet_animation(generate=generate).seed == 3
    now += 1
    assert planet_cache.planet_animation(generate=generate).seed == 1
    assert planet_cache.planet_animation("ice", 3, generate=generate).seed == 3
    assert calls == [1, 2, 3]


@pytest.mark.parametrize(("count_limit", "byte_limit"), [(2, 100), (10, 10)])
def test_library_evicts_least_recently_shown_entries(library, monkeypatch, count_limit, byte_limit):
    clock = count()
    monkeypatch.setattr(planet_cache, "time", lambda: next(clock))
    monkeypatch.setattr(planet_cache, "MAX_ANIMATIONS", count_limit)
    monkeypatch.setattr(planet_cache, "MAX_GIF_BYTES", byte_limit)
    calls = []

    def generate(**options):
        calls.append(options["seed"])
        return b"x" * 5

    for seed in (1, 2, 1, 3):
        planet_cache.planet_animation("ice", seed, generate=generate)
    assert calls == [1, 2, 3]
    with closing(sqlite3.connect(library / "library.db")) as db:
        records = db.execute("SELECT seed, length(gif) FROM planets ORDER BY seed").fetchall()
    assert records == [("1", 5), ("3", 5)]


def test_concurrent_cold_requests_share_a_generation(library):
    calls = []

    def generate(**options):
        calls.append(options["seed"])
        return b"one generation"

    def request():
        return planet_cache.planet_animation(generate=generate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request)
        second = pool.submit(request)
        assert first.result() == second.result()
    assert len(calls) == 1


def test_cache_failure_still_returns_an_animation(library):
    library.write_text("Cache path is unavailable")
    result = planet_cache.planet_animation("lava", 9, generate=lambda **_: b"fresh")
    assert result.gif == b"fresh"
