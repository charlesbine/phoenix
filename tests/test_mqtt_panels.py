import json

from phoenix.db import DeviceDatabase
from phoenix.mqtt_panels import PanelLights


def test_discovery_and_dashboard_changes(tmp_path):
    db = DeviceDatabase(tmp_path / "test.db")
    db.create("panel-a", "Kitchen", "wled")
    messages = {}
    lights = PanelLights(db, messages.__setitem__)
    discovery = f"{lights.discovery}/panel-a/config"
    state = f"{lights.base}/panel-a/state"
    lights.sync()
    config = json.loads(messages[discovery])
    assert config["device"]["name"] == "Kitchen"
    assert config["command_topic"] == f"{lights.base}/panel-a/set"
    assert config["availability_topic"] == lights.availability
    messages.clear()
    lights.sync()
    assert not messages
    db.update("panel-a", name="Shelf", brightness=80, enabled=False)
    lights.sync()
    updated = json.loads(messages[discovery])
    assert updated["unique_id"] == config["unique_id"]
    assert updated["device"]["name"] == "Shelf"
    assert json.loads(messages[state]) == {"state": "OFF", "brightness": 80}
    messages.clear()
    lights.sync(force=True)
    assert discovery in messages and state in messages
    db.delete("panel-a")
    lights.sync()
    assert messages == {discovery: "", state: ""}
    # Stale discovery can outlive the process and its in-memory snapshot.
    messages.clear()
    fresh = PanelLights(db, messages.__setitem__)
    fresh.handle(discovery, json.dumps(config), retained=True)
    assert messages == {discovery: "", state: ""}


def test_commands_are_per_panel_and_preserve_brightness(tmp_path):
    db = DeviceDatabase(tmp_path / "test.db")
    db.create("desk", "Desk", "serial", brightness=90)
    db.create("clock", "Clock", "wled", brightness=64)
    lights = PanelLights(db, lambda *_: None)
    topic = f"{lights.base}/desk/set"
    for payload, enabled, brightness in [
        ({"state": "OFF", "brightness": 0}, False, 90),
        ({"state": "ON"}, True, 90),
        ({"brightness": 45}, True, 45),
        ({"brightness": 0}, False, 45),
        ({"state": "ON", "brightness": 140}, True, 140),
    ]:
        assert lights.handle(topic, json.dumps(payload), retained=False)
        row = db.get("desk")
        assert bool(row["enabled"]) == enabled and row["brightness"] == brightness
    for payload in ['null', '{}', 'hello', '{"state":"TOGGLE"}', '{"state":"OFF","brightness":999}']:
        lights.handle(topic, payload, retained=False)
    lights.handle(topic, '{"state":"OFF"}', retained=True)
    lights.handle(f"{lights.base}/missing/set", '{"state":"OFF"}', retained=False)
    assert not lights.handle("phoenix/light/set", '{"state":"OFF"}', retained=False)
    assert db.get("desk")["enabled"] and db.get("desk")["brightness"] == 140
    assert db.get("clock")["enabled"] and db.get("clock")["brightness"] == 64
    assert db.get("missing") is None
