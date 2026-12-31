"""FastAPI dashboard — JSON API + static SPA frontend."""

import asyncio
import copy
import json
import logging
import subprocess
import humanize
from datetime import datetime
from urllib.parse import unquote, urlsplit
from zoneinfo import available_timezones

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from phoenix import paths as phoenix_paths
from phoenix.cache import ResponseTooLargeError, cache_get
from phoenix.db import DeviceDatabase, PanelDatabase, PlaylistDatabase, seed_default_device
from phoenix.models import (
    BRIGHTNESS_SCHEDULE_BACKENDS, SPECTROGRAM_PALETTE_OPTIONS, BrightnessSchedule,
    DisplaySettings, brightness_schedule_for, display_settings_from_json, night_mode_phase,
)
from phoenix.net import validate_panel_url, validate_proxy_url
from phoenix.node import NodePublisher
from phoenix.mqtt import get_mqtt_client, list_notifications, push_notification, get_message
from phoenix.paths import (
    APPS_DIR,
    DATA_DIR,
    OUTPUTS_DIR,
    PACKAGE_DIR,
    TEMPLATES_DIR,
    app_type,
    current_app_file,
    ensure_dirs,
    ensure_within,
    require_identifier,
    show_now_file,
)
from phoenix.render import validate_pixlet_config_keys
from phoenix.schema_parser import parse_schema
from phoenix.service import PhoenixService
from phoenix.settings import get_settings

logger = logging.getLogger(__name__)

_MAX_PROXY_TTL = 86400
REDACTED_SECRET = "••••••••"
_PROXY_SAFE_MEDIA_TYPES = frozenset({
    "application/json",
    "text/plain",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
})
_PROXY_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
}


def _require_id(value: str, label: str = "identifier") -> str:
    try:
        return require_identifier(value, label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _optional_device_id(device: str | None) -> str | None:
    if device is None or device == "":
        return None
    return _require_id(device, "device id")


def _is_cross_origin_headers(headers) -> bool:
    """Return True if browser Sec-Fetch-Site or Origin headers indicate a cross-origin request."""
    sec_fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return True
    if "origin" in headers:
        origin = headers["origin"].strip()
        if not origin or origin.lower() == "null":
            return True
        parsed = urlsplit(origin)
        host = (headers.get("host") or "").strip().lower()
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not host:
            return True
        if parsed.netloc.lower() != host:
            return True
    return False


def _redact_panel_data_source(data_source: object) -> object:
    """Return a copy of data_source with auth secrets masked for API responses."""
    if not isinstance(data_source, dict):
        return data_source
    out = copy.deepcopy(data_source)
    auth = out.get("auth")
    if isinstance(auth, dict):
        has_token = bool(auth.get("token"))
        has_password = bool(auth.get("password"))
        if has_token:
            auth["token"] = REDACTED_SECRET
            auth["has_token"] = True
        if has_password:
            auth["password"] = REDACTED_SECRET
            auth["has_password"] = True
    return out


def _merge_panel_auth_secrets(data_source: object, existing_data_source: object | None) -> object:
    """Preserve stored panel auth secrets when submitted value is omitted, empty, or masked."""
    if not isinstance(data_source, dict):
        return data_source
    out = copy.deepcopy(data_source)
    auth = out.get("auth")
    if not isinstance(auth, dict):
        return out
    auth.pop("has_token", None)
    auth.pop("has_password", None)
    prev_auth = existing_data_source.get("auth") if isinstance(existing_data_source, dict) else None
    if not isinstance(prev_auth, dict):
        return out
    auth_type = auth.get("type")
    if auth_type in ("bearer", "api_key"):
        if auth.get("token") in (None, "", REDACTED_SECRET) and prev_auth.get("token"):
            auth["token"] = prev_auth["token"]
    elif auth_type == "basic":
        if auth.get("password") in (None, "", REDACTED_SECRET) and prev_auth.get("password"):
            auth["password"] = prev_auth["password"]
    return out


def create_app() -> FastAPI:
    app = FastAPI(title="Phoenix Dashboard")
    ensure_dirs()

    # Start MQTT client
    settings = get_settings()
    publisher = NodePublisher(settings) if settings.node_device and settings.node_url else None
    if publisher is not None:
        app.add_event_handler("startup", publisher.start)
        app.add_event_handler("shutdown", publisher.stop)

        @app.middleware("http")
        async def notify_display_node(request: Request, call_next):
            response = await call_next(request)
            if (request.method in {"POST", "PUT", "DELETE"} and request.url.path.startswith("/api/")
                    and response.status_code < 300):
                publisher.notify()
            return response

    @app.middleware("http")
    async def csrf_origin_guard(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
            if _is_cross_origin_headers(request.headers):
                return JSONResponse(status_code=403, content={"detail": "Cross-origin request blocked"})
        return await call_next(request)
    mqtt_client = get_mqtt_client(settings)
    mqtt_client.start()
    app.add_event_handler("shutdown", mqtt_client.stop)

    # Ensure a 'main' device exists so the UI always has a panel to drive.
    seed_default_device(backend=settings.platform)

    # Serve rendered app images
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static/outputs", StaticFiles(directory=str(OUTPUTS_DIR)), name="outputs")

    # Serve static assets (logo, favicon)
    static_dir = PACKAGE_DIR / "static"
    if static_dir.exists():
        app.mount("/static/assets", StaticFiles(directory=str(static_dir)), name="assets")

    # Serve the compiled Vue dashboard. Source lives in frontend/; production
    # assets are generated by `bun run build` and intentionally not committed.
    frontend_assets_dir = phoenix_paths.FRONTEND_DIST_DIR / "assets"
    if frontend_assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(frontend_assets_dir)), name="frontend-assets")

    # Serve preprocessor data files
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/data", StaticFiles(directory=str(DATA_DIR)), name="data")

    def get_svc() -> PhoenixService:
        return PhoenixService()

    def _serialize_app(a):
        kind = a.runtime or app_type(a.name)
        return {
            "name": a.name,
            "enabled": a.enabled,
            "active": a.active,
            "refresh_interval": a.refresh_interval.total_seconds(),
            "last_updated": a.last_updated.isoformat() if a.last_updated else None,
            "last_updated_human": humanize.naturaltime(datetime.now() - a.last_updated) if a.last_updated else "never",
            "priority": a.priority,
            "sort_order": a.sort_order,
            "pixlet_config": a.pixlet_config,
            "refresh_preset": a.refresh_preset,
            "app_type": kind,
            "is_live": a.runtime.startswith("live_"),
            "source": a.source,
            "skip_when_unhealthy": a.skip_when_unhealthy,
            "health_status": a.health_status,
            "health_reason": a.health_reason,
            "last_healthy": a.last_healthy.isoformat() if a.last_healthy else None,
            "last_healthy_human": humanize.naturaltime(datetime.now() - a.last_healthy) if a.last_healthy else "never",
            "health_checked_at": a.health_checked_at.isoformat() if a.health_checked_at else None,
            "skipped_unhealthy": a.is_skipped_unhealthy,
        }

    def get_device_db() -> DeviceDatabase:
        return DeviceDatabase()

    def _device_apps(device_id: str):
        """A device's rotation: global app definition with the per-device
        enabled/priority/sort_order overlaid, ordered by device sort_order."""
        svc = get_svc()
        ddb = get_device_db()
        out = []
        for m in ddb.list_apps(device_id):
            app = svc.app_db.get(m["app_name"])
            if app is None:
                continue  # membership references a deleted app
            row = _serialize_app(app)
            row["enabled"] = bool(m["enabled"])
            row["priority"] = m["priority"]
            row["sort_order"] = m["sort_order"]
            row["skipped_unhealthy"] = bool(m["enabled"]) and app.is_skipped_unhealthy
            out.append(row)
        out.sort(key=lambda r: r["sort_order"])
        return out

    def _device_config(device_id: str) -> dict | None:
        dev = get_device_db().get(device_id)
        if dev is None:
            return None
        schedule = brightness_schedule_for(dev)
        schedule_status = None
        if schedule and schedule.enabled:
            schedule_status = (
                "custom" if schedule.mode == "custom"
                else night_mode_phase(display_settings_from_json(dev.get("display_settings")))
            )
        return {
            "layout_mode": dev["layout_mode"],
            "cycle_interval": dev["cycle_interval"],
            "brightness": dev["brightness"],
            "brightness_schedule_status": schedule_status,
            "single_app": dev["single_app"],
        }

    def _validate_single_app(device_id: str, name: object) -> None:
        if name is not None and (
            not isinstance(name, str) or not any(
                app["name"] == name and app["enabled"] and app["active"]
                for app in _device_apps(device_id)
            )
        ):
            raise HTTPException(status_code=422, detail="Choose an enabled, active app from this panel’s rotation")

    def _device_app_row(device_id: str, name: str):
        """One rotation row (global def + per-device overrides) after a mutation."""
        for m in get_device_db().list_apps(device_id):
            if m["app_name"] != name:
                continue
            app = get_svc().app_db.get(name)
            row = _serialize_app(app) if app else {"name": name}
            row["enabled"] = bool(m["enabled"])
            row["priority"] = m["priority"]
            row["sort_order"] = m["sort_order"]
            row["skipped_unhealthy"] = bool(m["enabled"]) and (app.is_skipped_unhealthy if app else False)
            return row
        return {"error": f"{name} not in device {device_id}"}

    def _runtime_schema(app_obj) -> list[dict]:
        if app_obj and app_obj.runtime == "live_matrix":
            from phoenix.procedural.matrix_rain import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if not app_obj or app_obj.runtime != "live_audio":
            return []
        def audio_floor_gate_fields(floor_default: str, gate_default: str) -> list[dict]:
            return [
                {
                    "type": "dropdown",
                    "id": "floor_db",
                    "name": "Noise floor",
                    "desc": "Raises silence cutoff without changing frequency range.",
                    "default": str(app_obj.pixlet_config.get("floor_db", floor_default)),
                    "options": [
                        {"display": "-50 dB", "value": "-50"},
                        {"display": "-55 dB", "value": "-55"},
                        {"display": "-62 dB", "value": "-62"},
                        {"display": "-66 dB", "value": "-66"},
                        {"display": "-70 dB", "value": "-70"},
                    ],
                },
                {
                    "type": "dropdown",
                    "id": "noise_gate",
                    "name": "Noise gate",
                    "desc": "Suppresses residual low-level energy after normalization.",
                    "default": str(app_obj.pixlet_config.get("noise_gate", gate_default)),
                    "options": [
                        {"display": "Off", "value": "0"},
                        {"display": "Very light", "value": "0.02"},
                        {"display": "Light", "value": "0.04"},
                        {"display": "Medium", "value": "0.08"},
                        {"display": "Strong", "value": "0.12"},
                    ],
                },
            ]
        mode = app_obj.pixlet_config.get("mode")
        if mode == "bars":
            return [
                {
                    "type": "dropdown",
                    "id": "bar_width",
                    "name": "Bar width",
                    "desc": "Every analyzer bar uses the same pixel width.",
                    "default": str(app_obj.pixlet_config.get("bar_width", "2")),
                    "options": [
                        {"display": "1 px", "value": "1"},
                        {"display": "2 px", "value": "2"},
                    ],
                },
                {
                    "type": "dropdown",
                    "id": "bar_spacing",
                    "name": "Bar spacing",
                    "desc": "Solid removes gaps between bars.",
                    "default": str(app_obj.pixlet_config.get("bar_spacing", "solid")),
                    "options": [
                        {"display": "Solid", "value": "solid"},
                        {"display": "Separated", "value": "separated"},
                    ],
                },
                *audio_floor_gate_fields("-55", "0.08"),
            ]
        if mode == "vu":
            return audio_floor_gate_fields("-55", "0.06")
        if mode != "spectrogram":
            return []
        return [
            {
                "type": "dropdown",
                "id": "bar_width",
                "name": "Spectrogram bar width",
                "desc": "Frequency rows map evenly to the 64px panel.",
                "default": str(app_obj.pixlet_config.get("bar_width", "2")),
                "options": [
                    {"display": "1 px", "value": "1"},
                    {"display": "2 px", "value": "2"},
                ],
            },
            {
                "type": "dropdown",
                "id": "palette",
                "name": "Palette",
                "desc": "Color map for intensity. Frequency position never changes the color.",
                "default": str(app_obj.pixlet_config.get("palette", "hue")),
                "options": [
                    {"display": display, "value": value}
                    for value, display in SPECTROGRAM_PALETTE_OPTIONS
                ],
            },
            {
                "type": "dropdown",
                "id": "contrast",
                "name": "Contrast",
                "desc": "Higher contrast reveals quieter detail.",
                "default": str(app_obj.pixlet_config.get("contrast", "high")),
                "options": [
                    {"display": "Classic", "value": "classic"},
                    {"display": "High", "value": "high"},
                    {"display": "Hot", "value": "hot"},
                ],
            },
            {
                "type": "dropdown",
                "id": "tilt_db",
                "name": "High lift",
                "desc": "Compensates bass-heavy rolloff so high rows stay visible.",
                "default": str(app_obj.pixlet_config.get("tilt_db", "4.5")),
                "options": [
                    {"display": "Light", "value": "1.5"},
                    {"display": "Balanced", "value": "3"},
                    {"display": "Modern", "value": "4.5"},
                    {"display": "Aggressive", "value": "6"},
                ],
            },
            {
                "type": "dropdown",
                "id": "gain_db",
                "name": "Sensitivity",
                "desc": "Overall analysis gain before contrast mapping.",
                "default": str(app_obj.pixlet_config.get("gain_db", "10")),
                "options": [
                    {"display": "Low", "value": "8"},
                    {"display": "Normal", "value": "10"},
                    {"display": "High", "value": "12"},
                ],
            },
            {
                "type": "dropdown",
                "id": "onset_boost",
                "name": "Transient punch",
                "desc": "Boosts spectrum changes so kicks draw clear vertical lines.",
                "default": str(app_obj.pixlet_config.get("onset_boost", "1.4")),
                "options": [
                    {"display": "Off", "value": "0"},
                    {"display": "Light", "value": "0.8"},
                    {"display": "Modern", "value": "1.4"},
                    {"display": "Hard", "value": "1.8"},
                ],
            },
            *audio_floor_gate_fields("-66", "0.02"),
        ]

    @app.get("/display", response_class=HTMLResponse)
    async def display_fullscreen():
        return FileResponse(TEMPLATES_DIR / "display.html")

    # -- JSON API --

    @app.get("/api/apps")
    async def list_apps(device: str | None = Query(None)):
        device = _optional_device_id(device)
        if device:
            return _device_apps(device)
        svc = get_svc()
        apps = svc.list_apps()
        return [_serialize_app(a) for a in apps]

    @app.get("/api/apps/available")
    async def available_apps():
        svc = get_svc()
        known = {a.name for a in svc.list_apps()}
        # Find all app files: .star, .py, .webp, .gif, .png
        names = set()
        for ext in ("*.star", "*.py", "*.webp", "*.gif", "*.png", "*.apng"):
            for p in APPS_DIR.glob(ext):
                if p.stem not in known and not p.stem.startswith("__"):
                    names.add(p.stem)
        return sorted(names)

    @app.post("/api/preview-all")
    async def preview_all_apps():
        """Preview all available (unregistered) applets."""
        svc = get_svc()
        known = {a.name for a in svc.list_apps()}
        names = set()
        for ext in ("*.star", "*.py", "*.webp", "*.gif", "*.png", "*.apng"):
            for p in APPS_DIR.glob(ext):
                if p.stem not in known and not p.stem.startswith("__"):
                    names.add(p.stem)
        names.discard("wifi_qr")
        available = sorted(names)
        results = []
        for name in available:
            try:
                await asyncio.to_thread(svc.render_preview, name)
                results.append({"name": name, "preview": True})
            except Exception as e:
                results.append({"name": name, "error": str(e)})
        return results

    @app.put("/api/reorder")
    async def reorder_apps(request: Request, device: str | None = Query(None)):
        """Set sort_order for the rotation. Body: {"order": ["app1", "app2", ...]}.
        With ?device=, reorders that device's membership; else the global order."""
        device = _optional_device_id(device)
        body = await request.json()
        names = [_require_id(n, "app name") for n in body.get("order", [])]
        if device:
            get_device_db().reorder(device, names)
            return {"ok": True}
        svc = get_svc()
        known = {app.name for app in svc.list_apps()}
        for i, name in enumerate(names):
            if name in known:
                svc.app_db.update(name, sort_order=i)
        return {"ok": True}

    @app.get("/api/apps/{name}")
    async def get_app(name: str):
        _require_id(name, "app name")
        return _serialize_app(get_svc().get_app(name))

    @app.get("/api/apps/{name}/schema")
    async def get_app_schema(name: str):
        _require_id(name, "app name")
        app_obj = get_svc().app_db.get(name)
        if app_obj and app_obj.runtime:
            return _runtime_schema(app_obj)
        if name == "lichess_puzzle":
            from phoenix.apps.lichess_puzzle import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "procedural_landscape":
            from phoenix.apps.procedural_landscape import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "procedural_planet":
            from phoenix.apps.procedural_planet import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "home_climate":
            from phoenix.apps.home_climate import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "weather_icons":
            from phoenix.apps.weather_icons import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "packages":
            from phoenix.apps.packages import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        if name == "spotify":
            from phoenix.apps.spotify import SETTINGS_SCHEMA

            return SETTINGS_SCHEMA
        from phoenix.paths import star_path
        path = star_path(name)
        if not path.exists():
            return []
        return parse_schema(path) or []

    @app.delete("/api/apps/{name}")
    async def delete_app(name: str):
        _require_id(name, "app name")
        get_svc().delete_app(name)
        return {"ok": True}

    @app.post("/api/apps/{name}/enable")
    async def enable_app(name: str, device: str | None = Query(None)):
        _require_id(name, "app name")
        device = _optional_device_id(device)
        if device:
            get_device_db().set_app(device, name, enabled=True)
            return _device_app_row(device, name)
        return _serialize_app(get_svc().enable_app(name))

    @app.post("/api/apps/{name}/disable")
    async def disable_app(name: str, device: str | None = Query(None)):
        _require_id(name, "app name")
        device = _optional_device_id(device)
        if device:
            get_device_db().set_app(device, name, enabled=False)
            return _device_app_row(device, name)
        return _serialize_app(get_svc().disable_app(name))

    @app.post("/api/apps/{name}/activate")
    async def activate_app(name: str):
        _require_id(name, "app name")
        return _serialize_app(get_svc().set_active(name, True))

    @app.post("/api/apps/{name}/deactivate")
    async def deactivate_app(name: str):
        _require_id(name, "app name")
        return _serialize_app(get_svc().set_active(name, False))

    @app.post("/api/apps/{name}/add")
    async def add_app(name: str, device: str | None = Query(None)):
        _require_id(name, "app name")
        device = _optional_device_id(device)
        # With ?device=, add an existing app to that panel's rotation; without,
        # register a new global app.
        if device:
            get_device_db().set_app(device, name, enabled=True)
            return _device_app_row(device, name)
        existing = get_svc().app_db.get(name)
        if existing is not None:
            return _serialize_app(existing)
        return _serialize_app(get_svc().create_app(name))

    @app.post("/api/apps/{name}/remove")
    async def remove_from_device(name: str, device: str = Query(...)):
        """Remove an app from a panel's rotation (does not delete the app)."""
        _require_id(name, "app name")
        _require_id(device, "device id")
        get_device_db().remove_app(device, name)
        return {"ok": True, "removed": name, "device": device}

    @app.post("/api/apps/{name}/show")
    async def show_app_now(name: str, device: str | None = Query(None)):
        """Skip to this app immediately — on one device, or all if unscoped."""
        _require_id(name, "app name")
        device = _optional_device_id(device)
        if device:
            get_device_db().update(device, content_mode="apps")
        show_file = show_now_file(device)
        show_file.parent.mkdir(parents=True, exist_ok=True)
        show_file.write_text(name)
        return {"ok": True, "showing": name, "device": device}

    @app.put("/api/apps/{name}/priority")
    async def update_priority(name: str, request: Request, device: str | None = Query(None)):
        _require_id(name, "app name")
        device = _optional_device_id(device)
        body = await request.json()
        priority = body.get("priority")
        if priority is None:
            return {"error": "missing priority"}
        if device:
            get_device_db().set_app(device, name, priority=int(priority))
            return _device_app_row(device, name)
        return _serialize_app(get_svc().app_db.upsert(name, priority=int(priority)))

    @app.put("/api/apps/{name}/preset")
    async def update_preset(name: str, request: Request):
        _require_id(name, "app name")
        from phoenix.models import REFRESH_PRESETS
        body = await request.json()
        preset = body.get("preset", "frequent")
        if preset not in REFRESH_PRESETS:
            return {"error": f"Unknown preset: {preset}"}
        return _serialize_app(get_svc().app_db.upsert(
            name, refresh_interval=REFRESH_PRESETS[preset]
        ))

    @app.put("/api/apps/{name}/refresh-interval")
    async def update_refresh_interval(name: str, request: Request):
        _require_id(name, "app name")
        body = await request.json()
        seconds = body.get("refresh_interval")
        if seconds is not None:
            from datetime import timedelta
            return _serialize_app(get_svc().app_db.upsert(name, refresh_interval=timedelta(seconds=float(seconds))))
        return {"error": "missing refresh_interval"}

    @app.put("/api/apps/{name}/skip-when-unhealthy")
    async def update_skip_when_unhealthy(name: str, request: Request, device: str | None = Query(None)):
        _require_id(name, "app name")
        device = _optional_device_id(device)
        body = await request.json()
        raw = body.get("skip_when_unhealthy")
        if not isinstance(raw, bool):
            raise HTTPException(status_code=422, detail="skip_when_unhealthy must be a boolean")
        updated = get_svc().app_db.upsert(name, skip_when_unhealthy=raw)
        if device:
            row = _device_app_row(device, name)
            if "error" not in row:
                return row
        return _serialize_app(updated)

    @app.put("/api/apps/{name}/config")
    async def update_app_config(name: str, request: Request):
        _require_id(name, "app name")
        body = await request.json()
        if name == "wifi_qr" and body:
            raise HTTPException(status_code=400, detail="Configure wifi_qr with PHOENIX_WIFI_* on the host")
        try:
            validated = validate_pixlet_config_keys(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        svc = get_svc()
        return _serialize_app(svc.app_db.upsert(name, pixlet_config=validated))

    @app.post("/api/apps/{name}/render")
    async def render_app(name: str):
        _require_id(name, "app name")
        from phoenix.paths import output_path as _output_path
        try:
            svc = get_svc()
            app_obj = svc.app_db.get(name)
            if app_obj and app_obj.runtime.startswith("live_") and app_obj.runtime != "live_matrix":
                return {"info": f"{name}: live app streams directly to the panel"}
            if app_obj and (not app_obj.enabled or app_obj.runtime == "live_matrix"):
                await asyncio.to_thread(svc.render_preview, name)
            else:
                await asyncio.to_thread(svc.render_app, name)
            if not _output_path(name).exists():
                return {"info": f"{name}: no output (conditional skip — no data to display)"}
            fresh = svc.app_db.get(name)
            return _serialize_app(fresh) if fresh else {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    @app.post("/api/apps/{name}/preview")
    async def preview_app(name: str):
        """Render a preview for any app (even if not in DB or disabled)."""
        _require_id(name, "app name")
        from phoenix.paths import output_path as _output_path
        try:
            svc = get_svc()
            app_obj = svc.app_db.get(name)
            if app_obj and app_obj.runtime.startswith("live_") and app_obj.runtime != "live_matrix":
                return {"info": f"{name}: live app preview uses the panel's latest frame"}
            await asyncio.to_thread(svc.render_preview, name)
            fresh = svc.app_db.get(name)
            if not _output_path(name).exists():
                return {"info": f"{name}: no output (conditional skip — no data to display)"}
            res: dict = {"name": name, "preview": True}
            if fresh is not None:
                res["health_status"] = fresh.health_status
                res["health_reason"] = fresh.health_reason
            return res
        except Exception as e:
            return {"error": str(e)}

    # -- Dashboard panels --

    def get_panel_db() -> PanelDatabase:
        return PanelDatabase()

    def _serialize_panel(panel: dict) -> dict:
        row = dict(panel)
        row["data_source"] = _redact_panel_data_source(row.get("data_source", {}))
        app_obj = get_svc().app_db.get(f"panel_{panel['id']}")
        if app_obj is not None:
            row["skip_when_unhealthy"] = app_obj.skip_when_unhealthy
            row["health_status"] = app_obj.health_status
            row["health_reason"] = app_obj.health_reason
            row["last_healthy"] = app_obj.last_healthy.isoformat() if app_obj.last_healthy else None
            row["last_healthy_human"] = (
                humanize.naturaltime(datetime.now() - app_obj.last_healthy)
                if app_obj.last_healthy
                else "never"
            )
            row["skipped_unhealthy"] = app_obj.is_skipped_unhealthy
        else:
            row["skip_when_unhealthy"] = False
            row["health_status"] = "unknown"
            row["health_reason"] = ""
            row["last_healthy"] = None
            row["last_healthy_human"] = "never"
            row["skipped_unhealthy"] = False
        return row

    @app.get("/api/panels")
    async def list_panels():
        return [_serialize_panel(p) for p in get_panel_db().list_panels()]

    @app.post("/api/panels")
    async def create_panel(request: Request):
        body = await request.json()
        raw_id = body.get("id", "")
        panel_id = raw_id.strip().lower().replace(" ", "_") if isinstance(raw_id, str) else ""
        if not panel_id:
            raise HTTPException(status_code=400, detail="id is required")
        _require_id(panel_id, "panel id")
        panel_db = get_panel_db()
        if panel_db.get(panel_id):
            return {"error": f"Panel '{panel_id}' already exists"}

        data_source = _merge_panel_auth_secrets(body.get("data_source", {}), None)
        panel = panel_db.create(
            panel_id=panel_id,
            layout=body.get("layout", "big_number"),
            title=body.get("title", ""),
            config=body.get("config", {}),
            data_source=data_source,
        )

        # Register as an app so it appears in the display cycle
        svc = get_svc()
        app_name = f"panel_{panel_id}"
        skip_when_unhealthy = bool(body.get("skip_when_unhealthy", False))
        try:
            svc.create_app(
                app_name,
                pixlet_config={"instance_id": panel_id},
                skip_when_unhealthy=skip_when_unhealthy,
            )
        except ValueError:
            svc.app_db.upsert(app_name, skip_when_unhealthy=skip_when_unhealthy)

        # Render initial preview
        try:
            await asyncio.to_thread(svc.render_preview, app_name)
        except Exception:
            pass

        return _serialize_panel(panel)

    @app.post("/api/panels/preview")
    async def preview_panel(request: Request):
        """Render a preview of a panel config without saving it."""
        import json as json_mod
        from phoenix.panel_render import render_panel_to_files
        from phoenix.paths import data_path, ensure_dirs as _ensure, output_path, output_path_large

        _ensure()
        body = await request.json()
        preview_id = "_preview"

        existing_ds = None
        raw_id = body.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            existing_id = _require_id(raw_id.strip().lower().replace(" ", "_"), "panel id")
            existing_panel = get_panel_db().get(existing_id)
            if existing_panel is not None:
                existing_ds = existing_panel.get("data_source")

        # Build panel data from the request body (same as preprocessor would)
        from phoenix.preprocessors.dashboard_panel import (
            _build_panel_data,
            _fetch_ha_source,
            _fetch_http_source,
            _fetch_mqtt_source,
        )

        source = _merge_panel_auth_secrets(body.get("data_source", {}), existing_ds)
        panel = {
            "layout": body.get("layout", "big_number"),
            "title": body.get("title", ""),
            "config": body.get("config", {}),
            "data_source": source,
        }
        fetched = {}
        if isinstance(source, dict):
            src_type = source.get("type")
            if src_type == "http" and source.get("url"):
                try:
                    validate_panel_url(
                        str(source["url"]).strip(),
                        allow_private=settings.allow_private_panel_urls,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                try:
                    fetched = _fetch_http_source(source, settings=settings, raise_on_blocked=True)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                except Exception:
                    pass
            elif src_type == "ha" and source.get("entity_id"):
                try:
                    fetched = _fetch_ha_source(source, settings)
                except Exception:
                    pass
            elif src_type == "mqtt" and source.get("topic"):
                try:
                    fetched = _fetch_mqtt_source(source)
                except Exception:
                    pass

        panel_data = _build_panel_data(panel, fetched)
        data_path(f"dashboard_panel_{preview_id}").write_text(json_mod.dumps(panel_data))

        # Render directly with the pure-Python Pillow panel engine (no loopback/pixlet needed)
        try:
            svc_settings = get_svc().settings
            await asyncio.to_thread(
                render_panel_to_files,
                panel_data,
                output_path(f"panel_{preview_id}"),
                output_path_large(f"panel_{preview_id}"),
                width=svc_settings.render_width,
                height=svc_settings.render_height,
                magnification=svc_settings.magnification,
            )
            return {"preview_url": f"/static/outputs/panel_{preview_id}.large.webp?t={__import__('time').time()}"}
        except Exception as e:
            return {"error": str(e)}

    @app.get("/api/panels/{panel_id}")
    async def get_panel(panel_id: str):
        _require_id(panel_id, "panel id")
        panel = get_panel_db().get(panel_id)
        if panel is None:
            return {"error": "not found"}
        return _serialize_panel(panel)

    @app.put("/api/panels/{panel_id}")
    async def update_panel(panel_id: str, request: Request):
        _require_id(panel_id, "panel id")
        body = await request.json()
        panel_db = get_panel_db()
        existing = panel_db.get(panel_id)
        if existing is not None and isinstance(body.get("data_source"), dict):
            body = dict(body)
            body["data_source"] = _merge_panel_auth_secrets(body["data_source"], existing.get("data_source"))
        try:
            panel = panel_db.update(panel_id, **body)
        except ValueError as e:
            return {"error": str(e)}

        svc = get_svc()
        app_name = f"panel_{panel_id}"
        if isinstance(body.get("skip_when_unhealthy"), bool):
            svc.app_db.upsert(app_name, skip_when_unhealthy=body["skip_when_unhealthy"])

        # Re-render
        try:
            await asyncio.to_thread(svc.render_preview, app_name)
        except Exception:
            pass

        return _serialize_panel(panel)

    @app.delete("/api/panels/{panel_id}")
    async def delete_panel(panel_id: str):
        _require_id(panel_id, "panel id")
        panel_db = get_panel_db()
        panel_db.delete(panel_id)
        # Also remove the app
        svc = get_svc()
        try:
            svc.app_db.delete(f"panel_{panel_id}")
        except Exception:
            pass
        return {"ok": True}

    # -- Playlists & Schedule --

    def get_playlist_db() -> PlaylistDatabase:
        return PlaylistDatabase()

    @app.get("/api/playlists")
    async def list_playlists():
        return get_playlist_db().list_playlists()

    @app.post("/api/playlists")
    async def create_playlist(request: Request):
        body = await request.json()
        raw_pid = body.get("id", "")
        pid = raw_pid.strip().lower().replace(" ", "_") if isinstance(raw_pid, str) else ""
        if not pid:
            raise HTTPException(status_code=400, detail="id is required")
        _require_id(pid, "playlist id")
        return get_playlist_db().create_playlist(pid, body.get("name", pid), body.get("app_names", []))

    @app.put("/api/playlists/{playlist_id}")
    async def update_playlist(playlist_id: str, request: Request):
        _require_id(playlist_id, "playlist id")
        body = await request.json()
        return get_playlist_db().update_playlist(playlist_id, **body)

    @app.delete("/api/playlists/{playlist_id}")
    async def delete_playlist(playlist_id: str):
        _require_id(playlist_id, "playlist id")
        get_playlist_db().delete_playlist(playlist_id)
        return {"ok": True}

    @app.get("/api/schedule")
    async def list_schedule():
        pdb = get_playlist_db()
        return {
            "rules": pdb.list_rules(),
            "active_playlist": pdb.get_active_playlist(),
        }

    @app.post("/api/schedule")
    async def create_schedule_rule(request: Request):
        body = await request.json()
        playlist_id = _require_id(str(body.get("playlist_id", "")), "playlist id")
        return get_playlist_db().create_rule(
            playlist_id=playlist_id,
            start_time=body["start_time"],
            end_time=body["end_time"],
            days=body.get("days", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]),
        )

    @app.delete("/api/schedule/{rule_id}")
    async def delete_schedule_rule(rule_id: int):
        get_playlist_db().delete_rule(rule_id)
        return {"ok": True}

    # -- Notifications & MQTT --

    @app.post("/api/notify")
    async def send_notification(request: Request):
        """Send a notification to the display."""
        body = await request.json()
        text = body.get("text", "")
        if not text:
            return {"error": "text is required"}
        push_notification(
            text=text,
            color=body.get("color", "#FFFFFF"),
            duration=body.get("duration", 10),
            layout=body.get("layout", "marquee"),
        )
        return {"ok": True}

    @app.get("/api/notifications")
    async def get_notifications():
        return list_notifications()

    @app.get("/api/mqtt/status")
    async def mqtt_status():
        return {
            "connected": mqtt_client.connected,
            "broker": settings.mqtt_broker or None,
            "notify_topic": settings.mqtt_notify_topic,
        }

    @app.get("/api/mqtt/messages/{topic:path}")
    async def get_mqtt_message(topic: str):
        msg = get_message(topic)
        if msg is None:
            return {"error": "no message for topic"}
        return msg

    def _check_health() -> dict:
        """Shared health check logic."""
        import os
        from phoenix.paths import PACKAGE_DIR

        result: dict = {"status": "ok", "issues": []}

        if publisher is not None:
            player = get_device_db().get(settings.node_device)
            player_name = player["name"] if player else settings.node_device
            player_status = publisher.sync_status
            drift = publisher.drift
            player_info: dict = {"name": player_name, "status": player_status}
            if player_status == "outdated" and drift is not None:
                player_info.update({
                    "code_version": drift.node_version,
                    "controller_version": drift.controller_version,
                    "unsupported_apps": drift.unsupported_apps,
                    "missing_runtimes": drift.missing_runtimes,
                    "missing_capabilities": drift.missing_capabilities,
                    "reason": drift.reason,
                })
            result["player"] = player_info
            if player_status == "offline":
                result["issues"].append(f"{player_name} player offline")
                result["status"] = "degraded"
            elif player_status == "outdated" and drift and drift.reason:
                result["issues"].append(f"{player_name} player outdated: {drift.reason}")
                result["status"] = "degraded"
        elif settings.platform == "serial":
            m4_connected = os.path.exists(settings.serial_port)
            result["m4"] = {"connected": m4_connected, "port": settings.serial_port}
            if not m4_connected:
                result["issues"].append(f"M4 not available on {settings.serial_port}")
                result["status"] = "degraded"

        # MQTT
        result["mqtt"] = {"connected": mqtt_client.connected, "broker": settings.mqtt_broker or None}
        if settings.mqtt_broker and not mqtt_client.connected:
            result["issues"].append("MQTT disconnected")
            result["status"] = "degraded"

        # Memory
        try:
            with open("/proc/meminfo") as f:
                mem = {}
                for line in f:
                    parts = line.split(":")
                    if len(parts) >= 2:
                        mem[parts[0].strip()] = int(parts[1].strip().split()[0])
                total = mem.get("MemTotal", 0) // 1024
                avail = mem.get("MemAvailable", 0) // 1024
                result["memory"] = {"total_mb": total, "available_mb": avail, "used_pct": round((total - avail) / total * 100) if total else 0}
                if avail < 100:
                    result["issues"].append(f"Low memory: {avail}MB available")
                    result["status"] = "degraded"
        except Exception:
            pass

        # Load
        try:
            load1, load5, load15 = os.getloadavg()
            result["load"] = {"1m": round(load1, 2), "5m": round(load5, 2), "15m": round(load15, 2)}
        except OSError:
            pass

        # Uptime
        try:
            with open("/proc/uptime") as f:
                uptime_secs = float(f.read().split()[0])
                hours = int(uptime_secs // 3600)
                mins = int((uptime_secs % 3600) // 60)
                result["uptime"] = f"{hours}h {mins}m"
        except Exception:
            pass

        # Last render times
        log_file = PACKAGE_DIR / "logs" / "phoenix.log"
        render_times: dict[str, float] = {}
        if log_file.exists():
            for line in log_file.read_text(errors="replace").splitlines()[-500:]:
                if "Render complete" in line:
                    try:
                        name = line.split("[")[2].split("]")[0]
                        time_str = line.split("(")[1].split("s")[0]
                        render_times[name] = float(time_str)
                    except (IndexError, ValueError):
                        pass
        result["render_times"] = render_times

        # App / panel data-ingress health (for enabled or panel-rotated active apps)
        svc = get_svc()
        device_enabled = get_device_db().enabled_app_names()
        unhealthy_apps = []
        for app_obj in svc.list_apps():
            if not app_obj.active or (not app_obj.enabled and app_obj.name not in device_enabled):
                continue
            if app_obj.health_status == "unhealthy":
                unhealthy_apps.append({
                    "name": app_obj.name,
                    "reason": app_obj.health_reason,
                    "last_healthy": app_obj.last_healthy.isoformat() if app_obj.last_healthy else None,
                    "last_healthy_human": (
                        humanize.naturaltime(datetime.now() - app_obj.last_healthy)
                        if app_obj.last_healthy
                        else "never"
                    ),
                    "skip_when_unhealthy": app_obj.skip_when_unhealthy,
                    "skipped_unhealthy": app_obj.is_skipped_unhealthy,
                })
        result["unhealthy_apps"] = unhealthy_apps
        if unhealthy_apps:
            result["status"] = "degraded"

        return result

    @app.get("/api/health")
    async def health():
        """Detailed health check with full diagnostics."""
        from fastapi.responses import JSONResponse
        result = _check_health()
        return JSONResponse(content=result, status_code=200 if result["status"] == "ok" else 503)

    @app.get("/api/status")
    async def status():
        """Dashboard diagnostics. Always 200 so degraded dependencies don't become UI errors."""
        return _check_health()

    @app.get("/healthz")
    async def healthz():
        """Liveness probe — 200 if the HTTP server is up. Dependency state (MQTT,
        M4, etc.) lives on /api/health so a flaky dependency can't knock the
        dashboard offline at the reverse proxy."""
        return {"status": "ok"}

    @app.get("/api/logs")
    async def get_logs(lines: int = 100):
        """Get recent log lines."""
        from phoenix.paths import PACKAGE_DIR
        log_file = PACKAGE_DIR / "logs" / "phoenix.log"
        if not log_file.exists():
            return {"lines": []}
        text = log_file.read_text(encoding="utf-8", errors="replace")
        all_lines = text.strip().splitlines()
        return {"lines": all_lines[-lines:]}

    @app.get("/api/stats")
    async def get_stats():
        """System stats — memory, uptime, render timing from logs."""
        import os
        from phoenix.paths import PACKAGE_DIR

        stats: dict = {}

        # Parse recent render times from log
        log_file = PACKAGE_DIR / "logs" / "phoenix.log"
        render_times: dict[str, float] = {}
        if log_file.exists():
            for line in log_file.read_text(errors="replace").splitlines()[-500:]:
                if "Render complete" in line:
                    try:
                        name = line.split("[")[2].split("]")[0]
                        time_str = line.split("(")[1].split("s")[0]
                        render_times[name] = float(time_str)
                    except (IndexError, ValueError):
                        pass
        stats["render_times"] = render_times

        # Basic system info
        try:
            load1, load5, load15 = os.getloadavg()
            stats["load"] = {"1m": round(load1, 2), "5m": round(load5, 2), "15m": round(load15, 2)}
        except OSError:
            pass

        # Memory
        try:
            with open("/proc/meminfo") as f:
                mem = {}
                for line in f:
                    parts = line.split(":")
                    if len(parts) >= 2:
                        mem[parts[0].strip()] = int(parts[1].strip().split()[0])
                total = mem.get("MemTotal", 0) // 1024
                avail = mem.get("MemAvailable", 0) // 1024
                stats["memory"] = {"total_mb": total, "available_mb": avail, "used_mb": total - avail}
        except Exception:
            pass

        return stats

    def _read_now_playing(device: str | None) -> str | None:
        if device and device == settings.node_device:
            report = publisher.report if publisher else None
            return report.now_playing if report else None
        # Prefer the per-device sentinel; fall back to the legacy single-display
        # one so now-playing keeps working before the device loop has run.
        txt = current_app_file(device)
        if not txt.exists() and device:
            txt = current_app_file(None)
        return txt.read_text().strip() if txt.exists() else None

    def _is_live_app_name(name: str | None) -> bool:
        if not name:
            return False
        app_obj = get_svc().app_db.get(name)
        return bool(app_obj and app_obj.runtime.startswith("live_"))

    @app.get("/api/now-playing")
    async def now_playing(device: str | None = Query(None)):
        device = _optional_device_id(device)
        current = _read_now_playing(device)
        result = {"app": current, "is_live": _is_live_app_name(current)}
        if publisher and device == settings.node_device:
            result["node_sync"] = publisher.sync_status
            drift = publisher.drift
            if drift and drift.outdated:
                result["node_drift"] = drift.model_dump()
        return result

    # -- Cache proxy --

    @app.get("/proxy")
    async def proxy(
        url: str = Query(..., description="URL to fetch"),
        ttl: int = Query(300, ge=0, le=_MAX_PROXY_TTL, description="Cache TTL in seconds"),
    ):
        target = unquote(url)
        allowed_hosts = settings.proxy_allowed_hosts

        def validate(candidate: str) -> None:
            validate_proxy_url(candidate, allowed_hosts)

        try:
            validate(target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            status_code, body, content_type = cache_get(target, ttl, validate_url=validate)
            raw_media = (content_type or "").split(";", 1)[0].strip().lower()
            headers = dict(_PROXY_SECURITY_HEADERS)
            if raw_media in _PROXY_SAFE_MEDIA_TYPES:
                media_type = raw_media
            else:
                media_type = "application/octet-stream"
                headers["Content-Disposition"] = "attachment"
            return Response(content=body, status_code=status_code, media_type=media_type, headers=headers)
        except ResponseTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            logger.warning("[proxy] Upstream fetch failed for %s", target)
            return Response(
                content=b"Upstream fetch failed",
                status_code=502,
                media_type="text/plain",
                headers=dict(_PROXY_SECURITY_HEADERS),
            )

    @app.get("/api/cache/stats")
    async def cache_stats():
        from phoenix.cache import _connect
        import time
        with _connect() as conn:
            rows = conn.execute(
                "SELECT url, fetched_at, ttl, length(body) as size FROM http_cache ORDER BY fetched_at DESC"
            ).fetchall()
            now = time.time()
            return [
                {
                    "url": r["url"],
                    "age_seconds": round(now - r["fetched_at"]),
                    "ttl": r["ttl"],
                    "fresh": (now - r["fetched_at"]) < r["ttl"],
                    "size_bytes": r["size"],
                }
                for r in rows
            ]

    # -- Community Store --

    async def community_catalog(*, refresh: bool = False):
        from phoenix.paths import COMMUNITY_DIR
        from phoenix.shop import ensure_repo

        try:
            await asyncio.to_thread(ensure_repo, COMMUNITY_DIR, refresh=refresh)
        except (OSError, subprocess.SubprocessError):
            logger.exception("Community catalog %s failed", "sync" if refresh else "load")
            message = "Community catalog sync failed." if refresh else "Community catalog is unavailable."
            raise HTTPException(status_code=503, detail=message) from None
        return COMMUNITY_DIR

    @app.get("/api/store")
    async def store_list(
        q: str = Query("", description="Search query"),
        category: str = Query("", description="Filter by category"),
        tag: str = Query("", description="Filter by tag"),
    ):
        """List community apps with search, category, and tag filtering."""
        from phoenix.shop import search_apps

        catalog = await community_catalog()
        apps = await asyncio.to_thread(search_apps, catalog, q, category, tag)

        # Check which are already installed
        installed = {a.name for a in get_svc().list_apps()}

        return [
            {
                "name": a.name,
                "summary": a.summary,
                "description": a.description,
                "author": a.author,
                "category": a.category,
                "tags": a.tags,
                "supports_2x": a.supports_2x,
                "installed": a.name in installed or a.name.replace("-", "_") in installed,
            }
            for a in apps
        ]

    @app.get("/api/store/categories")
    async def store_categories():
        """List all available categories."""
        from phoenix.shop import list_categories

        return await asyncio.to_thread(list_categories, await community_catalog())

    @app.post("/api/store/{name}/install")
    async def store_install(name: str):
        """Import a community app and register it."""
        _require_id(name, "community app name")
        from phoenix.shop import import_app
        from phoenix.models import REFRESH_PRESETS

        svc = get_svc()
        safe_name = _require_id(name.replace("-", "_"), "app name")

        # Check if already installed
        if svc.app_db.get(safe_name) is not None:
            return {"error": f"'{name}' is already installed"}

        catalog = await community_catalog()
        try:
            await asyncio.to_thread(import_app, catalog, name, APPS_DIR)
        except ValueError as e:
            return {"error": str(e)}

        # Register with community source and ambient refresh
        app_config = svc.create_app(
            safe_name,
            source="community",
            refresh_interval=REFRESH_PRESETS["ambient"],
        )

        # Render initial preview
        try:
            await asyncio.to_thread(svc.render_preview, safe_name)
        except Exception:
            pass

        return _serialize_app(app_config)

    @app.post("/api/store/{name}/preview")
    async def store_preview(name: str):
        """Render a preview of a community app without installing it."""
        _require_id(name, "community app name")
        from phoenix.shop import _resolve_app_dir
        from phoenix.paths import output_path as _output_path
        import shutil

        catalog = await community_catalog()
        try:
            app_dir = _resolve_app_dir(catalog, name)
        except ValueError as e:
            return {"error": str(e)}

        apps_root = (catalog / "apps").resolve()
        star_files = [sf for sf in app_dir.glob("*.star") if sf.resolve().is_relative_to(apps_root)]
        if not star_files:
            return {"error": f"No .star file found for '{name}'"}

        # Copy .star to apps dir temporarily for rendering
        safe_name = _require_id(name.replace("-", "_"), "app name")
        tmp_star = ensure_within(APPS_DIR, APPS_DIR / f"{safe_name}.star", "preview app path")
        already_exists = tmp_star.exists()

        if not already_exists:
            shutil.copy(star_files[0], tmp_star)

        try:
            await asyncio.to_thread(get_svc().render_preview, safe_name)
            if not _output_path(safe_name).exists():
                return {"info": f"{name}: no output (conditional skip)"}
            return {"name": safe_name, "preview": True}
        except Exception as e:
            return {"error": str(e)}
        finally:
            if not already_exists and tmp_star.exists():
                if get_svc().app_db.get(safe_name) is None:
                    tmp_star.unlink()

    @app.post("/api/store/sync")
    async def store_sync():
        """Pull latest community apps."""
        await community_catalog(refresh=True)
        return {"ok": True}

    # -- Config --

    @app.get("/api/config")
    async def get_config(device: str | None = Query(None)):
        device = _optional_device_id(device)
        if device:
            cfg = _device_config(device)
            return cfg if cfg is not None else {"error": f"no device {device}"}
        cfg = get_svc().get_display_config()
        return {"layout_mode": cfg.layout_mode, "cycle_interval": cfg.cycle_interval, "brightness": cfg.brightness}

    @app.put("/api/config")
    async def update_config(request: Request, device: str | None = Query(None)):
        device = _optional_device_id(device)
        body = await request.json()
        if device:
            fields = {k: body[k] for k in ("layout_mode", "cycle_interval", "brightness", "single_app") if k in body}
            if "single_app" in fields:
                _validate_single_app(device, fields["single_app"])
            get_device_db().update(device, **fields)
            cfg = _device_config(device)
            return cfg if cfg is not None else {"error": f"no device {device}"}
        cfg = get_svc().update_display_config(**body)
        return {"layout_mode": cfg.layout_mode, "cycle_interval": cfg.cycle_interval, "brightness": cfg.brightness}

    # -- Devices (physical panels) --

    def _serialize_device(d: dict) -> dict:
        return {
            "id": d["id"],
            "name": d["name"],
            "backend": d["backend"],
            "brightness": d["brightness"],
            "brightness_schedule": brightness_schedule_for(d),
            "layout_mode": d["layout_mode"],
            "single_app": d["single_app"],
            "cycle_interval": d["cycle_interval"],
            "mirror_of": d["mirror_of"],
            "sort_order": d["sort_order"],
            "enabled": bool(d["enabled"]),
            "content_mode": d["content_mode"] if "content_mode" in d.keys() else "apps",
            "audio_mode": d["audio_mode"] if "audio_mode" in d.keys() else "bars",
            "address": d["address"] if "address" in d.keys() else "",
        }

    @app.get("/api/settings/display")
    async def get_display_settings():
        return {
            "settings": get_device_db().get_display_settings(),
            "timezones": sorted(available_timezones() | {"UTC"}),
        }

    @app.put("/api/settings/display")
    async def update_display_settings(settings: DisplaySettings):
        get_device_db().set_display_settings(settings)
        return settings

    @app.get("/api/devices")
    async def list_devices():
        return [_serialize_device(d) for d in get_device_db().list_devices()]

    @app.post("/api/devices")
    async def create_device(request: Request):
        body = await request.json()
        device_id = body.get("id")
        name = body.get("name")
        backend = body.get("backend", "web")
        if not device_id or not name:
            raise HTTPException(status_code=400, detail="id and name are required")
        _require_id(str(device_id), "device id")
        ddb = get_device_db()
        if ddb.get(device_id) is not None:
            return {"error": f"device '{device_id}' already exists"}
        if body.get("mirror_of"):
            _require_id(str(body["mirror_of"]), "mirror_of device id")
        extra = {
            k: body[k]
            for k in ("brightness", "layout_mode", "cycle_interval", "mirror_of", "sort_order", "enabled")
            if k in body
        }
        return _serialize_device(ddb.create(device_id, name, backend, **extra))

    @app.get("/api/devices/{device_id}")
    async def get_device(device_id: str):
        _require_id(device_id, "device id")
        dev = get_device_db().get(device_id)
        return _serialize_device(dev) if dev else {"error": f"no device {device_id}"}

    @app.put("/api/devices/{device_id}")
    async def update_device(device_id: str, request: Request):
        _require_id(device_id, "device id")
        body = await request.json()
        if body.get("mirror_of"):
            _require_id(str(body["mirror_of"]), "mirror_of device id")
        if "single_app" in body:
            _validate_single_app(device_id, body["single_app"])
        dev = get_device_db().update(device_id, **body)
        return _serialize_device(dev) if dev else {"error": f"no device {device_id}"}

    @app.delete("/api/devices/{device_id}")
    async def delete_device(device_id: str):
        _require_id(device_id, "device id")
        get_device_db().delete(device_id)
        return {"ok": True, "deleted": device_id}

    @app.put("/api/devices/{device_id}/brightness-schedule")
    async def update_brightness_schedule(device_id: str, schedule: BrightnessSchedule):
        _require_id(device_id, "device id")
        ddb = get_device_db()
        device = ddb.get(device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="Panel does not exist")
        if schedule.enabled and device["backend"] not in BRIGHTNESS_SCHEDULE_BACKENDS:
            raise HTTPException(status_code=422, detail="Brightness scheduling requires a WLED or serial panel")
        if not ddb.set_brightness_schedule(device_id, schedule):
            raise HTTPException(status_code=404, detail="Panel does not exist")
        return schedule

    # -- Realtime state push (replaces client polling) --

    @app.websocket("/ws/state")
    async def ws_state(ws: WebSocket):
        """Push {apps, config, now_playing} on connect and whenever it changes,
        with a heartbeat every ~15s. One socket replaces per-client polling.
        Pass ?device=<id> to scope the push to a single panel."""
        if _is_cross_origin_headers(ws.headers):
            await ws.close(code=1008)
            return
        device = ws.query_params.get("device") or None
        if device is not None:
            try:
                require_identifier(device, "device id")
            except ValueError:
                await ws.close(code=1008)
                return
        await ws.accept()
        last_sig: str | None = None
        ticks = 0
        try:
            while True:
                svc = get_svc()
                if device:
                    apps = _device_apps(device)
                    config = _device_config(device) or {
                        "layout_mode": "cycle", "cycle_interval": 10, "brightness": 128,
                    }
                else:
                    cfg = svc.get_display_config()
                    apps = [_serialize_app(a) for a in svc.list_apps()]
                    config = {
                        "layout_mode": cfg.layout_mode,
                        "cycle_interval": cfg.cycle_interval,
                        "brightness": cfg.brightness,
                    }
                current = _read_now_playing(device)
                payload = {
                    "apps": apps,
                    "config": config,
                    "now_playing": current,
                    "now_playing_is_live": _is_live_app_name(current),
                }
                if publisher and device == settings.node_device:
                    payload["node_sync"] = publisher.sync_status
                    drift = publisher.drift
                    if drift and drift.outdated:
                        payload["node_drift"] = drift.model_dump()
                # change detection ignores the humanized/volatile timestamps
                sig = json.dumps(
                    {
                        "a": [
                            {
                                k: v
                                for k, v in a.items()
                                if k not in ("last_updated", "last_updated_human", "last_healthy_human", "health_checked_at")
                            }
                            for a in apps
                        ],
                        "c": payload["config"],
                        "n": payload["now_playing"],
                        "node_sync": payload.get("node_sync"),
                        "node_drift": payload.get("node_drift"),
                    },
                    default=str,
                    sort_keys=True,
                )
                ticks += 1
                if sig != last_sig or ticks >= 15:
                    await ws.send_json(payload)
                    last_sig = sig
                    ticks = 0
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    # -- Vue dashboard --

    def _missing_frontend_response() -> HTMLResponse:
        return HTMLResponse(
            """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Phoenix dashboard not built</title>
    <style>
      body { font-family: system-ui, sans-serif; margin: 3rem; max-width: 42rem; line-height: 1.5; }
      code { background: #f0f2f5; padding: 0.1rem 0.3rem; border-radius: 0.25rem; }
    </style>
  </head>
  <body>
    <h1>Phoenix dashboard is not built</h1>
    <p>Run <code>cd frontend &amp;&amp; bun install &amp;&amp; bun run build</code>, then restart <code>phoenix dashboard</code>.</p>
  </body>
</html>
            """.strip(),
            status_code=503,
        )

    def _frontend_index_response() -> FileResponse | HTMLResponse:
        index_file = phoenix_paths.FRONTEND_DIST_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file, headers={"Cache-Control": "no-cache"})
        return _missing_frontend_response()

    def _frontend_public_file(path: str) -> FileResponse | None:
        if "/" in path or "\\" in path:
            return None
        candidate = phoenix_paths.FRONTEND_DIST_DIR / path
        if candidate.is_file() and candidate.name != "index.html":
            return FileResponse(candidate)
        return None

    def _reserved_frontend_path(path: str) -> bool:
        reserved = ("api", "assets", "data", "proxy", "static", "ws")
        return any(path == prefix or path.startswith(f"{prefix}/") for prefix in reserved)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return _frontend_index_response()

    @app.get("/{path:path}", response_class=HTMLResponse)
    async def frontend_spa(path: str):
        if _reserved_frontend_path(path):
            raise HTTPException(status_code=404)
        if public_file := _frontend_public_file(path):
            return public_file
        return _frontend_index_response()

    return app
