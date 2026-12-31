"""Render pipeline: scheduling loop and pixlet subprocess orchestration."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from fcntl import LOCK_EX, flock
from importlib import import_module
from pathlib import Path
from time import sleep
from zoneinfo import ZoneInfo

from PIL import Image

from phoenix.db import AppDatabase
from phoenix.models import AppConfig, AppStatus, PreparedRender, PreprocessorResult
from phoenix.node import code_version
from phoenix.paths import (
    APPS_DIR,
    app_type,
    ensure_dirs,
    output_path,
    output_path_large,
    python_app_path,
    star_path,
    static_app_path,
)
from phoenix.preprocessors import get_preprocessor
from phoenix.settings import Settings

logger = logging.getLogger(__name__)

MAX_TIME_BETWEEN_UPDATES = timedelta(seconds=30)
PIXLET_TIMEOUT_SECONDS = 60
PIXLET_CONFIG_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_PIXLET_ENV_KEYS = ("PATH", "HOME", "TZ", "LANG", "LC_ALL", "TMPDIR")


def validate_pixlet_config_keys(config: dict) -> dict[str, str]:
    """Validate pixlet_config keys to prevent CLI flag injection (e.g. leading '-')."""
    if not isinstance(config, dict):
        raise ValueError("pixlet_config must be a JSON object")
    cleaned: dict[str, str] = {}
    for key, value in config.items():
        if not isinstance(key, str) or PIXLET_CONFIG_KEY_RE.fullmatch(key) is None:
            raise ValueError(f"Invalid pixlet_config key: {key!r}")
        cleaned[key] = "" if value is None else str(value)
    return cleaned


def pixlet_subprocess_env() -> dict[str, str]:
    """Return a minimal environment for pixlet subprocesses without host secrets."""
    return {k: v for k, v in os.environ.items() if k in _PIXLET_ENV_KEYS}


def _is_panel(name: str) -> bool:
    return name.startswith("panel_")


def _render_dispatch(app: AppConfig, settings: Settings) -> None:
    """Render an app based on its type (star, python, static, or panel)."""
    import time as _time
    ensure_dirs()
    start = _time.perf_counter()

    if _is_panel(app.name):
        import json as _json
        from phoenix.paths import data_path

        logger.info("[%s] Rendering dashboard panel", app.name)
        panel_id = app.name.removeprefix("panel_")
        data_file = data_path(f"dashboard_panel_{panel_id}")
        if data_file.exists():
            try:
                panel_data = _json.loads(data_file.read_text())
            except Exception:
                panel_data = {"layout": "_error", "message": "Invalid data"}
        else:
            panel_data = {"layout": "_error", "message": "No data"}

        _render_panel(settings, panel_data, output_path(app.name), output_path_large(app.name))
        elapsed = _time.perf_counter() - start
        logger.info("[%s] Render complete (%.2fs)", app.name, elapsed)
        return

    kind = app_type(app.name)
    if kind == "star":
        logger.info("[%s] Rendering starlark applet", app.name)
        _run_pixlet(app, settings, large=False)
        _run_pixlet(app, settings, large=True)
    elif kind == "python":
        logger.info("[%s] Rendering python applet", app.name)
        _run_python_app(app, settings)
    elif kind == "static":
        logger.info("[%s] Copying static image", app.name)
        _copy_static_app(app, settings)
    else:
        raise ValueError(f"No .star, .py, or image file found for '{app.name}' in {APPS_DIR}")

    elapsed = _time.perf_counter() - start
    output_size = output_path(app.name).stat().st_size if output_path(app.name).exists() else 0
    logger.info("[%s] Render complete (%.2fs, %dKB)", app.name, elapsed, output_size // 1024)


def _render_panel(settings: Settings, data: dict, output: Path, output_large: Path) -> None:
    from phoenix.panel_render import render_panel_to_files

    render_panel_to_files(
        data, output, output_large,
        width=settings.render_width, height=settings.render_height,
        magnification=settings.magnification,
    )


@contextmanager
def _render_lock(name: str) -> Iterator[None]:
    ensure_dirs()
    with output_path(name).with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)
        yield


def preview_lock():
    """Serialize shared dashboard frames and markers with Wi-Fi render and cleanup."""
    return _render_lock("wifi_qr")


def _output_signature(outputs: tuple[Path, Path]) -> str | None:
    try:
        stats = [path.stat() for path in outputs]
    except FileNotFoundError:
        return None
    return json.dumps([(s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in stats])


def _render_prepared(
    app: AppConfig, settings: Settings, app_db: AppDatabase, prepared: PreparedRender,
) -> None:
    with _render_lock(app.name):
        outputs = output_path(app.name), output_path_large(app.name)
        if prepared.inputs is None:
            prepared.render(*outputs)
            return

        versioned_inputs = [
            code_version(), settings.render_width, settings.render_height,
            settings.magnification, prepared.inputs,
        ]
        key = hashlib.sha256(
            json.dumps(versioned_inputs, sort_keys=True, allow_nan=False).encode(),
        ).hexdigest()
        signature = _output_signature(outputs)
        if signature is not None and app_db.has_render(app.name, key, signature):
            logger.debug("[%s] Reusing unchanged render", app.name)
            return

        complete = prepared.render(*outputs)
        written = _output_signature(outputs)
        if complete is not False and written is not None and written != signature:
            app_db.record_render(app.name, key, written)


def _clean_health_reason(reason: str) -> str:
    """Keep health reasons single-line and compact for DB/UI display."""
    text = " ".join(str(reason or "").split())
    return text[:200]


def _record_health(
    app_db: AppDatabase,
    name: str,
    *,
    healthy: bool,
    reason: str = "",
    mark_updated: bool = False,
    refresh_started_at: datetime | None = None,
) -> None:
    now = datetime.now()
    fields: dict[str, object] = {
        "health_status": "healthy" if healthy else "unhealthy",
        "health_reason": "" if healthy else _clean_health_reason(reason),
        "health_checked_at": now,
    }
    if healthy:
        fields["last_healthy"] = now
    if mark_updated:
        fields["last_updated"] = refresh_started_at or now
    app_db.upsert(name, **fields)


def render_preview(name: str, settings: Settings) -> None:
    """Preview an app, respecting explicit opt-in for sensitive outputs."""
    with _render_lock(name):
        _render_preview(name, settings)


def _render_preview(name: str, settings: Settings) -> None:
    app_db = AppDatabase()
    existing = app_db.get(name)
    if name == "wifi_qr" and not (existing and existing.enabled):
        raise ValueError("Enable wifi_qr before previewing guest credentials")
    if existing and existing.runtime == "live_matrix":
        from phoenix.db import DeviceDatabase
        from phoenix.procedural.matrix_rain import render_preview as render_matrix_preview

        ensure_dirs()
        local_time = (
            DeviceDatabase(app_db.path).get_display_settings().local_time()
            if name == "matrix_clock"
            else None
        )
        render_matrix_preview(
            config=existing.pixlet_config,
            output=output_path(name),
            output_large=output_path_large(name),
            magnification=settings.magnification,
            local_time=local_time,
        )
        _record_health(app_db, name, healthy=True, mark_updated=True)
        return
    if existing and existing.runtime.startswith("live_"):
        _record_health(app_db, name, healthy=True, mark_updated=True)
        return

    if _is_panel(name):
        from phoenix.preprocessors.dashboard_panel import run_panel
        panel_id = name.removeprefix("panel_")
        result = run_panel(panel_id, settings, db_path=app_db.path)
        if result.data is not None:
            app = AppConfig(name=name)
            try:
                _render_dispatch(app, settings)
            except Exception as exc:
                if existing is not None:
                    _record_health(app_db, name, healthy=False, reason=str(exc))
                raise
        if existing is not None:
            _record_health(app_db, name, healthy=result.healthy, reason=result.health_reason)
        return

    kind = app_type(name)
    if kind == "unknown":
        raise ValueError(f"No app file found for '{name}' in {APPS_DIR}")

    # Run preprocessor if one exists (needed for apps that depend on data files)
    preprocessor = get_preprocessor(name)
    pre_result: PreprocessorResult | None = None
    if preprocessor is not None:
        logger.info("[%s] Running preprocessor for preview", name)
        try:
            pre_result = preprocessor(settings)
        except Exception as exc:
            logger.warning("[%s] Preprocessor failed during preview, continuing anyway", name)
            pre_result = PreprocessorResult(None, AppStatus.ERROR, healthy=False, health_reason=str(exc))

    app = existing or AppConfig(name=name)
    try:
        _render_dispatch(app, settings)
    except Exception as exc:
        if existing is not None:
            _record_health(app_db, name, healthy=False, reason=str(exc))
        raise
    if existing is not None:
        if pre_result is not None and not pre_result.healthy:
            _record_health(app_db, name, healthy=False, reason=pre_result.health_reason)
        else:
            _record_health(app_db, name, healthy=True)


def _device_enabled_names(app_db: AppDatabase) -> set[str]:
    """App names enabled on at least one panel — rendered even if off globally."""
    try:
        from phoenix.db import DeviceDatabase

        return DeviceDatabase(app_db.path).enabled_app_names()
    except Exception:
        return set()


def run_app(
    name: str,
    settings: Settings,
    app_db: AppDatabase,
    device_enabled: set[str] | None = None,
) -> None:
    """Render a single app by name."""
    if name == "wifi_qr":
        # Serialize the opt-in check, output and health update with disable/delete.
        with _render_lock(name):
            if app_db.get(name) is not None:
                _run_app(name, settings, app_db, set())
    else:
        _run_app(name, settings, app_db, device_enabled)


def _run_app(
    name: str, settings: Settings, app_db: AppDatabase, device_enabled: set[str] | None,
) -> None:
    app = app_db.get(name)
    if app is None:
        raise ValueError(f"App '{name}' not found in database")

    if app.runtime.startswith("live_"):
        _record_health(app_db, name, healthy=True, mark_updated=True)
        return

    # An app is worth rendering if it's on globally OR enabled on any panel.
    if device_enabled is None:
        device_enabled = _device_enabled_names(app_db)
    if not app.enabled and name not in device_enabled:
        logger.debug("[%s] Skipping disabled app", name)
        return

    if not _is_panel(name):
        kind = app_type(name)
        if kind == "unknown":
            raise ValueError(f"No app file found for '{name}' in {APPS_DIR}")

    if name == "clock":
        started_at = datetime.now()
        zone = ZoneInfo(app.pixlet_config.get("timezone") or "America/New_York")
        display_time = started_at.astimezone(zone).strftime("%H:%M")
        render_app = app.model_copy(update={
            "pixlet_config": {**app.pixlet_config, "display_time": display_time},
        })
        _render_prepared(
            app, settings, app_db,
            PreparedRender(render_app.pixlet_config, lambda *_: _render_dispatch(render_app, settings)),
        )
        _record_health(app_db, name, healthy=True, mark_updated=True, refresh_started_at=started_at)
        return

    # Run preprocessor if one exists (panels use their own preprocessor)
    if _is_panel(name):
        from phoenix.preprocessors.dashboard_panel import run_panel
        panel_id = name.removeprefix("panel_")
        logger.info("[%s] Running panel preprocessor", name)
        try:
            result = run_panel(panel_id, settings, db_path=app_db.path)
        except Exception as exc:
            logger.exception("[%s] Panel preprocessor failed", name)
            result = PreprocessorResult(
                None,
                AppStatus.ERROR,
                healthy=False,
                health_reason=f"Panel preprocessor failed: {exc}",
            )
        _handle_preprocessor_result(name, result, app_db)
        if result.status in (AppStatus.DISABLE, AppStatus.SKIP, AppStatus.ERROR):
            return
        if result.data is None and not result.healthy:
            _record_health(app_db, name, healthy=False, reason=result.health_reason, mark_updated=True)
            return
        try:
            _render_prepared(app, settings, app_db, PreparedRender(
                result.data,
                lambda output, large: _render_panel(settings, result.data, output, large),
            ))
        except Exception as exc:
            _record_health(app_db, name, healthy=False, reason=str(exc), mark_updated=True)
            raise
        _record_health(
            app_db,
            name,
            healthy=result.healthy,
            reason=result.health_reason,
            mark_updated=True,
        )
        return

    # Python apps handle their own data fetching — skip preprocessor
    preprocessor = get_preprocessor(name) if app_type(name) != "python" else None
    pre_result: PreprocessorResult | None = None
    if preprocessor is not None:
        logger.info("[%s] Running preprocessor", name)
        try:
            pre_result = preprocessor(settings)
            assert isinstance(pre_result, PreprocessorResult)
            logger.debug("[%s] Preprocessor: status=%s, priority=%s", name, pre_result.status, pre_result.priority)
        except Exception as exc:
            logger.exception("[%s] Preprocessor failed", name)
            pre_result = PreprocessorResult(
                None,
                AppStatus.ERROR,
                healthy=False,
                health_reason=f"Preprocessor failed: {exc}",
            )

        _handle_preprocessor_result(name, pre_result, app_db)
        if pre_result.status in (AppStatus.DISABLE, AppStatus.SKIP, AppStatus.ERROR):
            return

    try:
        prepare = None
        if app_type(name) == "python":
            prepare = getattr(import_module(f"phoenix.apps.{name}"), "prepare", None)
        if prepare is None:
            _render_dispatch(app, settings)
        else:
            _render_prepared(app, settings, app_db, prepare(settings, app.pixlet_config))
    except Exception as exc:
        _record_health(app_db, name, healthy=False, reason=str(exc), mark_updated=True)
        raise

    if pre_result is not None:
        _record_health(
            app_db,
            name,
            healthy=pre_result.healthy,
            reason=pre_result.health_reason,
            mark_updated=True,
        )
    else:
        _record_health(app_db, name, healthy=True, mark_updated=True)


def _check_pixlet() -> None:
    """Verify pixlet is installed and accessible."""
    if shutil.which("pixlet") is None:
        raise RuntimeError(
            "pixlet not found on PATH. Install it from https://tidbyt.dev/docs/build/installing-pixlet"
        )


def _next_render_at(app: AppConfig) -> datetime:
    if app.last_updated is None:
        return datetime.min
    if app.name == "clock" and app.refresh_interval <= timedelta(minutes=1):
        return app.last_updated.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return app.last_updated + app.refresh_interval


def _is_due(app: AppConfig) -> bool:
    """Check if an app is due for re-rendering."""
    return datetime.now() >= _next_render_at(app)


def _render_one(
    name: str,
    settings: Settings,
    app_db: AppDatabase,
    device_enabled: set[str] | None = None,
) -> None:
    """Render a single app with error handling."""
    try:
        run_app(name, settings, app_db, device_enabled)
    except Exception as exc:
        logger.exception("[%s] Render failed", name)
        # Wi-Fi health was recorded under the lock. A later upsert could
        # recreate a deleted app with enabled=True.
        if name != "wifi_qr":
            _record_health(app_db, name, healthy=False, reason=str(exc), mark_updated=True)


def run_all_apps(settings: Settings, app_db: AppDatabase) -> None:
    """Continuous rendering loop. Renders due apps in parallel across available cores."""
    from concurrent.futures import ThreadPoolExecutor
    import os

    _check_pixlet()
    ensure_dirs()

    max_workers = settings.render_workers or min(os.cpu_count() or 2, 4)
    logger.info("Renderer starting with %d workers", max_workers)

    app_db.mark_all_stale()
    logger.info("Marked all apps stale — will re-render on first pass")

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        while True:
            # Render the union of globally-enabled apps and everything enabled on
            # a panel, so per-device rotations always have fresh output.
            device_enabled = _device_enabled_names(app_db)
            apps = [a for a in app_db.list_apps() if a.enabled or a.name in device_enabled]
            if not apps:
                logger.warning("No enabled apps found, waiting...")
                sleep(MAX_TIME_BETWEEN_UPDATES.total_seconds())
                continue

            # Find all apps that are due for rendering
            due = [a for a in apps if _is_due(a)]

            if not due:
                # Sleep until the next app is due
                next_render = min(map(_next_render_at, apps))
                wait = (next_render - datetime.now()).total_seconds()
                wait = min(max(wait, 0.5), MAX_TIME_BETWEEN_UPDATES.total_seconds())
                sleep(wait)
                continue

            # Sort by priority (high first), then by staleness (most overdue first)
            due.sort(key=lambda a: (-a.priority, a.last_updated or datetime.min))

            logger.info("Rendering %d due apps: %s", len(due), [a.name for a in due])

            # Submit all due apps to the thread pool
            futures = {
                pool.submit(_render_one, a.name, settings, app_db, device_enabled): a.name
                for a in due
            }

            # Wait for all to complete
            for future in futures:
                future.result()  # propagates exceptions if any

            # Brief pause before next check
            sleep(1)


def _handle_preprocessor_result(name: str, result: PreprocessorResult, app_db: AppDatabase) -> None:
    """Update app state based on preprocessor result."""
    if result.status == AppStatus.DISABLE:
        logger.warning("[%s] Preprocessor returned %s, disabling", name, result.status)
        app_db.upsert(name, enabled=False, priority=0)
    elif result.status == AppStatus.ERROR:
        logger.warning("[%s] Preprocessor returned error, marking unhealthy", name)
        app_db.upsert(name, priority=0)
        _record_health(
            app_db,
            name,
            healthy=False,
            reason=result.health_reason or "Preprocessor error",
            mark_updated=True,
        )

    if result.status in (AppStatus.DISABLE, AppStatus.SKIP, AppStatus.ERROR):
        if result.status == AppStatus.SKIP:
            _record_health(
                app_db,
                name,
                healthy=result.healthy,
                reason=result.health_reason,
                mark_updated=True,
            )
        # Clean up old output files
        for path in (output_path(name), output_path_large(name)):
            if path.exists():
                logger.info("[%s] Removing stale output: %s", name, path.name)
                path.unlink()
        return

    if result.status == AppStatus.PRIORITIZE:
        app_db.upsert(name, priority=result.priority)
    else:
        app_db.upsert(name, priority=0)


COMMUNITY_RENDER_HEIGHT = 32  # Tidbyt/tronbyt community apps target 64x32


def _center_on_canvas(webp_path: Path, canvas_width: int, canvas_height: int) -> None:
    """Center a half-height render onto the full canvas, in place.

    Handles both static and animated WebP files.
    """
    with Image.open(webp_path) as img:
        if getattr(img, "is_animated", False):
            from PIL import ImageSequence
            frames = []
            durations = []
            for frame in ImageSequence.Iterator(img):
                canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 255))
                f = frame.convert("RGBA")
                y_offset = (canvas_height - f.height) // 2
                canvas.paste(f, (0, y_offset))
                frames.append(canvas)
                durations.append(frame.info.get("duration", 100))
            if frames:
                frames[0].save(
                    webp_path, "WEBP", save_all=True, append_images=frames[1:],
                    duration=durations, loop=0,
                )
        else:
            canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 255))
            f = img.convert("RGBA")
            y_offset = (canvas_height - f.height) // 2
            canvas.paste(f, (0, y_offset))
            canvas.save(webp_path, "WEBP")


def _run_pixlet(app: AppConfig, settings: Settings, large: bool = False, star_override: Path | None = None) -> None:
    """Shell out to pixlet to render a Starlark app to .webp.

    Copies the .star file to a temp dir first as a workaround for a pixlet bug:
    https://discuss.tidbyt.com/t/strange-behavior-with-pixlet/6525

    Community apps (source="community") render at 64x32 then get centered on the
    full 64x64 canvas.
    """
    app_star = star_override or star_path(app.name)
    is_community = app.source == "community"

    # Community apps render at native Tidbyt height (32), then get centered
    render_height = COMMUNITY_RENDER_HEIGHT if is_community else settings.render_height

    with tempfile.TemporaryDirectory() as tmp:
        # If the .star lives in a subdirectory (community app with assets),
        # copy the entire directory so pixlet can resolve relative loads
        if app_star.parent.name != APPS_DIR.name:
            tmp_app_dir = Path(tmp) / app_star.parent.name
            shutil.copytree(app_star.parent, tmp_app_dir)
            tmp_star = str(tmp_app_dir / app_star.name)
        else:
            tmp_star = shutil.copy(app_star, tmp)

        if large:
            out = output_path_large(app.name)
        else:
            out = output_path(app.name)

        cmd = [
            "pixlet", "render", str(tmp_star),
            "-o", str(out),
            "-w", str(settings.render_width),
            "-t", str(render_height),
        ]
        if large:
            cmd.extend(["-m", str(settings.magnification)])

        validated_config = validate_pixlet_config_keys(app.pixlet_config)
        for key, value in validated_config.items():
            cmd.append(f"{key}={value}")

        logger.debug("[%s] pixlet: %s", app.name, " ".join(cmd))
        proc = subprocess.run(
            cmd,
            env=pixlet_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=PIXLET_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            logger.error("[%s] pixlet failed (rc=%d): %s", app.name, proc.returncode, proc.stderr)
            # Extract the useful part of stderr (last line of traceback usually has the error)
            stderr_lines = [line.strip() for line in proc.stderr.strip().splitlines() if line.strip()]
            detail = stderr_lines[-1] if stderr_lines else "unknown error"
            raise RuntimeError(f"[{app.name}] {detail}")

        # Center community apps on the full canvas
        if is_community and out.exists():
            if large:
                canvas_w = settings.render_width * settings.magnification
                canvas_h = settings.render_height * settings.magnification
            else:
                canvas_w = settings.render_width
                canvas_h = settings.render_height
            _center_on_canvas(out, canvas_w, canvas_h)


def _run_python_app(app: AppConfig, settings: Settings) -> None:
    """Run a Python applet that generates its own output.

    The Python file must define a render(settings, config, output, output_large) function.
    """
    mod_path = python_app_path(app.name)
    mod = import_module(f"phoenix.apps.{app.name}")

    render_fn = getattr(mod, "render", None)
    if render_fn is None:
        raise RuntimeError(f"[{app.name}] {mod_path} has no render() function")

    render_fn(
        settings=settings,
        config=app.pixlet_config,
        output=output_path(app.name),
        output_large=output_path_large(app.name),
    )

    # No output = app chose to skip (e.g., no data to display)
    if not output_path(app.name).exists():
        logger.info("[%s] render() produced no output (conditional skip)", app.name)


def _copy_static_app(app: AppConfig, settings: Settings) -> None:
    """Copy a static image (webp, gif, png) to the outputs directory, with magnified version."""
    src = static_app_path(app.name)
    if src is None:
        raise RuntimeError(f"[{app.name}] No static image found")

    out = output_path(app.name)
    out_large = output_path_large(app.name)

    # Convert/copy to webp at native size
    with Image.open(src) as img:
        # For animated images, copy as-is
        if getattr(img, "is_animated", False):
            shutil.copy(src, out)
            # Create magnified version
            frames = []
            durations = []
            for frame in __import__("PIL.ImageSequence", fromlist=["Iterator"]).Iterator(img):
                resized = frame.convert("RGBA").resize(
                    (settings.render_width * settings.magnification,
                     settings.render_height * settings.magnification),
                    Image.Resampling.NEAREST,
                )
                frames.append(resized)
                durations.append(frame.info.get("duration", 100))
            if frames:
                frames[0].save(
                    out_large, "WEBP", save_all=True, append_images=frames[1:],
                    duration=durations, loop=0,
                )
        else:
            # Static image
            rgb = img.convert("RGBA")
            small = rgb.resize((settings.render_width, settings.render_height), Image.Resampling.LANCZOS)
            small.save(out, "WEBP")
            large = rgb.resize(
                (settings.render_width * settings.magnification,
                 settings.render_height * settings.magnification),
                Image.Resampling.NEAREST,
            )
            large.save(out_large, "WEBP")
