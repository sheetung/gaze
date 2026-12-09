"""Regenerate the web and fnOS PNGs from the checked-in vector artwork.

Maintainers only: install resvg-py==0.5.0 and Pillow, then run this file.
Neither is required to run gaze; rendering does not invoke fnOS packaging.
"""

from io import BytesIO
from pathlib import Path

from PIL import Image
from resvg_py import svg_to_bytes

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "gaze/web/assets"
FNOS = ROOT / "fnos/fnos-app"


def main():
    svg = (ASSETS / "logo.svg").read_text(encoding="utf-8")
    # 4% transparent border keeps every edge clear; the 512 tile keeps its design.
    for size, margin, outputs in (
        (512, 20, (ASSETS / "logo.png",)),
        (256, 10, (FNOS / "ICON_256.PNG", FNOS / "app/ui/images/icon_256.png")),
        (64, 2.5, (FNOS / "ICON.PNG", FNOS / "app/ui/images/icon_64.png")),
    ):
        # Scale the entire 512-unit tile inside an otherwise transparent viewport.
        padded = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}">'
                  f'<g transform="translate({margin} {margin}) scale({(size - 2 * margin) / 512})">'
                  f'{svg}</g></svg>')
        with Image.open(BytesIO(svg_to_bytes(svg_string=padded, skip_system_fonts=True))) as img:
            png = BytesIO()
            img.save(png, format="PNG", optimize=True)
        for output in outputs:
            output.write_bytes(png.getvalue())


if __name__ == "__main__":
    main()
