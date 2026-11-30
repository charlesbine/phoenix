from datetime import datetime, timedelta
from pathlib import Path

from phoenix import render
from phoenix.db import AppDatabase
from phoenix.models import AppConfig, PreparedRender
from phoenix.settings import Settings


def test_reuses_prepared_frames_and_recovers_missing_or_overwritten_output(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "ensure_dirs", lambda: None)
    monkeypatch.setattr(render, "output_path", lambda name: tmp_path / f"{name}.webp")
    monkeypatch.setattr(render, "output_path_large", lambda name: tmp_path / f"{name}.large.webp")
    db = AppDatabase(tmp_path / "frames.db")
    app = db.create("test_render")
    settings = Settings(_env_file=None)
    calls = []

    def write(native: Path, large: Path) -> None:
        calls.append(1)
        native.write_bytes(b"native")
        large.write_bytes(b"large")

    for inputs in ({"b": 1, "a": 2}, {"a": 2, "b": 1}, {"a": 2, "b": 2}):
        render._render_prepared(app, settings, db, PreparedRender(inputs, write))
    assert len(calls) == 2

    prepared = PreparedRender({"a": 2, "b": 2}, write)
    render.output_path_large(app.name).unlink()
    render._render_prepared(app, settings, db, prepared)
    render.output_path(app.name).write_bytes(b"manual preview")
    render._render_prepared(app, settings, db, prepared)
    assert len(calls) == 4

    render._render_prepared(app, settings.model_copy(update={"magnification": 9}), db, prepared)
    assert len(calls) == 5


def test_clock_refresh_aligns_to_the_next_displayed_minute():
    checked = datetime(2026, 11, 30, 2, 56, 58, 100)
    app = AppConfig(name="clock", last_updated=checked, refresh_interval=timedelta(seconds=30))
    assert render._next_render_at(app) == datetime(2026, 11, 30, 2, 57)
    assert render._next_render_at(app.model_copy(update={"refresh_interval": timedelta(minutes=5)})) == (
        checked + timedelta(minutes=5)
    )
