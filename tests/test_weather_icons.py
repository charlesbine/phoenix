import json

import pytest
from PIL import Image

from phoenix.apps import weather_icons
from phoenix.cache import CacheResponse
from phoenix.models import DataIngressError
from phoenix.settings import Settings


def weather(code="116"):
    return json.dumps({"current_condition": [{
        "temp_C": "17", "temp_F": "63", "weatherCode": code, "humidity": "78",
        "windspeedKmph": "13", "windspeedMiles": "8",
    }]}).encode()


def test_weather_request_and_visible_inputs(monkeypatch):
    calls = []

    def fetch(url, ttl):
        calls.append((url, ttl))
        return CacheResponse(200, weather(), "application/json", 0)

    monkeypatch.setattr(weather_icons, "cache_get_meta", fetch)
    settings = Settings(_env_file=None)
    default = weather_icons.prepare(settings, {"location": " "})
    assert default.inputs == ("SAN FRANCISCO", "Partly cloudy", 17, "C", 78, 13)
    us = weather_icons.prepare(settings, {"location": " New York, NY ", "units": "u"})
    assert us.inputs == ("NEW YORK, NY", "Partly cloudy", 63, "F", 78, 8)
    assert calls == [
        ("https://wttr.in/San+Francisco?format=j1", 900),
        ("https://wttr.in/New+York%2C+NY?format=j1", 900),
    ]


def test_conditions_have_distinct_art_and_lossless_previews(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, magnification=3)
    output, large = tmp_path / "weather.webp", tmp_path / "big.webp"
    icons = set()
    for code in (113, 116, 119, 143, 296, 317, 338, 389):
        response = CacheResponse(200, weather(code), "application/json", 0)
        monkeypatch.setattr(weather_icons, "cache_get_meta", lambda *a, **kw: response)
        weather_icons.render(settings, {}, output, large)
        with Image.open(output) as image, Image.open(large) as preview:
            assert image.size == (64, 64)
            assert preview.size == (192, 192)
            assert image.resize(preview.size, Image.Resampling.NEAREST).tobytes() == preview.tobytes()
            icons.add(image.crop((0, 10, 31, 44)).tobytes())
    assert len(icons) == 8


@pytest.mark.parametrize("status,body,stale", [
    (503, b"error", False), (200, b"not json", False), (200, b"{}", False),
    (200, weather(), True), (200, weather("unknown"), False),
])
def test_weather_failure_preserves_last_output(tmp_path, monkeypatch, status, body, stale):
    response = CacheResponse(status, body, "application/json", 0, stale=stale)
    monkeypatch.setattr(weather_icons, "cache_get_meta", lambda *a, **kw: response)
    output = tmp_path / "weather.webp"
    output.write_bytes(b"previous")
    with pytest.raises(DataIngressError):
        weather_icons.render(Settings(_env_file=None), {}, output, tmp_path / "big.webp")
    assert output.read_bytes() == b"previous"
