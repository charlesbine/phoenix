"""MQTT client — persistent connection to broker, stores last messages, handles notifications.

Runs as a background task inside the dashboard process. Two purposes:
1. phoenix/notify topic → notification queue → display interrupt
2. Arbitrary topic subscriptions → mqtt_messages table → panel data source
"""

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterator

import paho.mqtt.client as mqtt

from phoenix.db import DeviceDatabase
from phoenix.mqtt_panels import PanelLights
from phoenix.paths import DB_PATH
from phoenix.settings import Settings

logger = logging.getLogger(__name__)

MQTT_DB = DB_PATH  # share the main DB

_MQTT_SCHEMA = """
CREATE TABLE IF NOT EXISTS mqtt_messages (
    topic TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    received_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#FFFFFF',
    duration INTEGER NOT NULL DEFAULT 10,
    layout TEXT NOT NULL DEFAULT 'marquee',
    created_at REAL NOT NULL,
    displayed INTEGER NOT NULL DEFAULT 0
);
"""

_schema_initialized = False


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    global _schema_initialized
    conn = sqlite3.connect(str(MQTT_DB), timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        if not _schema_initialized:
            conn.executescript(_MQTT_SCHEMA)
            _schema_initialized = True
        yield conn
    finally:
        conn.close()


def store_message(topic: str, payload: str) -> None:
    """Store the last message for a topic."""
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mqtt_messages (topic, payload, received_at) VALUES (?, ?, ?)",
            (topic, payload, time.time()),
        )
        conn.commit()


def get_message_with_meta(topic: str) -> tuple[dict, float] | None:
    """Get the last message and received_at epoch timestamp for a topic."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT payload, received_at FROM mqtt_messages WHERE topic = ?", (topic,)
        ).fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(row["payload"])
        if not isinstance(parsed, dict):
            parsed = {"_raw": parsed}
    except (json.JSONDecodeError, TypeError):
        parsed = {"_raw": row["payload"]}
    return parsed, float(row["received_at"])


def get_message(topic: str) -> dict | None:
    """Get the last message for a topic. Returns parsed JSON or {"_raw": string}."""
    entry = get_message_with_meta(topic)
    return entry[0] if entry is not None else None


def push_notification(text: str, color: str = "#FFFFFF", duration: int = 20, layout: str = "marquee") -> None:
    """Queue a notification for display."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO notifications (text, color, duration, layout, created_at) VALUES (?, ?, ?, ?, ?)",
            (text, color, duration, layout, time.time()),
        )
        conn.commit()
    logger.info("[notify] Queued: %s", text[:80])


def pop_notification() -> dict | None:
    """Get the next undisplayed notification, mark it as displayed."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM notifications WHERE displayed = 0 ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE notifications SET displayed = 1 WHERE id = ?", (row["id"],))
        conn.commit()
        return {
            "id": row["id"],
            "text": row["text"],
            "color": row["color"],
            "duration": row["duration"],
            "layout": row["layout"],
        }


def list_notifications(limit: int = 20) -> list[dict]:
    """Get recent notifications for the dashboard."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {
                "id": r["id"],
                "text": r["text"],
                "color": r["color"],
                "duration": r["duration"],
                "layout": r["layout"],
                "created_at": r["created_at"],
                "displayed": bool(r["displayed"]),
            }
            for r in rows
        ]


class MQTTClient:
    """Manages the persistent MQTT connection and topic subscriptions."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._client: mqtt.Client | None = None
        self._subscribed_topics: set[str] = set()
        self._lock = threading.Lock()
        self._panels: PanelLights | None = None
        self._stop = threading.Event()
        self._state_thread: threading.Thread | None = None

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected()

    def start(self) -> None:
        """Start the MQTT client in a background thread."""
        if self._client is not None:
            return
        if not self._settings.mqtt_broker:
            logger.info("[mqtt] No broker configured, MQTT disabled")
            return

        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self._stop.clear()
        self._panels = PanelLights(DeviceDatabase(), self._publish_panel)
        self._client.will_set(PanelLights.availability, "offline", qos=1, retain=True)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect

        if self._settings.mqtt_tls:
            import ssl
            self._client.tls_set(cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS_CLIENT)

        if self._settings.mqtt_username:
            self._client.username_pw_set(
                self._settings.mqtt_username,
                self._settings.mqtt_password,
            )

        try:
            self._client.connect_async(
                self._settings.mqtt_broker,
                self._settings.mqtt_port,
            )
            self._client.loop_start()
            logger.info("[mqtt] Connecting to %s:%d", self._settings.mqtt_broker, self._settings.mqtt_port)

            # Start periodic state publisher
            self._state_thread = threading.Thread(target=self._state_publish_loop, daemon=True)
            self._state_thread.start()
        except Exception:
            logger.exception("[mqtt] Failed to connect")

    def stop(self) -> None:
        self._stop.set()
        if self._state_thread:
            self._state_thread.join()
        if self._client:
            if self.connected:
                ack = self._client.publish(PanelLights.availability, "offline", qos=1, retain=True)
                if ack.rc == mqtt.MQTT_ERR_SUCCESS:
                    ack.wait_for_publish(timeout=2)
            self._client.disconnect()
            self._client.loop_stop()
            self._client = None

    def subscribe(self, topic: str) -> None:
        """Subscribe to an additional topic (for panel data sources)."""
        with self._lock:
            if topic in self._subscribed_topics:
                return
            self._subscribed_topics.add(topic)
        if self._client and self._client.is_connected():
            self._client.subscribe(topic)
            logger.info("[mqtt] Subscribed to %s", topic)

    def _state_publish_loop(self) -> None:
        """Periodically publish state to HA (every 5s)."""
        while not self._stop.wait(5):
            if self.connected:
                try:
                    self.publish_ha_state()
                except Exception:
                    logger.debug("[mqtt] State publish failed, will retry")

    def _publish_panel(self, topic: str, payload: str) -> None:
        if self._client:
            self._client.publish(topic, payload, qos=1, retain=True)

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        """Publish a message."""
        if self._client and self._client.is_connected():
            self._client.publish(topic, payload, retain=retain)

    def publish_ha_state(self) -> None:
        """Publish current state to HA state topics."""
        from phoenix.db import ConfigDatabase, AppDatabase

        if self._panels:
            self._panels.sync()

        config_db = ConfigDatabase()
        app_db = AppDatabase()
        config = config_db.get()

        # Light state
        brightness = config.brightness
        light_state = json.dumps({
            "state": "ON" if brightness > 0 else "OFF",
            "brightness": brightness,
        })
        self.publish("phoenix/light/state", light_state, retain=True)

        # Current app
        from phoenix.paths import DATA_DIR
        current_app_file = DATA_DIR / "output" / "current_app.txt"
        current_app = current_app_file.read_text().strip() if current_app_file.exists() else ""
        self.publish("phoenix/now_playing/state", current_app, retain=True)

        # Layout mode
        self.publish("phoenix/mode/state", config.layout_mode, retain=True)

        # Update app select entity with current app list
        apps = app_db.list_apps()
        active_names = [a.name for a in apps if a.enabled and a.active and not a.is_skipped_unhealthy]
        if active_names:
            device = {
                "identifiers": ["phoenix_display"],
                "name": "Phoenix",
                "model": "64x64 HUB75 via Matrix Portal M4",
                "manufacturer": "DIY",
            }
            self.publish("homeassistant/select/phoenix/app/config", json.dumps({
                "name": "Current App",
                "unique_id": "phoenix_current_app",
                "state_topic": "phoenix/now_playing/state",
                "command_topic": "phoenix/app/set",
                "options": active_names,
                "icon": "mdi:apps",
                "device": device,
            }), retain=True)

    def _publish_ha_discovery(self) -> None:
        """Publish HA MQTT auto-discovery configs."""
        device = {
            "identifiers": ["phoenix_display"],
            "name": "Phoenix",
            "model": "64x64 HUB75 via Matrix Portal M4",
            "manufacturer": "DIY",
        }

        # Light entity (brightness + on/off)
        self.publish("homeassistant/light/phoenix/display/config", json.dumps({
            "name": "Display",
            "unique_id": "phoenix_display",
            "schema": "json",
            "state_topic": "phoenix/light/state",
            "command_topic": "phoenix/light/set",
            "brightness": True,
            "brightness_scale": 255,
            "icon": "mdi:led-strip-variant",
            "device": device,
        }), retain=True)

        # Sensor: now playing (read only)
        self.publish("homeassistant/sensor/phoenix/now_playing/config", json.dumps({
            "name": "Now Playing",
            "unique_id": "phoenix_now_playing",
            "state_topic": "phoenix/now_playing/state",
            "icon": "mdi:play-circle",
            "device": device,
        }), retain=True)

        # Select: layout mode
        self.publish("homeassistant/select/phoenix/mode/config", json.dumps({
            "name": "Layout Mode",
            "unique_id": "phoenix_layout_mode",
            "state_topic": "phoenix/mode/state",
            "command_topic": "phoenix/mode/set",
            "options": ["cycle", "random", "single"],
            "icon": "mdi:view-carousel",
            "device": device,
        }), retain=True)

        # Select: switch app
        self.publish("homeassistant/select/phoenix/app/config", json.dumps({
            "name": "Current App",
            "unique_id": "phoenix_current_app",
            "state_topic": "phoenix/now_playing/state",
            "command_topic": "phoenix/app/set",
            "options": [],  # Will be updated dynamically
            "icon": "mdi:apps",
            "device": device,
        }), retain=True)

        logger.info("[mqtt] Published HA discovery configs")

    def _handle_ha_command(self, topic: str, payload: str) -> None:
        """Handle commands from HA."""
        from phoenix.db import ConfigDatabase, AppDatabase

        if topic == "phoenix/light/set":
            try:
                data = json.loads(payload)
                config_db = ConfigDatabase()

                if data.get("state") == "OFF":
                    config_db.update(brightness=0)
                elif data.get("state") == "ON":
                    brightness = data.get("brightness", 255)
                    if brightness == 0:
                        brightness = 255
                    config_db.update(brightness=brightness)
                elif "brightness" in data:
                    config_db.update(brightness=data["brightness"])

                self.publish_ha_state()
            except Exception:
                logger.exception("[mqtt] Failed to handle light command")

        elif topic == "phoenix/mode/set":
            try:
                config_db = ConfigDatabase()
                config_db.update(layout_mode=payload.strip())
                self.publish_ha_state()
            except Exception:
                logger.exception("[mqtt] Failed to handle mode command")

        elif topic == "phoenix/app/set":
            try:
                app_name = payload.strip()
                config_db = ConfigDatabase()
                config_db.update(layout_mode="single")
                # Set the requested app as the only active one... actually,
                # just switch to single mode. The display manager will pick
                # the first active app. We need to reorder so this app is first.
                app_db = AppDatabase()
                app_db.upsert(app_name, sort_order=-1)  # Put it first
                self.publish_ha_state()
            except Exception:
                logger.exception("[mqtt] Failed to handle app command")

    def _on_connect(self, client: mqtt.Client, userdata: object, flags: object, rc: object, properties: object = None) -> None:
        if rc != 0:
            logger.warning("[mqtt] Broker refused connection: %s", rc)
            return
        logger.info("[mqtt] Connected to broker")
        if self._panels:
            client.subscribe(f"{PanelLights.base}/+/set", qos=1)
            client.subscribe(f"{PanelLights.discovery}/+/config", qos=1)
            self._panels.sync(force=True)
            self._publish_panel(PanelLights.availability, "online")
        # Subscribe to notify topic
        notify_topic = self._settings.mqtt_notify_topic
        client.subscribe(notify_topic)
        self._subscribed_topics.add(notify_topic)
        logger.info("[mqtt] Subscribed to %s", notify_topic)

        # Subscribe to HA command topics
        for cmd_topic in ("phoenix/light/set", "phoenix/mode/set", "phoenix/app/set"):
            client.subscribe(cmd_topic)

        # Re-subscribe to any panel topics
        with self._lock:
            for topic in self._subscribed_topics:
                client.subscribe(topic)

        # Publish HA discovery and initial state
        self._publish_ha_discovery()
        self.publish_ha_state()

    def _on_message(self, client: mqtt.Client, userdata: object, msg: mqtt.MQTTMessage) -> None:
        payload = msg.payload.decode("utf-8", errors="replace")
        logger.debug("[mqtt] %s: %s", msg.topic, payload[:200])

        if self._panels and self._panels.handle(msg.topic, payload, retained=bool(msg.retain)):
            return

        # Store last message for all topics
        store_message(msg.topic, payload)

        # Handle HA commands
        if msg.topic.startswith("phoenix/") and msg.topic.endswith("/set"):
            self._handle_ha_command(msg.topic, payload)
            return

        # Handle notifications
        if msg.topic == self._settings.mqtt_notify_topic:
            self._handle_notification(payload)

    def _on_disconnect(self, client: mqtt.Client, userdata: object, flags: object, rc: object, properties: object = None) -> None:
        if rc != 0:
            logger.warning("[mqtt] Unexpected disconnect (rc=%s), will reconnect", rc)

    def _handle_notification(self, payload: str) -> None:
        """Parse notification payload and queue it."""
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                push_notification(
                    text=data.get("text", payload),
                    color=data.get("color", "#FFFFFF"),
                    duration=data.get("duration", 10),
                    layout=data.get("layout", "marquee"),
                )
                return
        except json.JSONDecodeError:
            pass
        # Plain string message
        push_notification(text=payload)


# Singleton
_mqtt_client: MQTTClient | None = None


def get_mqtt_client(settings: Settings | None = None) -> MQTTClient:
    global _mqtt_client
    if _mqtt_client is None:
        _mqtt_client = MQTTClient(settings or Settings())
    return _mqtt_client
