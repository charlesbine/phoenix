"""Push a paired serial display's playback state from the dashboard to its local USB player."""

import hashlib
import logging
import os
import ssl
import subprocess
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from phoenix.db import AppDatabase, DeviceDatabase
from phoenix.models import (
    AppConfig, BrightnessSchedule, DisplaySettings, brightness_schedule_for, display_settings_from_json,
)
from phoenix.paths import PACKAGE_DIR, REPO_DIR, is_valid_identifier, output_path, show_now_file
from phoenix.settings import Settings

NODE_PATH = "/api/display-node"
MAX_FRAME_BYTES = 32 * 1024 * 1024
NODE_TIMEOUT = httpx.Timeout(connect=4.0, read=15.0, write=30.0, pool=4.0)
LEGACY_LIVE_RUNTIMES: frozenset[str] = frozenset({"live_audio", "live_nowplaying"})
NODE_CAPABILITIES: tuple[str, ...] = ("single_app",)
_FINGERPRINT_SKIP_DIRS = frozenset({"__pycache__", "outputs", "data", "logs"})
_NODE_APP_HEALTH_FIELDS = {
    "skip_when_unhealthy",
    "health_status",
    "health_reason",
    "last_healthy",
    "health_checked_at",
}
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def package_fingerprint() -> str:
    """Deterministic short hash of Phoenix's Python source tree."""
    digest = hashlib.sha256()
    root = PACKAGE_DIR
    files: list[tuple[str, Path]] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if any(part in _FINGERPRINT_SKIP_DIRS or part.startswith("._") for part in rel.parts):
            continue
        files.append((rel.as_posix(), path))
    for rel_posix, path in sorted(files):
        digest.update(rel_posix.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:12]


@lru_cache(maxsize=1)
def code_version() -> str:
    """Return a short revision identifier for this Phoenix installation."""
    env_ver = os.environ.get("PHOENIX_CODE_VERSION", "").strip()
    if env_ver:
        return env_ver[:40]
    version_file = PACKAGE_DIR / "VERSION"
    if version_file.is_file():
        file_ver = version_file.read_text(encoding="utf-8", errors="ignore").strip()
        if file_ver:
            return file_ver[:40]
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_DIR), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        sha = proc.stdout.strip()
        if proc.returncode == 0 and sha:
            return sha[:40]
    except (OSError, subprocess.SubprocessError):
        pass
    return f"src-{package_fingerprint()}"


class NodeCommand(BaseModel):
    name: str
    revision: int


class NodeState(BaseModel):
    layout_mode: Literal["cycle", "random", "single"]
    cycle_interval: int = Field(gt=0)
    brightness: int = Field(ge=0, le=255)
    enabled: bool
    brightness_schedule: BrightnessSchedule | None
    display_settings: DisplaySettings | None = None
    apps: list[AppConfig]
    frames: dict[str, str]
    show_now: NodeCommand | None = None
    single_app: str | None = None

    def payload(self) -> str:
        # Keep wire payloads and revision hashes compatible with older peers
        # that predate single_app and data-ingress health fields on AppConfig.
        exclude: dict[str, object] = {"apps": {"__all__": _NODE_APP_HEALTH_FIELDS}}
        if self.single_app is None:
            exclude["single_app"] = True
        return self.model_dump_json(exclude=exclude)

    def revision(self) -> str:
        return hashlib.sha256(self.payload().encode()).hexdigest()


class NodeStatus(BaseModel):
    revision: str | None = None
    now_playing: str | None = None
    frames: dict[str, str] = Field(default_factory=dict)
    code_version: str | None = None
    code_fingerprint: str | None = None
    supported_runtimes: list[str] | None = None
    capabilities: list[str] | None = None


class NodeDrift(BaseModel):
    outdated: bool = False
    controller_version: str | None = None
    node_version: str | None = None
    version_mismatch: bool = False
    missing_runtimes: list[str] = Field(default_factory=list)
    unsupported_apps: list[str] = Field(default_factory=list)
    missing_capabilities: list[str] = Field(default_factory=list)
    reason: str | None = None


def evaluate_node_drift(
    report: NodeStatus | None,
    state: NodeState | None,
    *,
    controller_version: str | None = None,
    controller_fingerprint: str | None = None,
) -> NodeDrift | None:
    """Compare a paired node's advertised capabilities/version against what the controller expects."""
    if report is None:
        return None
    ctrl_ver = controller_version if controller_version is not None else code_version()
    ctrl_fp = controller_fingerprint if controller_fingerprint is not None else package_fingerprint()
    reported_runtimes = (
        set(report.supported_runtimes) if report.supported_runtimes is not None else set(LEGACY_LIVE_RUNTIMES)
    )
    reported_caps = set(report.capabilities) if report.capabilities is not None else set()

    missing_by_runtime: dict[str, list[str]] = {}
    unsupported_apps: set[str] = set()
    missing_capabilities: list[str] = []

    if state is not None:
        requested = state.show_now.name if state.show_now else None
        for app in state.apps:
            if not (app.enabled or app.name == requested):
                continue
            if app.runtime.startswith("live_") and app.runtime not in reported_runtimes:
                missing_by_runtime.setdefault(app.runtime, []).append(app.name)
                unsupported_apps.add(app.name)
        if (state.layout_mode == "single" or state.single_app is not None) and "single_app" not in reported_caps:
            missing_capabilities.append("single_app")

    legacy_node = report.code_fingerprint is None and report.code_version is None
    if report.code_fingerprint is not None and ctrl_fp is not None:
        version_mismatch = report.code_fingerprint != ctrl_fp
    elif legacy_node:
        version_mismatch = True
    else:
        version_mismatch = bool(ctrl_ver and report.code_version != ctrl_ver)

    parts: list[str] = []
    for runtime in sorted(missing_by_runtime):
        app_list = ", ".join(sorted(missing_by_runtime[runtime]))
        parts.append(f"missing {runtime} ({app_list})")
    for cap in missing_capabilities:
        parts.append(f"missing {cap} support")
    if version_mismatch:
        if legacy_node:
            parts.append(f"legacy player (controller {ctrl_ver})")
        else:
            node_label = report.code_version or report.code_fingerprint or "unknown"
            parts.append(f"version {node_label} != {ctrl_ver}")

    missing_runtimes = sorted(missing_by_runtime)
    outdated = bool(missing_runtimes or missing_capabilities or version_mismatch)
    return NodeDrift(
        outdated=outdated,
        controller_version=ctrl_ver,
        node_version=report.code_version or report.code_fingerprint,
        version_mismatch=version_mismatch,
        missing_runtimes=missing_runtimes,
        unsupported_apps=sorted(unsupported_apps),
        missing_capabilities=missing_capabilities,
        reason="; ".join(parts) if parts else None,
    )


def valid_name(name: str) -> bool:
    return is_valid_identifier(name)


def frame_version(path: Path) -> str | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return f"{stat.st_mtime_ns:x}-{stat.st_size:x}" if 0 < stat.st_size <= MAX_FRAME_BYTES else None


def read_node_token(settings: Settings) -> str:
    if not settings.node_token_file:
        raise ValueError("Display node token file is required")
    token = Path(settings.node_token_file).read_text().strip()
    if len(token) < 32:
        raise ValueError("Display node token must be at least 32 characters")
    return token


def read_text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(value)
        staged.replace(path)


def build_state(device_id: str) -> NodeState:
    devices = DeviceDatabase()
    device = devices.get(device_id)
    if device is None or device["backend"] != "serial":
        raise ValueError("Paired serial display does not exist")
    definitions = AppDatabase()
    apps = []
    frames = {}
    command = None
    requested = show_now_file(device_id)
    requested_name = read_text(requested)
    for member in devices.list_apps(device_id):
        name = member["app_name"]
        app = definitions.get(name)
        if app is None or not valid_name(name):
            continue
        effective_enabled = bool(member["enabled"]) and not app.is_skipped_unhealthy
        apps.append(app.model_copy(update={
            "enabled": effective_enabled,
            "priority": member["priority"],
            "sort_order": member["sort_order"],
            "last_updated": None,
            "last_healthy": None,
            "health_checked_at": None,
            "health_reason": "",
            "pixlet_config": app.pixlet_config if app.runtime.startswith("live_") else {},
        }))
        if (effective_enabled or name == requested_name) and not app.runtime.startswith("live_"):
            if version := frame_version(output_path(name)):
                frames[name] = version
        if name == requested_name and (name in frames or app.runtime.startswith("live_")):
            command = NodeCommand(name=name, revision=requested.stat().st_mtime_ns)

    return NodeState(
        layout_mode=device["layout_mode"], cycle_interval=device["cycle_interval"],
        brightness=device["brightness"], enabled=bool(device["enabled"]),
        brightness_schedule=brightness_schedule_for(device),
        display_settings=display_settings_from_json(device.get("display_settings")),
        apps=apps, frames=frames, show_now=command,
        single_app=device["single_app"],
    )


class NodePublisher:
    """Send controls on demand and refresh renders/status in the background."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.report: NodeStatus | None = None
        self._last_state: NodeState | None = None
        self.pending = True
        self._wake = Event()
        self._stop = Event()

    @property
    def drift(self) -> NodeDrift | None:
        return evaluate_node_drift(self.report, self._last_state)

    @property
    def sync_status(self) -> str:
        if self.report is None:
            return "offline"
        if self.pending or self._wake.is_set():
            return "pending"
        drift = self.drift
        if drift and drift.outdated:
            return "outdated"
        return "synced"

    def notify(self) -> None:
        self._wake.set()

    def start(self) -> None:
        Thread(target=self._run, daemon=True, name="phoenix-node-publisher").start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def sync_once(self, client: httpx.Client) -> None:
        response = client.get(f"{NODE_PATH}/status")
        response.raise_for_status()
        self.report = NodeStatus.model_validate(response.json())
        state = build_state(self.settings.node_device)
        self._last_state = state
        self.pending = self.report.revision != state.revision() or any(
            self.report.frames.get(name) != version for name, version in state.frames.items()
        )
        if not self.pending:
            return

        for name, version in state.frames.items():
            if self.report.frames.get(name) == version:
                continue
            with output_path(name).open("rb") as artifact:
                response = client.put(f"{NODE_PATH}/frames/{name}", params={"version": version},
                                      content=artifact)
            response.raise_for_status()

        response = client.put(f"{NODE_PATH}/state", content=state.payload(),
                              headers={"Content-Type": "application/json"})
        response.raise_for_status()
        self.report = NodeStatus.model_validate(response.json())
        self.pending = self.report.revision != state.revision()

    def _run(self) -> None:
        if not self.settings.node_url.startswith("https://") or not self.settings.node_ca_file:
            logger.error("Display node publishing requires an HTTPS origin and trusted certificate file")
            return
        context = ssl.create_default_context(cafile=self.settings.node_ca_file)
        headers = {"Authorization": f"Bearer {read_node_token(self.settings)}"}
        with httpx.Client(base_url=self.settings.node_url, headers=headers, timeout=NODE_TIMEOUT,
                          verify=context, trust_env=False) as client:
            failed = False
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    self.sync_once(client)
                    if failed:
                        logger.info("Display node reconnected")
                    failed = False
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    if not failed:
                        logger.warning("Display node sync failed: %s", exc)
                    failed = True
                    self.report = None
                    self.pending = True
                self._wake.wait(2 if not failed else 4)
