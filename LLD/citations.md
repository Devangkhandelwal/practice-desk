# Citation mapping

Every field, row, flag, warning and search chunk carries
`document_id`, `page` (1-based) and `bbox = [x0, y0, x1, y1]`, plus the exact
source text (`anchor`). This page explains what those numbers mean and how a
citation turns back into a highlighted original page.

## Coordinate system per page

| Page source | Unit of bbox | `pages.width/height` | `pages.rotation` |
|---|---|---|---|
| PDF text layer | PDF points (1/72 inch), origin top-left | page size in points | 0 |
| Scanned PDF page | PDF points: OCR pixels x 72 / OCR_DPI (200) | rendered-and-rotated image size x 72/200 | quarter turn + deskew, e.g. `0.83` |
| PNG / JPEG | pixels of the upright image | upright image size in pixels | e.g. `90.86` |

The bbox is always in the coordinates of the page **as the extractor saw it**
(after rotation and deskew). That is why the viewer redraws the page the same
way before drawing the box.

## From a citation to pixels

```
GET /api/firms/{f}/clients/{c}/documents/{d}/pages/{n}?highlight={chunk_id}
GET /api/firms/{f}/clients/{c}/documents/{d}/pages/{n}?bbox=x0,y0,x1,y1
```

1. `authorize_client(..., "view")`; document, page and (if given) chunk are
   looked up with `firm_id`, `client_id`, `document_id` and `page_no` all in
   the `WHERE` clause — a chunk id from another workspace or page is a 404.
2. Render the original bytes: PDF page via PyMuPDF at `PREVIEW_DPI` (110);
   images opened with EXIF orientation applied.
3. Re-apply the stored rotation: `quarter = round(rotation / 90) x 90`,
   `skew = rotation − quarter`; rotate by `-quarter` (expand) then by
   `skew` (no expand, white fill) — exactly the OCR transforms.
4. Scale: `sx = image.width / pages.width`, `sy = image.height / pages.height`;
   draw `[x0·sx, y0·sy, x1·sx, y1·sy]` (padded by 3 px) as a translucent box.
5. Return PNG.

## Where the boxes come from

| Item | bbox |
|---|---|
| word | PyMuPDF word box, or Tesseract word box scaled to page units |
| field (invoice number, GSTIN, …) | the cell it was read from |
| line item / table row | the row's line |
| summary line, warning | the line holding the printed total |
| review flag | union of the flagged Tesseract line's words |
| clause chunk | union of the clause's lines |
| party chunk | the party's name cell |

Vision re-reads replace word text only; the Tesseract boxes are kept, so
citations to vision-read text still point at the right place.

## In the UI

Chat citations show filename, page, section, relation and the passage text
(inserted as text, never as HTML), with "Open original page". The inspector
shows "View on page" for every field, row, warning and flag, using the
`bbox` form of the URL.
