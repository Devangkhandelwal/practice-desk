"""OCR for scanned PDF pages and images (Tesseract), with an optional
vision-model second opinion for low-confidence regions.

Steps per page
--------------
1. Orientation: Tesseract OSD says how far the page is rotated. OSD's own
   confidence is often low on sparse pages, so when it suggests a rotation
   with low confidence we OCR both candidates and keep the one with the
   higher mean word confidence.
2. Words: Tesseract word boxes + confidence (0-100), converted to page
   coordinates (PDF points for PDF pages, pixels for images).
3. Low-confidence regions: each Tesseract line that contains a word below
   LOW_CONFIDENCE, or a GSTIN-shaped token that fails the GSTIN format.
4. For each region (at most VISION_MAX_REGIONS_PER_PAGE, GSTIN-like first):
   if a vision client is configured, crop the region and ask it to
   transcribe exactly, or say it is illegible.
     legible   -> the region's words are replaced by the vision reading,
                  marked origin="vision"; the OCR reading is kept in a flag.
     illegible, error, timeout, or no vision client
               -> the OCR words stay, and a review flag with needs_review=true
                  is recorded. Nothing is guessed.
Then the words go through the same layout code as text-layer pages.
"""

import io
import logging
import math
import re
import time

import pymupdf
import pytesseract
from PIL import Image, ImageOps

from app.config import settings
from app.pipeline import layout
from app.pipeline.layout import Word

log = logging.getLogger("ocr")

LOW_CONFIDENCE = 60
OSD_TRUSTED_CONFIDENCE = 5.0
VISION_MAX_REGIONS_PER_PAGE = 4
CROP_PADDING_PX = 12

pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd

# Something shaped like a GSTIN (15 characters, letters and digits) whether
# or not OCR read it correctly.
_GSTIN_LIKE = re.compile(r"^[0-9A-Z]{12,17}$", re.IGNORECASE)
_GSTIN_FORMAT = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$")


def _gstin_shaped(text: str) -> bool:
    token = text.strip(".,;:()[]")
    letters = sum(c.isalpha() for c in token)
    digits = sum(c.isdigit() for c in token)
    return bool(_GSTIN_LIKE.match(token)) and letters >= 4 and digits >= 4


MIN_DESKEW_DEGREES = 0.15


def _readability(data: dict) -> float:
    """Mean confidence x number of readable words: higher is better."""
    confidences = [float(c) for c, t in zip(data["conf"], data["text"]) if t.strip() and float(c) >= 0]
    if not confidences:
        return 0.0
    return sum(confidences) / len(confidences) * len(confidences)


def _skew_degrees(data: dict) -> float:
    """Estimate page tilt from Tesseract's lines: for each line with enough
    confident words, fit the slope of the word bottoms across x; return the
    median slope as an angle in degrees."""
    lines: dict[tuple, list] = {}
    for i, text in enumerate(data["text"]):
        if not text.strip() or float(data["conf"][i]) < 60:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        x_centre = data["left"][i] + data["width"][i] / 2
        bottom = data["top"][i] + data["height"][i]
        lines.setdefault(key, []).append((x_centre, bottom))
    slopes = []
    for points in lines.values():
        if len(points) < 4:
            continue
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        x_mean = sum(xs) / len(xs)
        y_mean = sum(ys) / len(ys)
        spread = sum((x - x_mean) ** 2 for x in xs)
        if spread == 0 or max(xs) - min(xs) < 150:
            continue
        slopes.append(sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / spread)
    if len(slopes) < 3:
        return 0.0
    slopes.sort()
    return math.degrees(math.atan(slopes[len(slopes) // 2]))


def _counts(text: str) -> bool:
    """Punctuation-only tokens ('/', '|', '-') are often read with low
    confidence but carry no meaning; they do not make a region suspect."""
    return any(c not in "|/-_.,:;'\"()[]" for c in text)


class TesseractOcr:
    def __init__(self, vision=None, dpi: int | None = None, vision_budget_seconds: float | None = None):
        self.vision = vision          # object with read_region(png, hint) or None
        self.dpi = dpi or settings.ocr_dpi
        # Total time the vision model may take for ONE document. Bounds how
        # long a single document can hold the worker (and other firms' jobs).
        self.vision_budget_seconds = (vision_budget_seconds if vision_budget_seconds is not None
                                      else settings.vision_budget_seconds)
        self.vision_seconds_used = 0.0

    # ------------------------------------------------------------ entry points

    def ocr_pdf_page(self, page: pymupdf.Page, page_no: int) -> dict:
        pixmap = page.get_pixmap(dpi=self.dpi)
        image = Image.open(io.BytesIO(pixmap.tobytes("png"))).convert("RGB")
        # Pixels -> PDF points.
        return self._ocr(image, page_no, scale=72.0 / self.dpi)

    def ocr_image(self, data: bytes) -> dict:
        image = Image.open(io.BytesIO(data))
        image = ImageOps.exif_transpose(image).convert("RGB")   # honour camera rotation tags
        return self._ocr(image, page_no=1, scale=1.0)

    # ---------------------------------------------------------------- internals

    def _ocr(self, image: Image.Image, page_no: int, scale: float) -> dict:
        rotation, image, data = self._upright(image)
        words, lines = self._words(data, scale)
        flags = []
        regions = self._low_confidence_regions(lines)
        for index, region in enumerate(regions):
            use_vision = self.vision is not None and index < VISION_MAX_REGIONS_PER_PAGE
            flag = self._resolve_region(image, region, scale, page_no, use_vision)
            flags.append(flag)

        width = image.width * scale
        height = image.height * scale
        record = _page_record(page_no, width, height, rotation, words)
        record["review_flags"] = flags
        return record

    def _upright(self, image: Image.Image):
        """Return (rotation applied in degrees, upright image, tesseract data).

        1. Quarter turn: OSD. If OSD suggests a turn with low confidence, the
           candidates are compared on a half-size copy (a cheap, relative check).
        2. Full-size OCR of the chosen orientation.
        3. Skew measured from that pass; only if the page is tilted is it
           straightened and OCRed again. A straight page costs one full pass.
        """
        suggested, confidence = 0, 0.0
        try:
            osd = pytesseract.image_to_osd(image, output_type=pytesseract.Output.DICT)
            suggested, confidence = int(osd["rotate"]), float(osd["orientation_conf"])
        except pytesseract.TesseractError:
            pass   # too little text for OSD: assume upright

        rotation = suggested
        if suggested != 0 and confidence < OSD_TRUSTED_CONFIDENCE:
            small = image.resize((max(1, image.width // 2), max(1, image.height // 2)))
            scores = {}
            for candidate in (0, suggested):
                rotated = small.rotate(-candidate, expand=True) if candidate else small
                scores[candidate] = _readability(
                    pytesseract.image_to_data(rotated, output_type=pytesseract.Output.DICT))
            rotation = max(scores, key=scores.get)

        upright = image.rotate(-rotation, expand=True) if rotation else image
        data = pytesseract.image_to_data(upright, output_type=pytesseract.Output.DICT)

        skew = _skew_degrees(data)
        if abs(skew) >= MIN_DESKEW_DEGREES:
            # PIL rotates counter-clockwise for positive angles; text that runs
            # downhill to the right (positive slope, y grows downwards) needs
            # exactly that.
            upright = upright.rotate(skew, resample=Image.BICUBIC, expand=False, fillcolor="white")
            data = pytesseract.image_to_data(upright, output_type=pytesseract.Output.DICT)
            rotation = rotation + skew
        return round(rotation, 2), upright, data

    def _words(self, data: dict, scale: float):
        """Words in page coordinates, plus Tesseract's own line grouping."""
        words = []
        lines: dict[tuple, list] = {}
        for i, text in enumerate(data["text"]):
            text = text.strip()
            confidence = float(data["conf"][i])
            if not text or confidence < 0:
                continue
            x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
            word = Word(text=text, bbox=[x * scale, y * scale, (x + w) * scale, (y + h) * scale],
                        confidence=confidence, origin="ocr")
            words.append(word)
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            lines.setdefault(key, []).append((word, (x, y, x + w, y + h)))
        return words, list(lines.values())

    def _low_confidence_regions(self, lines):
        regions = []
        for line in lines:
            low = [w for w, _ in line
                   if w.confidence is not None and w.confidence < LOW_CONFIDENCE and _counts(w.text)]
            gstin_suspect = [w for w, _ in line if _gstin_shaped(w.text) and not _GSTIN_FORMAT.match(w.text)]
            if not low and not gstin_suspect:
                continue
            pixel_boxes = [box for _, box in line]
            regions.append({
                "words": [w for w, _ in line],
                "pixel_box": [min(b[0] for b in pixel_boxes), min(b[1] for b in pixel_boxes),
                              max(b[2] for b in pixel_boxes), max(b[3] for b in pixel_boxes)],
                "gstin_suspect": bool(gstin_suspect),
                "min_confidence": min(w.confidence for w, _ in line),
            })
        # GSTIN-like regions first: they matter most and are the most often misread.
        regions.sort(key=lambda r: (not r["gstin_suspect"], r["min_confidence"]))
        return regions

    def _resolve_region(self, image, region, scale, page_no, use_vision) -> dict:
        ocr_text = " ".join(w.text for w in region["words"])
        page_box = layout.round_box(layout.union_boxes([w.bbox for w in region["words"]]))
        alnum = sum(c.isalnum() for c in ocr_text)
        kind = "illegible_region" if alnum < max(3, len(ocr_text) * 0.5) else "low_confidence_text"
        if region["gstin_suspect"]:
            kind = "gstin_unverified"
        flag = {
            "type": kind,
            "reason": ("OCR confidence below threshold" if kind != "gstin_unverified"
                       else "GSTIN-like text does not match the GSTIN format as read by OCR"),
            "page": page_no,
            "bbox": page_box,
            "ocr_text": ocr_text,
            "ocr_confidence": region["min_confidence"],
            "vision_text": None,
            "vision_error": None,
            "needs_review": True,
        }
        if not use_vision:
            flag["vision_error"] = "vision not used" if self.vision is None else "vision budget for page used up"
            return flag
        if self.vision_seconds_used >= self.vision_budget_seconds:
            flag["vision_error"] = "vision time budget for this document used up"
            return flag

        x0, y0, x1, y1 = region["pixel_box"]
        crop = image.crop((max(0, x0 - CROP_PADDING_PX), max(0, y0 - CROP_PADDING_PX),
                           min(image.width, x1 + CROP_PADDING_PX), min(image.height, y1 + CROP_PADDING_PX)))
        buffer = io.BytesIO()
        crop.save(buffer, "PNG")
        started = time.monotonic()
        try:
            reading = self.vision.read_region(buffer.getvalue(), hint=ocr_text)
        except Exception as error:   # noqa: BLE001 - any vision failure -> review flag
            flag["vision_error"] = f"vision unavailable: {type(error).__name__}: {error}"[:300]
            log.info("vision failed on page %s: %s", page_no, type(error).__name__)
            return flag
        finally:
            self.vision_seconds_used += time.monotonic() - started

        text = (reading or {}).get("text")
        if not reading or not reading.get("legible") or not text or "[?]" in text:
            flag["vision_text"] = text
            flag["vision_error"] = "vision model reported the region as not clearly legible"
            return flag

        flag["vision_text"] = text
        if not _replace_words(region["words"], text):
            flag["vision_error"] = ("vision reading has a different number of words than OCR; "
                                    "both kept for a person to compare")
            return flag
        flag["type"] = "vision_reading" if kind != "gstin_unverified" else "gstin_read_by_vision"
        flag["reason"] = "Low-confidence OCR region re-read by the vision model"
        flag["needs_review"] = False
        if region["gstin_suspect"]:
            tokens = [t.strip(".,;:()") for t in text.split()]
            if not any(_GSTIN_FORMAT.match(t) for t in tokens if _gstin_shaped(t)):
                flag["needs_review"] = True
                flag["reason"] = "GSTIN still does not match the GSTIN format after the vision re-read"
        return flag


def _replace_words(old: list[Word], text: str) -> bool:
    """Put the vision reading into the OCR words, token by token, keeping
    Tesseract's word boxes (the vision model returns no positions).

    Only done when both readings have the same number of tokens; otherwise
    we cannot tell which box each vision token belongs to, and return False
    so the caller keeps the OCR words and asks for review instead.
    """
    tokens = text.split()
    if len(tokens) != len(old):
        return False
    for word, token in zip(old, tokens):
        word.text = token
        word.confidence = None
        word.origin = "vision"
    return True


def _page_record(page_no, width, height, rotation, words) -> dict:
    lines = layout.group_lines(words) if words else []
    blocks = layout.build_blocks(lines)
    return {
        "page_no": page_no,
        "width": width,
        "height": height,
        "source": "ocr",
        "rotation": rotation,
        "transcription": layout.transcription(blocks),
        "blocks": blocks,
        "review_flags": [],
    }
