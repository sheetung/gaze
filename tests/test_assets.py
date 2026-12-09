"""Regression tests for the web logo and the fnOS icon copies.

The logo is rasterised from ``gaze/web/assets/logo.svg`` (the canonical vector)
in ``scripts/render_icons.py``.  These tests pin the properties that regressed
before: opaque screenshot mattes and icons without a transparent border.
"""

from pathlib import Path

import pytest
from PIL import Image

from fnos import prepare

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "gaze/web/assets"
FNOS = ROOT / "fnos/fnos-app"


def _border_alpha(img):
    width, height = img.size
    alpha = img.getchannel("A")
    points = {(x, y) for x in range(width) for y in (0, height - 1)}
    points |= {(x, y) for y in range(height) for x in (0, width - 1)}
    return max(alpha.getpixel(point) for point in points)


@pytest.mark.parametrize(
    ("path", "size"),
    [
        (ASSETS / "logo.png", 512),
        (FNOS / "ICON_256.PNG", 256),
        (FNOS / "ICON.PNG", 64),
    ],
)
def test_logo_is_a_transparent_bordered_png(path, size):
    with Image.open(path) as img:
        assert img.format == "PNG"
        assert img.mode == "RGBA"
        assert img.size == (size, size)
        assert _border_alpha(img) == 0  # every border pixel is transparent
        assert img.getpixel((size // 2, size // 2))[3] == 255

        left, top, right, bottom = img.getchannel("A").getbbox()
        assert 0 < left == top and right == bottom < size
        assert size - right == left  # even padding on all four sides

        # Antialiasing keeps the dark tile, never the old light screenshot matte.
        pixels = img.load()
        for x in range(size):
            for y in range(size):
                r, g, b, alpha = pixels[x, y]
                if alpha >= 32:
                    assert min(r, g, b) < 200


@pytest.mark.parametrize(
    ("package_icon", "ui_icon"),
    [("ICON.PNG", "icon_64.png"), ("ICON_256.PNG", "icon_256.png")],
)
def test_fnos_icon_copies_are_identical(package_icon, ui_icon):
    assert (FNOS / package_icon).read_bytes() == (FNOS / "app/ui/images" / ui_icon).read_bytes()


def test_fnos_prepare_copies_the_web_logo(tmp_path, monkeypatch):
    # Prepare only the source stage, without pip, fnpack or changes to the repo.
    staging_repo = tmp_path / "repo"
    staging_assets = staging_repo / "gaze/web/assets"
    staging_assets.mkdir(parents=True)
    for name in ("logo.svg", "logo.png"):
        (staging_assets / name).write_bytes((ASSETS / name).read_bytes())
    destination = staging_repo / "fnos/fnos-app/app/gaze"
    monkeypatch.setattr(prepare, "REPO", staging_repo)
    monkeypatch.setattr(prepare, "GAZE_DST", destination)

    prepare.copy_source()

    for name in ("logo.svg", "logo.png"):
        assert (destination / "web/assets" / name).read_bytes() == (ASSETS / name).read_bytes()
