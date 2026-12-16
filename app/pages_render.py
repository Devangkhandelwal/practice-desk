"""Render one original page as PNG, with an evidence box highlighted.

The page is drawn exactly as the extractor saw it: for scans we apply the
same quarter-turn and deskew angle that were applied before OCR (stored in
pages.rotation), so stored boxes line up with the image.
Boxes are stored in page coordinates (PDF points, or pixels for images);
we scale them to the rendered image size.
"""

import io

import pymupdf
from PIL import Image, ImageDraw

HIGHLIGHT_FILL = (255, 214, 0, 90)
HIGHLIGHT_OUTLINE = (230, 120, 0, 255)


def _split_rotation(rotation: float) -> tuple[int, float]:
    quarter = int(round(rotation / 90.0)) * 90 % 360
    skew = rotation - round(rotation / 90.0) * 90
    return quarter, skew


def render_page(data: bytes, mime_type: str, page_no: int, page_width: float, page_height: float,
                rotation: float, dpi: int, boxes: list[list[float]]) -> bytes:
    if mime_type == "application/pdf":
        with pymupdf.open(stream=data, filetype="pdf") as document:
            pixmap = document[page_no - 1].get_pixmap(dpi=dpi)
            image = Image.open(io.BytesIO(pixmap.tobytes("png"))).convert("RGB")
    else:
        from PIL import ImageOps
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")

    quarter, skew = _split_rotation(rotation or 0.0)
    if quarter:
        image = image.rotate(-quarter, expand=True)
    if abs(skew) > 0.01:
        image = image.rotate(skew, resample=Image.BICUBIC, expand=False, fillcolor="white")

    # Large images (phone photos) are shrunk for the browser.
    longest = max(image.size)
    if longest > 1800:
        factor = 1800 / longest
        image = image.resize((int(image.width * factor), int(image.height * factor)))

    if boxes:
        scale_x = image.width / page_width
        scale_y = image.height / page_height
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        for x0, y0, x1, y1 in boxes:
            draw.rectangle([x0 * scale_x - 3, y0 * scale_y - 3, x1 * scale_x + 3, y1 * scale_y + 3],
                           fill=HIGHLIGHT_FILL, outline=HIGHLIGHT_OUTLINE, width=3)
        image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
