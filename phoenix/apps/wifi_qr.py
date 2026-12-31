"""Display a locally generated guest Wi-Fi QR code."""

from pathlib import Path

import segno
from PIL import Image, ImageDraw

from phoenix.panel_render import FONT_3X5, FONT_5X7, draw_text, measure_text
from phoenix.settings import Settings

QUIET_ZONE = 4  # modules on every side, including on the smallest panel
WIFI_ESCAPES = str.maketrans({ch: "\\" + ch for ch in '\\;,":'})


def _payload(settings: Settings) -> str:
    ssid = settings.wifi_ssid
    password = settings.wifi_password.get_secret_value()
    security = settings.wifi_security.upper()
    if not ssid:
        raise ValueError("Set PHOENIX_WIFI_SSID on the host to share guest Wi-Fi")
    if security == "NOPASS":
        security = "nopass"
    elif security not in ("WPA", "WEP"):
        raise ValueError("PHOENIX_WIFI_SECURITY must be WPA, WEP or nopass")
    elif not password:
        raise ValueError("Set PHOENIX_WIFI_PASSWORD on the host for a protected network")

    fields = [f"T:{security}", f"S:{ssid.translate(WIFI_ESCAPES)}"]
    if security != "nopass":
        fields.append(f"P:{password.translate(WIFI_ESCAPES)}")
    if settings.wifi_hidden:
        fields.append("H:true")
    return "WIFI:" + ";".join(fields) + ";;"


def _frame(settings: Settings) -> Image.Image:
    width, height = settings.render_width, settings.render_height
    payload = _payload(settings)
    try:
        qr = segno.make_qr(payload, error="m", encoding="utf-8")
    except ValueError:
        raise ValueError("Cannot encode guest Wi-Fi settings") from None
    side = qr.symbol_size(border=QUIET_ZONE)[0]
    scale = min(width, height) // side
    if not scale:
        raise ValueError("Wi-Fi QR code including its quiet zone is too large for this panel")

    # Never resample the QR grid at a fractional scale.
    image = Image.new("RGB", (width, height), "#071020")
    left, top = (width - side * scale) // 2, (height - side * scale) // 2
    pixels = image.load()
    for y, row in enumerate(qr.matrix_iter(scale=scale, border=QUIET_ZONE), top):
        for x, dark in enumerate(row, left):
            pixels[x, y] = (0, 0, 0) if dark else (255, 255, 255)

    if top >= 9 and width >= 48:
        draw = ImageDraw.Draw(image)
        x, y = width // 2 - 16, (top - 7) // 2
        for radius in (4, 7):
            draw.arc((x - radius, y + 7 - radius, x + radius, y + 7 + radius),
                     220, 320, fill="#5bcefa")
        draw.point((x, y + 6), fill="#5bcefa")
        draw_text(image, x + 9, y, "WI-FI", (245, 250, 255), FONT_5X7)
        label = "SCAN TO JOIN"
        x = (width - measure_text(label, FONT_3X5)[0]) // 2
        draw_text(image, x, height - (top + 5) // 2, label, (91, 206, 250))
    return image


def render(settings: Settings, config: dict[str, str], output: Path, output_large: Path) -> None:
    try:
        image = _frame(settings)
        image.save(output, "WEBP", lossless=True)
        large = tuple(n * settings.magnification for n in image.size)
        image.resize(large, Image.Resampling.NEAREST).save(output_large, "WEBP", lossless=True)
    except Exception:
        # In particular, removing a credential mustn't leave an old code on disk.
        output.unlink(missing_ok=True)
        output_large.unlink(missing_ok=True)
        raise
