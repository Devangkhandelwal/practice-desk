"""Turn a page's words (with boxes) into lines, cells, bands and blocks.

This module does not care where the words came from: the PDF text layer
(PyMuPDF) and OCR (Tesseract) both produce the same Word shape, so clean
text, dense tables and scanned images all go through the same layout logic.

Vocabulary
----------
word   one token with a bounding box [x0, y0, x1, y1] in page coordinates
line   words whose vertical centres line up, sorted left to right
cell   a run of words in a line, split wherever the horizontal gap is wide
       (wider than ~1.2x the text height). Table columns and the left/right
       halves of a two-box header become separate cells.
band   consecutive lines without a large vertical gap
block  what we emit, in reading order:
         "table" - a band whose lines have 3+ aligned cells; read row by row
         "columns" - a band of 1-2 cells per line with a shared empty gutter
                     (e.g. SUPPLIER box | REFERENCE box); read left column
                     fully, then right column
         "text"  - everything else; read line by line
"""

import re
from dataclasses import dataclass, field

Box = list[float]   # [x0, y0, x1, y1]

_AMOUNT = re.compile(r"^[-(]?\s*(?:[A-Z]{3}\s*|[₹$€£]\s*)?-?\d[\d,]*(?:\.\d{1,2})?\)?$")


def looks_like_amount(text: str) -> bool:
    return bool(_AMOUNT.match(text.strip()))


@dataclass
class Word:
    text: str
    bbox: Box
    confidence: float | None = None   # OCR confidence 0-100; None for text layer / vision
    origin: str = "text"              # "text" (PDF text layer) | "ocr" | "vision"


@dataclass
class Cell:
    words: list[Word]

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)

    @property
    def bbox(self) -> Box:
        return union_boxes([word.bbox for word in self.words])

    @property
    def confidence(self) -> float | None:
        values = [w.confidence for w in self.words if w.confidence is not None]
        if not values:
            return None
        return min(values)

    @property
    def origin(self) -> str:
        """'vision' if any word was re-read by the vision model, else the
        origin of the words (text layer or OCR)."""
        origins = {w.origin for w in self.words}
        if "vision" in origins:
            return "vision"
        return self.words[0].origin


@dataclass
class Line:
    words: list[Word]
    cells: list[Cell] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)

    @property
    def bbox(self) -> Box:
        return union_boxes([word.bbox for word in self.words])

    @property
    def height(self) -> float:
        heights = sorted(w.bbox[3] - w.bbox[1] for w in self.words)
        return heights[len(heights) // 2]


@dataclass
class Block:
    kind: str                 # "text" | "table" | "columns"
    lines: list[Line]
    # For "columns" blocks: the cells of each column, top to bottom.
    columns: list[list[Cell]] = field(default_factory=list)

    @property
    def bbox(self) -> Box:
        return union_boxes([line.bbox for line in self.lines])

    def reading_text(self) -> str:
        if self.kind == "columns":
            parts = []
            for column in self.columns:
                parts.append("\n".join(cell.text for cell in column))
            return "\n\n".join(parts)
        if self.kind == "table":
            # Keep the column order and make the cell boundaries visible.
            return "\n".join(" | ".join(cell.text for cell in line.cells) for line in self.lines)
        return "\n".join(line.text for line in self.lines)


def union_boxes(boxes: list[Box]) -> Box:
    return [
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    ]


def round_box(box: Box) -> Box:
    return [round(value, 1) for value in box]


# ----------------------------------------------------------------- lines


def group_lines(words: list[Word]) -> list[Line]:
    """Group words into lines by vertical centre, then sort each line by x."""
    ordered = sorted(words, key=lambda w: ((w.bbox[1] + w.bbox[3]) / 2, w.bbox[0]))
    lines: list[Line] = []
    for word in ordered:
        centre = (word.bbox[1] + word.bbox[3]) / 2
        height = word.bbox[3] - word.bbox[1]
        placed = False
        if lines:
            last = lines[-1]
            last_box = last.bbox
            last_centre = (last_box[1] + last_box[3]) / 2
            # Same line if the centres are within half a text height.
            if abs(centre - last_centre) <= max(height, last.height) * 0.5:
                last.words.append(word)
                placed = True
        if not placed:
            lines.append(Line(words=[word]))
    for line in lines:
        line.words.sort(key=lambda w: w.bbox[0])
        line.cells = split_cells(line)
    return lines


def split_cells(line: Line) -> list[Cell]:
    """Split a line wherever the gap between two words is wide."""
    threshold = max(line.height * 1.2, 8.0)
    cells = [Cell(words=[line.words[0]])]
    for previous, word in zip(line.words, line.words[1:]):
        gap = word.bbox[0] - previous.bbox[2]
        if gap > threshold:
            cells.append(Cell(words=[word]))
        else:
            cells[-1].words.append(word)
    return cells


# ------------------------------------------------------------ bands/blocks


def _shape(line: Line) -> str:
    """One cell (paragraph line), two cells (side-by-side boxes or
    label/value), or many cells (table row)."""
    if len(line.cells) >= 3:
        return "many"
    return "two" if len(line.cells) == 2 else "one"


def group_bands(lines: list[Line]) -> list[list[Line]]:
    """Split lines into bands at large vertical gaps or a change of shape
    (one cell per line, two cells, or many)."""
    bands: list[list[Line]] = []
    for line in lines:
        if not bands:
            bands.append([line])
            continue
        previous = bands[-1][-1]
        gap = line.bbox[1] - previous.bbox[3]
        shape_now = _shape(line)
        shape_before = _shape(previous)
        # Table rows (and a table header above its first row) are often
        # spaced further apart than lines of a paragraph.
        factor = 3.0 if (shape_now == shape_before == "many") else 1.8
        if gap > max(previous.height, line.height) * factor or shape_now != shape_before:
            bands.append([line])
        else:
            bands[-1].append(line)
    return bands


def _gutter(band: list[Line]) -> float | None:
    """An x position that no word in the band crosses, with words on both
    sides, or None. Used to detect side-by-side boxes."""
    left_edge = min(line.bbox[0] for line in band)
    right_edge = max(line.bbox[2] for line in band)
    width = right_edge - left_edge
    if width <= 0:
        return None
    # Candidate gutters: the left edge of every cell that is not first in its line.
    candidates = sorted({cell.bbox[0] for line in band for cell in line.cells[1:]})
    for x in candidates:
        if not (left_edge + width * 0.2 < x < right_edge - width * 0.1):
            continue
        crossed = any(word.bbox[0] < x - 2 < word.bbox[2] for line in band for word in line.words)
        left_has = sum(1 for line in band if any(w.bbox[2] <= x for w in line.words))
        right_has = sum(1 for line in band if any(w.bbox[0] >= x - 2 for w in line.words))
        if not crossed and left_has >= 2 and right_has >= 2:
            return x - 2
    return None


def build_blocks(lines: list[Line]) -> list[Block]:
    blocks = []
    for band in group_bands(lines):
        if len(band) >= 2 and all(len(line.cells) >= 3 for line in band):
            blocks.append(Block(kind="table", lines=band))
            continue
        gutter = _gutter(band) if len(band) >= 2 else None
        if gutter is not None:
            left = [cell for line in band for cell in line.cells if cell.bbox[2] <= gutter + 2]
            right = [cell for line in band for cell in line.cells if cell.bbox[2] > gutter + 2]
            # "Net taxable value ....... 95,260.00": label on the left, amount
            # on the right. Reading the columns separately would lose which
            # amount belongs to which label, so read these row by row.
            amounts_on_right = sum(1 for cell in right if looks_like_amount(cell.text))
            if right and amounts_on_right * 2 >= len(right):
                blocks.append(Block(kind="table", lines=band))
            else:
                blocks.append(Block(kind="columns", lines=band, columns=[left, right]))
            continue
        blocks.append(Block(kind="text", lines=band))
    return blocks


def transcription(blocks: list[Block]) -> str:
    return "\n\n".join(block.reading_text() for block in blocks)
