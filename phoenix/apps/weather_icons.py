"""Current wttr.in conditions with locally drawn pixel art."""

import json
import unicodedata
from functools import partial
from pathlib import Path
from urllib.parse import quote_plus

from PIL import Image, ImageDraw, ImageOps

from phoenix.cache import cache_get_meta
from phoenix.models import DataIngressError, PreparedRender
from phoenix.panel_render import (
    FONT_3X5, FONT_4X6, FONT_5X7, FONT_7X11, draw_text, measure_text, truncate_text,
)
from phoenix.settings import Settings

DEFAULT_LOCATION = "San Francisco"
SETTINGS_SCHEMA = [
    {
        "id": "location", "type": "text", "name": "Location", "default": DEFAULT_LOCATION,
        "desc": "City name, airport code, or postal code for wttr.in",
    },
    {
        "id": "units", "type": "dropdown", "name": "Units", "default": "m",
        "options": [
            {"value": "m", "display": "Metric (°C, km/h)"},
            {"value": "u", "display": "Imperial (°F, mph)"},
        ],
    },
]

# wttr.in uses World Weather Online codes, not WMO codes.
CONDITIONS = {
    "Sunny": {113},
    "Partly cloudy": {116},
    "Cloudy": {119, 122},
    "Fog": {143, 248, 260},
    "Rain": {176, 263, 266, 293, 296, 299, 302, 305, 308, 353, 356, 359},
    "Sleet": {182, 185, 281, 284, 311, 314, 317, 320, 350, 362, 365, 374, 377},
    "Snow": {179, 227, 230, 323, 326, 329, 332, 335, 338, 368, 371},
    "Storm": {200, 386, 389, 392, 395},
}


def prepare(settings: Settings, config: dict[str, str]) -> PreparedRender:
    location = (config.get("location") or "").strip() or DEFAULT_LOCATION
    url = f"https://wttr.in/{quote_plus(location)}?format=j1"
    imperial = config.get("units") == "u"
    unit = "F" if imperial else "C"
    try:
        response = cache_get_meta(url, ttl=900)
    except Exception as exc:
        raise DataIngressError("Could not reach wttr.in") from exc
    if response.status_code != 200 or response.stale:
        raise DataIngressError("No fresh weather data from wttr.in")
    try:
        current = json.loads(response.body)["current_condition"][0]
        code = int(current["weatherCode"])
        condition = next((name for name, codes in CONDITIONS.items() if code in codes), None)
        if code == 113 and current.get("weatherDesc") and current["weatherDesc"][0]["value"].strip() == "Clear":
            condition = "Clear"
        temperature = int(current[f"temp_{unit}"])
        humidity = int(current["humidity"])
        wind = int(current["windspeedMiles" if imperial else "windspeedKmph"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise DataIngressError("Invalid weather data from wttr.in") from exc
    if not condition or not 0 <= humidity <= 100 or not 0 <= wind <= 999:
        raise DataIngressError("Invalid weather data from wttr.in")

    # The panel's tiny bitmap font only covers Latin letters.
    title = unicodedata.normalize("NFKD", location).encode("ascii", "ignore").decode().upper()
    title = truncate_text(title[:20].strip() or "WEATHER", 60)
    inputs = (title, condition, temperature, unit, humidity, wind)
    return PreparedRender(inputs, partial(_write, settings, *inputs))


def render(settings: Settings, config: dict[str, str], output: Path, output_large: Path) -> None:
    prepare(settings, config).render(output, output_large)


def _icon(draw: ImageDraw.ImageDraw, condition: str) -> None:
    if condition == "Clear":
        draw.ellipse((5, 15, 25, 35), fill="#ffedb2")
        draw.ellipse((10, 12, 28, 30), fill="#071020")
        draw.point([(6, 14), (18, 20), (26, 27), (28, 18)], fill="white")
        return
    if condition in ("Sunny", "Partly cloudy"):
        x, y = (16, 26) if condition == "Sunny" else (12, 22)
        for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
            for sign in (-1, 1):
                reach = 8 if dx and dy else 11
                points = [(x + dx * sign * i, y + dy * sign * i) for i in (reach - 2, reach)]
                draw.line(points, fill="#ffab37", width=2)
        draw.ellipse((x - 7, y - 7, x + 7, y + 7), fill="#ffad33")
        draw.ellipse((x - 6, y - 6, x + 6, y + 5), fill="#ffe263")
        if condition == "Sunny":
            return

    # Layer the cloud's shaded base, body and highlights.
    y = {"Partly cloudy": 36, "Cloudy": 33}.get(condition, 28)
    for offset, color in ((2, "#7299cd"), (0, "#d9ecff")):
        base = y + offset
        draw.rounded_rectangle((4, base - 9, 29, base), radius=5, fill=color)
        draw.ellipse((10, base - 15, 24, base - 1), fill=color)
    draw.arc((11, y - 14, 23, y - 2), 190, 300, fill="white", width=2)

    if condition == "Fog":
        for x, y in ((4, 32), (9, 35), (5, 38)):
            draw.line((x, y, x + 19, y), fill="#a6c5eb")
    elif condition == "Storm":
        draw.polygon([(16, 26), (21, 26), (17, 32), (21, 32),
                      (12, 41), (15, 34), (11, 34)], fill="#ffda45")
    elif condition in ("Rain", "Snow", "Sleet"):
        for x, y in ((9, 34), (16, 37), (23, 34)):
            if condition == "Snow" or (condition == "Sleet" and x == 16):
                draw.line((x - 2, y, x + 2, y), fill="white")
                draw.line((x, y - 2, x, y + 2), fill="white")
            else:
                draw.line((x + 1, y - 2, x - 1, y + 2), fill="#45baff", width=2)


def _write(
    settings: Settings, title: str, condition: str, temperature: int, unit: str,
    humidity: int, wind: int, output: Path, output_large: Path,
) -> None:
    image = Image.new("RGB", (64, 64), "#071020")
    draw = ImageDraw.Draw(image)
    white, blue, mint = (249, 251, 255), (106, 200, 255), (91, 231, 192)

    def centered(x, y, text, color, font=FONT_3X5):
        draw_text(image, x - measure_text(text, font)[0] // 2, y, text, color, font)

    draw.rectangle((0, 0, 63, 9), fill="#132944")
    centered(32, 2, title, blue)
    _icon(draw, condition)
    number = f"{temperature}°"
    font = FONT_7X11 if measure_text(number, FONT_7X11)[0] <= 25 else FONT_5X7
    x = 47 - (measure_text(number, font)[0] + 6) // 2
    end = draw_text(image, x, 14, number, white, font)
    draw_text(image, end + 1, 14, unit, white, FONT_4X6)
    lines = condition.upper().split()
    for i, line in enumerate(lines):
        centered(47, 28 + 7 * i if len(lines) > 1 else 31, line, (255, 204, 100))

    draw.rectangle((0, 44, 63, 63), fill="#0f1f37")
    draw.line((31, 47, 31, 60), fill="#284266")
    centered(16, 47, f"{humidity}%", white, FONT_5X7)
    centered(16, 57, "HUMIDITY", blue)
    speed_unit = "mph" if unit == "F" else "km/h"
    speed_font = FONT_5X7 if wind < 100 else FONT_4X6
    width = measure_text(str(wind), speed_font)[0] + 2 + measure_text(speed_unit, FONT_3X5)[0]
    end = draw_text(image, 48 - width // 2, 47, str(wind), white, speed_font)
    draw_text(image, end + 2, 49, speed_unit, white)
    centered(48, 57, "WIND", mint)

    size = settings.render_width, settings.render_height
    image = ImageOps.pad(image, size, method=Image.Resampling.NEAREST)
    image.save(output, "WEBP", lossless=True)
    large = tuple(n * settings.magnification for n in size)
    image.resize(large, Image.Resampling.NEAREST).save(output_large, "WEBP", lossless=True)
