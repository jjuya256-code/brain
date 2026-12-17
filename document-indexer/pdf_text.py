"""Embedded text of each PDF page, read with PDFium (the engine the previews already use).

PDFium opens owner-protected (AES) files, which pypdf cannot without an extra
package, and is several times faster. pypdf is the fallback for a file PDFium
cannot open. Words that the file stores one character at a time are added to
the page text joined, so a tag number written that way is still found.
Nothing is recognized by OCR here: a scanned page has no text.
"""
from contextlib import closing
from io import BytesIO
from math import ceil, isfinite
import re

from threading import RLock

_PDFIUM_LOCK = RLock()

# A CAD export often places one character per text object, and wide letter spacing does the same:
# the text then reads "P - 1 0 1 B" or one character per line.
_ONE = r'(?:[^\W_]|[-/.])'
_GAP = r'(?:[ \t]{1,3}|[ \t]*\n[ \t]*)'
_SPACED_RUN = re.compile(rf'(?<!\S){_ONE}(?:{_GAP}{_ONE}){{2,}}(?!\S)')
_RASTER_FRACTION = 0.15
_RASTER_EXACT_LIMIT = 256
_RASTER_GRID = 64


def joined_spaced_runs(text):
    """Words that were split into single characters, joined: 'P - 1 0 1 B' -> 'P-101B'."""
    found = []
    for match in _SPACED_RUN.finditer(text):
        word = re.sub(r'\s+', '', match.group(0)).strip('-/.')
        if len(word) >= 3 and any(char.isalpha() for char in word) and word not in found:
            found.append(word)
    return found


def _with_joined(text):
    extra = joined_spaced_runs(text)
    return text + '\n' + ' '.join(extra) if extra else text


def _large_raster(page):
    """Detect scan tiles from page-object geometry without rasterizing the page."""
    from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

    left, bottom, right, top = page.get_bbox()
    minimum = (right - left) * (top - bottom) * _RASTER_FRACTION
    if minimum <= 0:
        return False
    rectangles = []
    covered, coverage = None, 0
    columns = _RASTER_GRID / (right - left)
    rows = _RASTER_GRID / (top - bottom)

    def mark(rectangle):
        x1, y1, x2, y2 = rectangle
        start, end = int((x1 - left) * columns), min(_RASTER_GRID, ceil((x2 - left) * columns))
        low, high = int((y1 - bottom) * rows), min(_RASTER_GRID, ceil((y2 - bottom) * rows))
        mask = ((1 << end) - 1) ^ ((1 << start) - 1)
        added = 0
        for index in range(low, high):
            added += (mask & ~covered[index]).bit_count()
            covered[index] |= mask
        return added

    for image in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE]):
        x1, y1, x2, y2 = image.get_bounds()
        container = image.container
        while container is not None:
            x1, y1, x2, y2 = container.get_matrix().on_rect(x1, y1, x2, y2)
            container = container.container
        if not all(isfinite(value) for value in (x1, y1, x2, y2)):
            continue
        x1, y1, x2, y2 = max(left, x1), max(bottom, y1), min(right, x2), min(top, y2)
        if x2 > x1 and y2 > y1:
            if (x2 - x1) * (y2 - y1) >= minimum:
                return True
            rectangle = (x1, y1, x2, y2)
            if covered is None:
                rectangles.append(rectangle)
                if len(rectangles) < _RASTER_EXACT_LIMIT:
                    continue
                # Large tiled pages use bounded, approximate coverage under the PDFium lock.
                covered = [0] * _RASTER_GRID
                coverage = sum(mark(item) for item in rectangles)
            else:
                coverage += mark(rectangle)
            if coverage >= _RASTER_GRID ** 2 * _RASTER_FRACTION:
                return True
    if covered is not None:
        return False
    if sum((x2 - x1) * (y2 - y1) for x1, y1, x2, y2 in rectangles) < minimum:
        return False
    # Sum the union in vertical strips so overlapping logos cannot add up to a scan.
    cuts = sorted({x for x1, _, x2, _ in rectangles for x in (x1, x2)})
    area = 0
    for start, end in zip(cuts, cuts[1:]):
        bound = bottom
        for y1, y2 in sorted((y1, y2) for x1, y1, x2, y2 in rectangles if x1 <= start < x2):
            area += (end - start) * max(0, y2 - max(bound, y1))
            bound = max(bound, y2)
        if area >= minimum:
            return True
    return False


def _pdfium_pages(raw, raster_pages=None):
    import pypdfium2

    texts = []
    with _PDFIUM_LOCK:
        document = pypdfium2.PdfDocument(raw)
        count = len(document)
    try:
        for number in range(count):
            # One page per lock hold, so a preview never waits for a whole document.
            with _PDFIUM_LOCK:
                try:
                    with closing(document[number]) as page, closing(page.get_textpage()) as text_page:
                        text = text_page.get_text_range() or ''
                        if raster_pages is not None and text.strip():
                            try:
                                if _large_raster(page):
                                    raster_pages.add(number + 1)
                            except Exception:  # geometry failure must not discard the embedded text
                                pass
                        texts.append(text)
                except Exception:  # one damaged page does not stop the others
                    texts.append('')
    finally:
        with _PDFIUM_LOCK:
            document.close()
    return texts


def _pypdf_pages(raw):
    from pypdf import PdfReader

    texts = []
    for page in PdfReader(BytesIO(raw)).pages:
        try:
            texts.append(page.extract_text() or '')
        except Exception:
            texts.append('')
    return texts


def pdf_page_texts(raw):
    """Text of every page, in page order ('' for a page without embedded text). Raises if the file cannot be read."""
    try:
        texts = _pdfium_pages(raw)
    except Exception:
        texts = _pypdf_pages(raw)
    return [_with_joined(text.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')) for text in texts]


def pdf_search_pages(raw):
    """Return embedded text and physical pages that need background OCR."""
    mixed = set()
    try:
        texts = _pdfium_pages(raw, mixed)
    except Exception:
        texts = _pypdf_pages(raw)
        mixed.clear()
    texts = [_with_joined(text.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')) for text in texts]
    return texts, [number for number, text in enumerate(texts, 1) if number in mixed or not text.strip()]
