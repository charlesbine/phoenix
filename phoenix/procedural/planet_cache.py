"""Persistent library of generated planets shared by both planet applets."""

import hashlib
import inspect
import json
import logging
import random
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from time import time
from typing import Any

from phoenix.paths import DATA_DIR
from phoenix.procedural.pixel_planet import PLANET_TYPES, generate_planet_gif

logger = logging.getLogger(__name__)

CACHE_DIR = DATA_DIR / "planets"
CACHE_VERSION = 1  # Bump when generation changes the appearance or timing of a GIF.
MAX_ANIMATIONS = 256
MAX_GIF_BYTES = 256 * 1024 * 1024
GENERATION_INTERVAL = 60 * 60
_GENERATOR_SIGNATURE = inspect.signature(generate_planet_gif)


@dataclass(frozen=True)
class PlanetAnimation:
    planet_type: str
    seed: int
    gif: bytes


@contextmanager
def _open_library() -> Iterator[sqlite3.Connection]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / "library.lock").open("a") as lock:
        # A scheduled render and a manual preview can run in different processes.
        # Serialize selection and generation so they cannot both claim the same slot.
        flock(lock, LOCK_EX)
        with closing(sqlite3.connect(CACHE_DIR / "library.db")) as db:
            db.row_factory = sqlite3.Row
            # Allow SQLite metadata and pages alongside the GIF payload budget.
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            max_pages = (MAX_GIF_BYTES + 16 * 1024 * 1024) // page_size
            db.execute(f"PRAGMA max_page_count = {max_pages}")
            db.execute("""
                CREATE TABLE IF NOT EXISTS planets (
                    profile TEXT NOT NULL,
                    planet_type TEXT NOT NULL,
                    seed TEXT NOT NULL,
                    gif BLOB NOT NULL,
                    created_at REAL NOT NULL,
                    last_used REAL NOT NULL,
                    PRIMARY KEY (profile, planet_type, seed)
                )
            """)
            yield db


def _find(
    db: sqlite3.Connection, profile: str, planet_type: str | None, seed: int | None,
) -> sqlite3.Row | None:
    seed_text = str(seed) if seed is not None else None
    return db.execute("""
        SELECT planet_type, seed, gif FROM planets
        WHERE profile = ? AND (? IS NULL OR planet_type = ?) AND (? IS NULL OR seed = ?)
        ORDER BY last_used, created_at, planet_type, seed
        LIMIT 1
    """, (profile, planet_type, planet_type, seed_text, seed_text)).fetchone()


def _reuse(db: sqlite3.Connection, profile: str, row: sqlite3.Row) -> PlanetAnimation:
    try:
        with db:
            db.execute("""
                UPDATE planets SET last_used = ?
                WHERE profile = ? AND planet_type = ? AND seed = ?
            """, (time(), profile, row["planet_type"], row["seed"]))
    except sqlite3.Error as error:
        logger.warning("Could not update planet library: %s", error)
    logger.info("Reusing cached %s planet", row["planet_type"])
    return PlanetAnimation(row["planet_type"], int(row["seed"]), row["gif"])


def _store(db: sqlite3.Connection, profile: str, animation: PlanetAnimation) -> None:
    if len(animation.gif) > MAX_GIF_BYTES:
        return
    timestamp = time()
    with db:
        db.execute("""
            DELETE FROM planets WHERE rowid IN (
                SELECT rowid FROM (
                    SELECT rowid,
                        row_number() OVER (ORDER BY last_used DESC, rowid DESC) AS position,
                        sum(length(gif)) OVER (ORDER BY last_used DESC, rowid DESC) AS bytes
                    FROM planets
                )
                WHERE position >= ? OR bytes > ?
            )
        """, (MAX_ANIMATIONS, MAX_GIF_BYTES - len(animation.gif)))
        db.execute("""
            INSERT INTO planets VALUES (?, ?, ?, ?, ?, ?)
        """, (profile, animation.planet_type, str(animation.seed), animation.gif, timestamp, timestamp))


def planet_animation(
    planet_type: str | None = None,
    seed: int | None = None,
    *,
    generate: Callable[..., bytes] = generate_planet_gif,
    **options: Any,
) -> PlanetAnimation:
    """Select a compatible planet, or generate one when the library is due."""
    arguments = _GENERATOR_SIGNATURE.bind(planet_type, seed, **options)
    arguments.apply_defaults()
    inputs = dict(arguments.arguments)
    del inputs["planet_type"], inputs["seed"]
    # The Pixlet preprocessor and Python applet arrive here with the same
    # effective defaults even when one supplies the light origin explicitly.
    inputs["light_origin"] = inputs["light_origin"] or (0.39, 0.7)
    profile = hashlib.sha256(json.dumps([CACHE_VERSION, inputs], sort_keys=True).encode()).hexdigest()
    pinned = planet_type is not None and seed is not None

    with ExitStack() as stack:
        try:
            db = stack.enter_context(_open_library())
            cached = _find(db, profile, planet_type, seed)
            if cached is not None:
                last_generated = db.execute("SELECT max(created_at) FROM planets").fetchone()[0]
                if pinned or time() - last_generated < GENERATION_INTERVAL:
                    return _reuse(db, profile, cached)

        except (OSError, sqlite3.Error) as error:
            logger.warning("Could not read planet library: %s", error)
            db = None

        selected_type = planet_type if planet_type is not None else random.choice(tuple(PLANET_TYPES))
        selected_seed = seed if seed is not None else random.randint(1, 99_999)
        if db is not None:
            try:
                existing = _find(db, profile, selected_type, selected_seed)
                if existing is not None:
                    return _reuse(db, profile, existing)
            except sqlite3.Error as error:
                logger.warning("Could not read planet library: %s", error)
                db = None

        logger.info("Generating new %s planet", selected_type)
        animation = PlanetAnimation(
            selected_type, selected_seed,
            generate(planet_type=selected_type, seed=selected_seed, **inputs),
        )
        if db is not None:
            try:
                _store(db, profile, animation)
            except sqlite3.Error as error:
                logger.warning("Could not store planet in library: %s", error)
        return animation
