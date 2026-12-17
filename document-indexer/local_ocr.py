"""Local PDF/Image rendering and Windows OCR, adapted from WIKIpdf."""
from __future__ import annotations

from io import BytesIO
import math

RENDER_DPI = 200
MAX_RENDER_PIXELS = 4_000_000
# A large drawing sheet (a general arrangement is often A4 x 36) squeezed into MAX_RENDER_PIXELS
# comes out near 70 dpi, where its lettering is 4-5 pixels high and no OCR engine reads it.
# Sheets longer than A3 that would render below TILE_MIN_DPI are read in overlapping tiles instead.
TILE_MIN_DPI = 150
LARGE_SHEET_POINTS = 1240          # longer side over A3 (1191 pt)
TILE_OVERLAP_POINTS = 36           # half an inch, so a word cut at one edge is whole in the next tile
MAX_TILES = 24
MAX_DOCUMENT_BYTES = 200 * 1024 * 1024


class WindowsEngine:
    """Windows Media OCR in the languages the person uses; no model is downloaded."""

    def __init__(self):
        from winrt.windows.media.ocr import OcrEngine
        engine = None
        try:
            engine = OcrEngine.try_create_from_user_profile_languages()
        except Exception:
            engine = None
        if engine is None:
            from winrt.windows.globalization import Language
            for language in OcrEngine.available_recognizer_languages:
                engine = OcrEngine.try_create_from_language(Language(language.language_tag))
                if engine is not None:
                    break
        if engine is None:
            raise NoOcrLanguage('No Windows OCR language is installed.')
        self._engine = engine
        self.language = engine.recognizer_language.language_tag
        self.max_dimension = int(OcrEngine.max_image_dimension)

    def _result(self, image):
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        image = image.convert('RGBA')
        bitmap = SoftwareBitmap.create_copy_from_buffer(image.tobytes(), BitmapPixelFormat.RGBA8, image.width, image.height, BitmapAlphaMode.STRAIGHT)
        return self._engine.recognize_async(bitmap).get()

    def recognize(self, image):
        return '\n'.join(line.text for line in self._result(image).lines)

def tile_grid(width, height, max_dimension):
    """(scale, columns, rows) to read a large sheet in tiles, or None when the whole page is readable."""
    if width <= 0 or height <= 0 or max(width, height) <= LARGE_SHEET_POINTS:
        return None
    whole = min(RENDER_DPI / 72, max_dimension / max(width, height), math.sqrt(MAX_RENDER_PIXELS / (width * height)))
    if whole * 72 >= TILE_MIN_DPI:
        return None
    side = min(max_dimension, math.sqrt(MAX_RENDER_PIXELS)) * 0.9   # room for the overlap and rounding
    scale = RENDER_DPI / 72
    while True:
        columns = max(1, math.ceil((width * scale) / (side - 2 * TILE_OVERLAP_POINTS * scale)))
        rows = max(1, math.ceil((height * scale) / (side - 2 * TILE_OVERLAP_POINTS * scale)))
        if columns * rows <= MAX_TILES:
            return scale, columns, rows
        scale *= 0.9
        if scale <= whole * 1.5:   # tiles would gain little over the whole page
            return None


class NoOcrLanguage(RuntimeError):
    pass


class Document:
    """The pages of a PDF or the frames of an image, as PIL images no larger than the engine accepts."""

    def __init__(self, raw, suffix, max_dimension):
        self._max = max_dimension
        self._pdf = self._image = None
        if suffix.lower() == '.pdf':
            import pypdfium2
            self._pdf = pypdfium2.PdfDocument(raw)
            self.pages = len(self._pdf)
        else:
            from PIL import Image
            self._image = Image.open(BytesIO(raw))
            self.pages = int(getattr(self._image, 'n_frames', 1))

    def image(self, number):
        if not 1 <= number <= self.pages:
            raise ValueError('Page is outside the document.')
        if self._pdf is not None:
            page = self._pdf[number - 1]
            try:
                width, height = page.get_size()
                if width <= 0 or height <= 0:
                    raise ValueError('Invalid page size.')
                # Reserve a pixel for rounding each render dimension.
                edge_sum = width + height
                pixels = 2 * (MAX_RENDER_PIXELS - 1) / (
                    edge_sum + math.sqrt(edge_sum ** 2 + 4 * width * height * (MAX_RENDER_PIXELS - 1)))
                scale = min(RENDER_DPI / 72, self._max / max(width, height), pixels)
                bitmap = page.render(scale=scale)
                try:
                    return bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                page.close()
        self._image.seek(number - 1)
        width, height = self._image.size
        scale = min(1, self._max / max(width, height), math.sqrt(MAX_RENDER_PIXELS / (width * height)))
        if scale < 1:
            return self._image.resize((max(1, int(width * scale)), max(1, int(height * scale)))).convert('RGB')
        return self._image.convert('RGB')

    def tiles(self, number):
        """The page as images the engine can read: the whole page, or overlapping tiles of a large sheet."""
        if self._pdf is None:
            yield self.image(number)
            return
        if not 1 <= number <= self.pages:
            raise ValueError('Page is outside the document.')
        page = self._pdf[number - 1]
        try:
            width, height = page.get_size()   # as displayed; render crops are in the same frame
            grid = tile_grid(width, height, self._max)
            if grid is None:
                yield self.image(number)
                return
            scale, columns, rows = grid
            for row in range(rows):
                for column in range(columns):
                    left = max(0.0, column * width / columns - TILE_OVERLAP_POINTS)
                    right = min(width, (column + 1) * width / columns + TILE_OVERLAP_POINTS)
                    top = max(0.0, row * height / rows - TILE_OVERLAP_POINTS)
                    bottom = min(height, (row + 1) * height / rows + TILE_OVERLAP_POINTS)
                    bitmap = page.render(scale=scale, crop=(left, height - bottom, width - right, top))
                    try:
                        image = bitmap.to_pil().copy()
                    finally:
                        bitmap.close()
                    yield image
        finally:
            page.close()

    def close(self):
        if self._pdf is not None:
            self._pdf.close()
        if self._image is not None:
            self._image.close()



class TesseractEngine:
    """Local CLI alternative; install Tesseract and the requested language pack."""
    max_dimension = 2500

    def __init__(self, language="eng"):
        import re
        from shutil import which
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", language):
            raise ValueError("Invalid Tesseract language list.")
        self.command = which("tesseract")
        if not self.command:
            raise FileNotFoundError("Tesseract is not on PATH.")
        self.language = language

    def recognize(self, image):
        import subprocess
        data = BytesIO()
        image.save(data, format="PNG")
        result = subprocess.run(
            [self.command, "stdin", "stdout", "-l", self.language, "--psm", "11"],
            input=data.getvalue(), capture_output=True, timeout=60, check=True,
        )
        return result.stdout.decode("utf-8", errors="replace")
