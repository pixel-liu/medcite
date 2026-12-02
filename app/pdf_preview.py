"""Render a bounded PDF preview and locate a uniquely matching evidence passage."""

from io import BytesIO
import unicodedata

import pypdfium2 as pdfium
from pypdfium2 import raw

from app.pdf_sources import PDFIUM_LOCK


def _without_spaces(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text) if not char.isspace())


def evidence_rectangles(page, bitmap, text):
    needle = _without_spaces(text)
    if not needle:
        return []
    text_page = page.get_textpage()
    try:
        characters = []
        positions = []
        for index in range(min(text_page.count_chars(), 50_000)):
            codepoint = raw.FPDFText_GetUnicode(text_page, index)
            if not 0 < codepoint <= 0x10FFFF:
                continue
            normalized = _without_spaces(chr(codepoint))
            characters.append(normalized)
            positions.extend([index] * len(normalized))
        haystack = "".join(characters)
        start = haystack.find(needle)
        if start < 0 or haystack.find(needle, start + 1) >= 0:
            return []
        rects = []
        converter = bitmap.get_posconv(page)
        first = positions[start]
        count = positions[start + len(needle) - 1] - first + 1
        for index in range(text_page.count_rects(first, count)):
            left, bottom, right, top = text_page.get_rect(index)
            x1, y1 = converter.to_bitmap(left, bottom)
            x2, y2 = converter.to_bitmap(right, top)
            x, right = sorted((max(0, min(x1, bitmap.width)), max(0, min(x2, bitmap.width))))
            y, bottom = sorted((max(0, min(y1, bitmap.height)), max(0, min(y2, bitmap.height))))
            if x < right and y < bottom:
                rects.append((x / bitmap.width, y / bitmap.height,
                              (right - x) / bitmap.width, (bottom - y) / bitmap.height))
        return rects
    finally:
        text_page.close()


def render_pdf_page(content: bytes, page_number: int, evidence: str = "") -> tuple[bytes, list]:
    with PDFIUM_LOCK, pdfium.PdfDocument(content) as document:
        page = document[page_number - 1]
        try:
            scale = min(2.0, 1500 / max(page.get_size()))
            bitmap = page.render(scale=scale, rev_byteorder=True)
            try:
                rectangles = evidence_rectangles(page, bitmap, evidence)
                image = bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()
    with BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue(), rectangles
