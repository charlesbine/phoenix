"""Home Assistant MQTT lights backed by Phoenix's per-device playback controls."""

import json
import threading
from collections.abc import Callable

from phoenix.db import DeviceDatabase
from phoenix.paths import is_valid_identifier


class PanelLights:
    discovery = "homeassistant/light/phoenix_panels"
    base = "phoenix/panels"
    availability = f"{base}/status"

    def __init__(self, devices: DeviceDatabase, publish: Callable[[str, str], None]):
        self.devices = devices
        self.publish = publish
        self._published: dict[str, tuple[str, bool, int]] = {}
        self._lock = threading.Lock()

    def _remove(self, panel: str) -> None:
        self.publish(f"{self.discovery}/{panel}/config", "")
        self.publish(f"{self.base}/{panel}/state", "")

    def sync(self, *, force: bool = False) -> None:
        """Publish changes from either HA or the dashboard, retaining discovery and state."""
        with self._lock:
            current = {
                row["id"]: (row["name"], bool(row["enabled"]), row["brightness"])
                for row in self.devices.list_devices() if is_valid_identifier(row["id"])
            }
            for panel in self._published.keys() - current.keys():
                self._remove(panel)
            for panel, (name, enabled, brightness) in current.items():
                previous = self._published.get(panel)
                topic = f"{self.base}/{panel}"
                identifier = f"phoenix_panel_{panel}"
                if force or previous is None or previous[0] != name:
                    self.publish(f"{self.discovery}/{panel}/config", json.dumps({
                        "name": None, "unique_id": identifier,
                        "schema": "json", "brightness": True,
                        "command_topic": f"{topic}/set", "state_topic": f"{topic}/state",
                        "availability_topic": self.availability,
                        "device": {"identifiers": [identifier], "name": name, "manufacturer": "Phoenix"},
                    }))
                if force or previous != current[panel]:
                    self.publish(f"{topic}/state", json.dumps({
                        "state": "ON" if enabled else "OFF", "brightness": brightness,
                    }))
            self._published = current

    def handle(self, topic: str, payload: str, *, retained: bool) -> bool:
        parts = topic.split("/")
        if len(parts) == 5 and "/".join(parts[:3]) == self.discovery and parts[4] == "config":
            # A device can be removed while the broker is offline or the controller is stopped.
            panel = parts[3]
            if retained and payload and is_valid_identifier(panel) and self.devices.get(panel) is None:
                self._remove(panel)
            return True
        if len(parts) != 4 or "/".join(parts[:2]) != self.base or parts[3] != "set":
            return False
        panel = parts[2]
        if retained or not is_valid_identifier(panel):
            return True
        try:
            command = json.loads(payload)
        except ValueError:
            return True
        if not isinstance(command, dict):
            return True
        state, brightness = command.get("state"), command.get("brightness")
        if state not in (None, "ON", "OFF"):
            return True
        if brightness is not None and (type(brightness) is not int or not 0 <= brightness <= 255):
            return True
        changes = {}
        if state is not None:
            changes["enabled"] = state == "ON"
        if brightness == 0:
            changes["enabled"] = False
        elif brightness is not None and state != "OFF":
            changes["brightness"] = brightness
        if changes and self.devices.update(panel, **changes) is not None:
            self.sync()
        return True
