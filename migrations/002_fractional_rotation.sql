-- Scanned pages are deskewed by a small angle (e.g. 0.4 degrees) in addition
-- to 90-degree turns, so the rotation applied before OCR is fractional.
ALTER TABLE pages ALTER COLUMN rotation TYPE real;
