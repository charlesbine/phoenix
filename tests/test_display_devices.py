"""Device-scoped DisplayManager — rotation resolution and cheap mirror follow.

Exercises the manager's per-device logic directly (no real backend/hardware):
_collect_active overlays device_apps membership on the global app defs, and
_mirror_tick shows whatever the target device last displayed.
"""

from pathlib import Path

import pytest

from phoenix.db import AppDatabase, ConfigDatabase, DeviceDatabase
from phoenix.display import manager as manager_mod
from phoenix.display.manager import MIRROR_SLICE, DisplayManager


class FakeBackend:
    """Records what it was asked to show."""

    def __init__(self) -> None:
        self.shown: list[tuple[Path, int]] = []
        self.cleared = 0

    def display_image(self, image_path: Path, duration: int) -> None:
        self.shown.append((image_path, duration))

    def clear(self) -> None:
        self.cleared += 1


def _seed_apps(db: str) -> AppDatabase:
    adb = AppDatabase(db)
    adb.upsert("clock", priority=0, sort_order=5, active=True)
    adb.upsert("weather", priority=0, sort_order=1, active=True)
    adb.upsert("spotify", priority=0, sort_order=2, active=True)
    adb.upsert("news", priority=0, sort_order=3, active=False)  # rendered-stale/inactive
    return adb


def test_collect_active_uses_device_membership_and_overrides(tmp_path):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)
    ddb.create("apollo", "Apollo", "wled")

    # apollo shows clock (bumped priority), spotify, and news (which is inactive
    # globally so must be filtered). weather is not a member → excluded.
    ddb.set_app("apollo", "clock", enabled=True, priority=2, sort_order=9)
    ddb.set_app("apollo", "spotify", enabled=True, priority=0, sort_order=0)
    ddb.set_app("apollo", "news", enabled=True)
    ddb.set_app("apollo", "weather", enabled=False)  # member but disabled here

    dm = DisplayManager(FakeBackend(), app_db=adb, device_id="apollo", device_db=ddb)
    active = dm._collect_active()

    names = {a.name for a in active}
    assert names == {"clock", "spotify"}  # weather disabled, news inactive, weather excluded
    clock = next(a for a in active if a.name == "clock")
    assert clock.priority == 2 and clock.sort_order == 9  # per-device overrides win


def test_collect_active_includes_db_backed_live_apps(tmp_path):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)
    ddb.create("apollo", "Apollo", "wled")
    ddb.set_app("apollo", "audio_vu", enabled=True, priority=1, sort_order=0)

    dm = DisplayManager(FakeBackend(), app_db=adb, device_id="apollo", device_db=ddb)
    active = dm._collect_active()

    assert [a.name for a in active] == ["audio_vu"]
    assert active[0].runtime == "live_audio"
    assert active[0].pixlet_config["mode"] == "vu"


@pytest.mark.parametrize(
    ("pin", "show_now", "expected"),
    [("weather", None, "weather"), ("news", None, "clock"), ("weather", "spotify", "spotify")],
)
def test_single_mode_uses_selected_app_with_fallback_and_show_now(
    tmp_path, monkeypatch, pin, show_now, expected,
):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)
    ddb.create("desk", "Desk", "web", layout_mode="single", single_app=pin)
    for idx, name in enumerate(("clock", "weather", "spotify", "news")):
        ddb.set_app("desk", name, enabled=True, sort_order=idx)

    dm = DisplayManager(FakeBackend(), app_db=adb, device_id="desk", device_db=ddb)
    monkeypatch.setattr(dm, "_check_show_now", lambda: adb.get(show_now) if show_now else None)
    monkeypatch.setattr(dm, "_check_notifications", lambda: None)
    monkeypatch.setattr(manager_mod, "PlaylistDatabase", lambda: type(
        "Playlist", (), {"get_active_playlist": lambda self: {"name": "Scheduled", "app_names": ["clock"]}},
    )())

    class Played(Exception):
        pass

    def display(app, interval):
        assert app.name == expected
        raise Played

    monkeypatch.setattr(dm, "_display_app", display)
    with pytest.raises(Played):
        dm.run()


def test_spectrogram_bar_width_controls_live_band_count():
    assert manager_mod._audio_band_count("spectrogram", {"bar_width": "2"}) == 32
    assert manager_mod._audio_band_count("spectrogram", {"bar_width": "1"}) == 64
    assert manager_mod._audio_band_count("spectrogram", {"bar_width": "3"}) == 32
    assert manager_mod._audio_band_count("bars", {"bar_width": "2", "bar_spacing": "solid"}) == 32
    assert manager_mod._audio_band_count("bars", {"bar_width": "2", "bar_spacing": "separated"}) == 21


def test_audio_analyzer_kwargs_are_db_configurable_without_frequency_shift():
    bars = manager_mod._analyzer_kwargs("bars", {"floor_db": "-50", "noise_gate": "0.12"})
    spectrogram = manager_mod._analyzer_kwargs("spectrogram", {})

    assert bars["floor_db"] == -50.0
    assert bars["noise_gate"] == 0.12
    assert spectrogram["floor_db"] == -66.0
    assert spectrogram["noise_gate"] == 0.02
    assert spectrogram["tilt"] == 4.5
    assert spectrogram["gain_db"] == 10.0
    assert spectrogram["onset_boost"] == 1.4


def test_global_mode_ignores_devices(tmp_path):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    adb.upsert("weather", enabled=False)  # globally disabled

    dm = DisplayManager(
        FakeBackend(),
        app_db=adb,
        config_db=ConfigDatabase(db),
        device_db=DeviceDatabase(db),
        device_id=None,
    )
    names = {a.name for a in dm._collect_active()}
    # global rotation = enabled AND active: clock + spotify (weather off, news inactive)
    assert names == {"clock", "spotify"}


def test_mirror_tick_follows_target_sentinel(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)

    # Redirect the sentinel + output lookups into tmp so we touch no real files.
    sentinel = tmp_path / "current_app__main.txt"
    sentinel.write_text("clock")
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    (outputs / "clock.webp").write_bytes(b"webp")

    monkeypatch.setattr(manager_mod, "current_app_file", lambda dev=None: sentinel)
    monkeypatch.setattr(manager_mod, "output_path", lambda name: outputs / f"{name}.webp")

    backend = FakeBackend()
    dm = DisplayManager(backend, app_db=adb, device_id="mirror", device_db=ddb)
    dm._mirror_tick("main")

    assert backend.shown == [(outputs / "clock.webp", MIRROR_SLICE)]


def test_mirror_tick_waits_when_target_idle(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    missing = tmp_path / "nope.txt"  # target hasn't shown anything yet
    monkeypatch.setattr(manager_mod, "current_app_file", lambda dev=None: missing)
    monkeypatch.setattr(manager_mod, "time", type("T", (), {"sleep": staticmethod(lambda s: None)}))

    backend = FakeBackend()
    dm = DisplayManager(backend, app_db=adb, device_id="mirror", device_db=DeviceDatabase(db))
    dm._mirror_tick("main")

    assert backend.shown == []  # nothing to mirror yet


def test_empty_rotation_clears_per_device_display_state(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)
    ddb.create("apollo", "Apollo", "wled")

    data_dir = tmp_path / "data"
    monkeypatch.setattr(manager_mod, "DATA_DIR", data_dir)
    monkeypatch.setattr(manager_mod, "current_app_file", lambda dev=None: data_dir / "output" / f"current_app__{dev}.txt")
    monkeypatch.setattr(manager_mod, "current_display_file", lambda dev=None: data_dir / "output" / f"current_display__{dev}.webp")

    backend = FakeBackend()
    dm = DisplayManager(backend, app_db=adb, device_id="apollo", device_db=ddb)
    dm._clear_display_state()

    assert backend.cleared == 1
    assert (data_dir / "output" / "current_app.txt").read_text() == ""
    assert (data_dir / "output" / "current_app__apollo.txt").read_text() == ""
    assert (data_dir / "output" / "current_display__apollo.webp").exists()


def test_legacy_content_mode_does_not_bypass_empty_rotation(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    ddb = DeviceDatabase(db)
    ddb.create("apollo", "Apollo", "wled", content_mode="nowplaying")

    data_dir = tmp_path / "data"
    monkeypatch.setattr(manager_mod, "DATA_DIR", data_dir)
    monkeypatch.setattr(manager_mod, "current_app_file", lambda dev=None: data_dir / "output" / f"current_app__{dev}.txt")
    monkeypatch.setattr(manager_mod, "current_display_file", lambda dev=None: data_dir / "output" / f"current_display__{dev}.webp")

    class StopLoop(Exception):
        pass

    monkeypatch.setattr(manager_mod.time, "sleep", lambda _seconds: (_ for _ in ()).throw(StopLoop()))

    backend = FakeBackend()
    dm = DisplayManager(backend, app_db=adb, device_id="apollo", device_db=ddb)
    with pytest.raises(StopLoop):
        dm.run()

    assert backend.cleared == 1
    assert (data_dir / "output" / "current_app__apollo.txt").read_text() == ""


def test_show_now_accepts_live_app_without_rendered_output(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    adb = _seed_apps(db)
    show_file = tmp_path / "show_now__apollo.txt"
    show_file.write_text("nowplaying")

    monkeypatch.setattr(manager_mod, "show_now_file", lambda dev=None: show_file)

    dm = DisplayManager(FakeBackend(), app_db=adb, device_id="apollo", device_db=DeviceDatabase(db))
    app = dm._check_show_now()

    assert app is not None
    assert app.name == "nowplaying"
    assert app.runtime == "live_nowplaying"


def test_wifi_disable_clears_only_wifi_frames_and_blocks_queued_render(tmp_path, monkeypatch):
    from phoenix import paths, render
    from phoenix.display import web
    from phoenix.service import PhoenixService
    from phoenix.settings import Settings

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(web, "WEB_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(manager_mod, "DATA_DIR", tmp_path)
    paths.ensure_dirs()
    db = str(tmp_path / "test.db")
    adb, ddb = AppDatabase(db), DeviceDatabase(db)
    settings = Settings(_env_file=None)
    svc = PhoenixService(settings, adb, ConfigDatabase(db))
    svc.create_app("wifi_qr")
    ddb.create("desk", "Desk", "wled")
    ddb.set_app("desk", "wifi_qr", enabled=True)
    dm = DisplayManager(FakeBackend(), app_db=adb, device_id="desk", device_db=ddb)
    assert [a.name for a in dm._collect_active()] == ["wifi_qr"]
    path = paths.output_path("wifi_qr")
    path.write_bytes(b"qr")
    dm._write_sentinels("wifi_qr", path)
    paths.current_app_file("other").write_text("clock")
    paths.current_display_file("other").write_bytes(b"clock")
    for device in (None, "desk"):
        assert paths.current_display_file(device).read_bytes() == b"qr"
    svc.disable_app("wifi_qr")
    assert dm._collect_active() == []
    for device in (None, "desk"):
        assert not paths.current_display_file(device).exists()
        assert not paths.current_app_file(device).read_text()
    assert paths.current_display_file("other").read_bytes() == b"clock"
    svc.delete_app("wifi_qr")
    render._render_one("wifi_qr", settings, adb, {"wifi_qr"})
    assert adb.get("wifi_qr") is None
    assert not path.exists()


def test_mirror_clears_wifi_when_target_stops(tmp_path, monkeypatch):
    from phoenix import paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "OUTPUTS_DIR", tmp_path)
    monkeypatch.setattr(manager_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(manager_mod, "MIRROR_SLICE", 0)
    (tmp_path / "output").mkdir()
    db = str(tmp_path / "test.db")
    backend = FakeBackend()
    dm = DisplayManager(backend, app_db=AppDatabase(db), config_db=ConfigDatabase(db),
                        device_id="mirror", device_db=DeviceDatabase(db))
    paths.current_app_file("desk").write_text("wifi_qr")
    paths.output_path("wifi_qr").write_bytes(b"qr")
    dm._mirror_tick("desk")
    assert backend.shown == [(paths.output_path("wifi_qr"), 0)]
    paths.output_path("wifi_qr").unlink()
    paths.current_display_file("desk").write_bytes(b"stale")
    dm._mirror_tick("desk")
    assert len(backend.shown) == 1
    assert backend.cleared == 1


def test_live_web_slot_drops_wifi_preview_before_mirroring(tmp_path, monkeypatch):
    from phoenix import paths
    from phoenix.display import web
    from phoenix.service import PhoenixService
    from phoenix.settings import Settings

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(web, "WEB_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(manager_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(manager_mod, "MIRROR_SLICE", 0)
    paths.ensure_dirs()
    db = str(tmp_path / "test.db")
    adb, ddb = AppDatabase(db), DeviceDatabase(db)
    svc = PhoenixService(Settings(_env_file=None), adb, ConfigDatabase(db))
    svc.create_app("wifi_qr")
    desk = DisplayManager(web.WebDisplayBackend("desk"), adb, svc.config_db, "desk", ddb)
    mirror = DisplayManager(FakeBackend(), adb, svc.config_db, "mirror", ddb)
    path = paths.output_path("wifi_qr")
    path.write_bytes(b"qr")
    desk.backend.display_image(path, 0)
    mirror._mirror_tick("desk")
    assert len(mirror.backend.shown) == 1
    desk._display_nowplaying_app("nowplaying", 0.001)
    for device in (None, "desk"):
        assert paths.current_app_file(device).read_text() == "nowplaying"
        assert not paths.current_display_file(device).exists()
    svc.disable_app("wifi_qr")
    mirror._mirror_tick("desk")
    assert len(mirror.backend.shown) == 1
    assert mirror.backend.cleared == 1


def test_other_panel_cannot_publish_wifi_between_frame_and_marker(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from fcntl import LOCK_NB
    from threading import Event

    from phoenix import paths, render
    from phoenix.display import web
    from phoenix.service import PhoenixService
    from phoenix.settings import Settings

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(web, "WEB_OUTPUT_DIR", tmp_path / "output")
    paths.ensure_dirs()
    db = str(tmp_path / "test.db")
    svc = PhoenixService(Settings(_env_file=None), AppDatabase(db), ConfigDatabase(db))
    svc.create_app("wifi_qr")
    qr, clock = paths.output_path("wifi_qr"), paths.output_path("clock")
    qr.write_bytes(b"synthetic-qr")
    clock.write_bytes(b"clock")

    # Pause the clock writer after copying the shared frame. The QR writer
    # must encounter contention before it can replace that frame.
    copied, attempted = Event(), Event()
    copy, flock = web.shutil.copy, render.flock

    def pause_clock(src, dst):
        result = copy(src, dst)
        if src == clock and dst == paths.current_display_file():
            copied.set()
            assert attempted.wait(5)
        return result

    def probe_lock(file, flags):
        try:
            flock(file, flags | LOCK_NB)
        except BlockingIOError:
            attempted.set()
            flock(file, flags)

    monkeypatch.setattr(web.shutil, "copy", pause_clock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(web.record_display, "clock", clock, "wall")
        assert copied.wait(5)
        monkeypatch.setattr(render, "flock", probe_lock)
        second = pool.submit(web.record_display, "wifi_qr", qr, "desk")
        second.add_done_callback(lambda _: attempted.set())
        first.result(timeout=10)
        second.result(timeout=10)

    svc.disable_app("wifi_qr")
    assert not paths.current_display_file().exists()
    assert not paths.current_display_file("desk").exists()
    assert paths.current_display_file("wall").read_bytes() == b"clock"


def test_mirror_cannot_relabel_a_new_wifi_frame(tmp_path, monkeypatch):
    from phoenix import paths
    from phoenix.display import web

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(web, "WEB_OUTPUT_DIR", tmp_path / "output")
    paths.ensure_dirs()
    fallback = paths.current_display_file("desk")
    qr = paths.output_path("wifi_qr")
    qr.write_bytes(b"synthetic-qr")
    web.record_display("wifi_qr", qr, "desk")
    web.record_display("nowplaying", fallback, "mirror")
    assert paths.current_app_file().read_text() == "wifi_qr"
    assert not paths.current_display_file("mirror").exists()
