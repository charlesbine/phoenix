import pytest
import segno
from PIL import Image

from phoenix import cli
from phoenix.apps import wifi_qr
from phoenix.settings import Settings


@pytest.fixture
def guest(monkeypatch):
    monkeypatch.setenv("PHOENIX_WIFI_SSID", "Guest;Test")
    monkeypatch.setenv("PHOENIX_WIFI_PASSWORD", 'demo,pass:"\\')
    monkeypatch.setenv("PHOENIX_WIFI_HIDDEN", "true")
    monkeypatch.setenv("PHOENIX_WIFI_SECURITY", "WPA")
    return Settings(_env_file=None, render_width=64, render_height=64, magnification=4)


def test_wifi_escaping_and_no_secret_cache(guest):
    assert wifi_qr._payload(guest) == r'WIFI:T:WPA;S:Guest\;Test;P:demo\,pass\:\"\\;H:true;;'
    assert not hasattr(wifi_qr, "prepare")  # Never fingerprint credentials in the render cache.
    assert "demo" not in repr(guest)
    assert "wifi_password" not in guest.model_dump()
    assert "wifi_ssid" not in guest.model_dump()
    guest.wifi_security = "nopass"
    guest.wifi_hidden = False
    assert wifi_qr._payload(guest) == r"WIFI:T:nopass;S:Guest\;Test;;"


def test_wifi_code_exact_grid_with_quiet_zone(guest, tmp_path):
    output, large = tmp_path / "code.webp", tmp_path / "big.webp"
    wifi_qr.render(guest, {"password": "ignored"}, output, large)
    qr = segno.make_qr(wifi_qr._payload(guest), error="m", encoding="utf-8")
    side = qr.symbol_size(border=4)[0]
    offset = (64 - side) // 2
    with Image.open(output) as image, Image.open(large) as preview:
        assert image.size == (64, 64)
        assert preview.size == (256, 256)
        assert image.resize(preview.size, Image.Resampling.NEAREST).tobytes() == preview.tobytes()
        for y, row in enumerate(qr.matrix_iter(border=4)):
            for x, dark in enumerate(row):
                expected = (0, 0, 0) if dark else (255, 255, 255)
                assert image.getpixel((offset + x, offset + y)) == expected


@pytest.mark.parametrize("change", [
    {"wifi_ssid": ""}, {"wifi_security": "unsupported"}, {"render_width": 24},
])
def test_unrenderable_network_clears_previous_code(guest, tmp_path, change, caplog):
    output, large = tmp_path / "code.webp", tmp_path / "big.webp"
    wifi_qr.render(guest, {}, output, large)
    with pytest.raises(ValueError) as error:
        wifi_qr.render(guest.model_copy(update=change), {}, output, large)
    assert not output.exists() and not large.exists()
    assert "demo" not in str(error.value) + caplog.text


def test_protected_network_requires_password(guest, monkeypatch):
    monkeypatch.setenv("PHOENIX_WIFI_PASSWORD", "")
    with pytest.raises(ValueError, match="PHOENIX_WIFI_PASSWORD"):
        wifi_qr._payload(Settings(_env_file=None))


def test_cli_rejects_config_before_printing_or_saving_it(capsys):
    with pytest.raises(cli.typer.Exit):
        cli.new("wifi_qr", config=["password=demo-secret"])
    assert "demo-secret" not in capsys.readouterr().out
