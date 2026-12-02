"""Draw the extension icons (16, 48 and 128 px) in the site's sky look into assets/extension-icons.

A light blue rounded square with a navy play button and, at 48 px and up, the pink dot of the
site's header logo. Colors are the sky look's tokens in web/src/looks.css. Each size is drawn at
8x and scaled down, so edges stay clean.

Needs Pillow, which the backend does not use: `pip install pillow`, then
`python scripts/make_extension_icons.py`.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parents[1] / "assets/extension-icons"

NAVY = (15, 34, 56)  # --ink
SKY_TOP = (214, 236, 253)  # between --ground and --panel
SKY_BOTTOM = (159, 207, 246)  # a deeper --panel
EDGE = (90, 169, 230)  # --quiet: keeps the light square visible on a light toolbar
PINK = (245, 139, 180)  # --accent

SUPERSAMPLE = 8


def _gradient(size: int) -> Image.Image:
    img = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(img)
    for y in range(size):
        t = y / (size - 1)
        color = tuple(round(a + (b - a) * t) for a, b in zip(SKY_TOP, SKY_BOTTOM, strict=True))
        draw.line([(0, y), (size, y)], fill=color)
    return img


def _play(size: int, scale: float) -> Image.Image:
    """A play triangle mask with softly rounded corners (blurred, then thresholded)."""
    h = size * 0.46 * scale
    w = h * 0.9
    cx, cy = size / 2 + w * 0.12, size / 2
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).polygon(
        [(cx - w / 2, cy - h / 2), (cx - w / 2, cy + h / 2), (cx + w / 2, cy)], fill=255
    )
    blurred = mask.filter(ImageFilter.GaussianBlur(max(1, size // 40)))
    return blurred.point(lambda v: 255 if v > 140 else 0)


def icon(px: int) -> Image.Image:
    size = px * SUPERSAMPLE
    radius = round(size * 0.24)
    box = [0, 0, size - 1, size - 1]
    shape = Image.new("L", (size, size), 0)
    ImageDraw.Draw(shape).rounded_rectangle(box, radius=radius, fill=255)
    edge = Image.new("L", (size, size), 0)
    ImageDraw.Draw(edge).rounded_rectangle(
        box, radius=radius, outline=255, width=max(SUPERSAMPLE, round(size * 0.03))
    )

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    img.paste(_gradient(size), (0, 0), shape)
    img.paste(Image.new("RGB", (size, size), EDGE), (0, 0), edge)
    # The triangle is a little larger at 16 px, where every pixel counts.
    img.paste(Image.new("RGB", (size, size), NAVY), (0, 0), _play(size, 1.12 if px == 16 else 1.0))
    if px >= 48:  # at 16 px the dot would be a smudge
        r, cx, cy = size * 0.085, size * 0.76, size * 0.24
        ImageDraw.Draw(img).ellipse([cx - r, cy - r, cx + r, cy + r], fill=PINK)
    return img.resize((px, px), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for px in (16, 48, 128):
        icon(px).save(OUT / f"icon{px}.png", optimize=True)
        print(f"wrote {OUT / f'icon{px}.png'}")


if __name__ == "__main__":
    main()
