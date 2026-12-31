"""Web display backend — copies rendered images to a served directory."""

import logging
import shutil
import time
from contextlib import nullcontext
from pathlib import Path

from PIL import Image

from phoenix.paths import DATA_DIR, current_app_file, current_display_file

logger = logging.getLogger(__name__)

WEB_OUTPUT_DIR = DATA_DIR / "output"


def record_display(name: str, path: Path, device_id: str | None) -> None:
    """Publish the preview and its marker together with respect to QR cleanup."""
    from phoenix.render import _render_lock

    with _render_lock(name) if name == "wifi_qr" else nullcontext():
        large = path.with_suffix(".large.webp")
        src = large if large.exists() else path
        WEB_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, WEB_OUTPUT_DIR / "current_display.webp")
        (WEB_OUTPUT_DIR / "current_app.txt").write_text(name)
        if device_id:
            shutil.copy(src, current_display_file(device_id))
            current_app_file(device_id).write_text(name)


class WebDisplayBackend:
    """DisplayBackend implementation that copies images for web serving."""

    def __init__(self, device_id: str | None = None):
        WEB_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        self._device_id = device_id
        self.current_display = WEB_OUTPUT_DIR / "current_display.webp"
        self.clear()

    def display_image(self, image_path: Path, duration: int) -> None:
        app_name = image_path.stem.removesuffix(".large")
        try:
            record_display(app_name, image_path, self._device_id)
        except Exception:
            logger.exception("Error copying to web display")

        time.sleep(duration)

    def clear(self) -> None:
        try:
            img = Image.new("RGBA", (64, 64), color=(0, 0, 0, 0))
            img.save(self.current_display, "WEBP")
        except Exception:
            logger.exception("Error clearing web display")
