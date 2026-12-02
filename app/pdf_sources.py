"""Local OCR for PDF pages that have an image and no selectable text."""

from functools import lru_cache
from threading import Lock

import pypdfium2 as pdfium
from pypdfium2 import raw


# PDFium prohibits simultaneous calls, even for different documents. Keep this
# shared with the preview endpoint, which can run in another API thread.
PDFIUM_LOCK = Lock()
_OCR_LOCK = Lock()
_MAX_IMAGE_EDGE = 2400


@lru_cache(maxsize=1)
def _ocr_engine():
    try:
        import onnxruntime  # noqa: F401  # RapidOCR's optional CPU backend
        from rapidocr import RapidOCR
    except ImportError:
        return None
    return RapidOCR(params={
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })


def scanned_page_image(content: bytes, page_number: int):
    """Return a bounded RGB PIL image for a raster page, or None for a blank page."""
    with PDFIUM_LOCK, pdfium.PdfDocument(content) as document:
        page = document[page_number - 1]
        try:
            if not any(page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])):
                return None
            scale = min(3.0, _MAX_IMAGE_EDGE / max(page.get_size()))
            bitmap = page.render(scale=scale, rev_byteorder=True)
            try:
                # Conversion and copy detach the image from PDFium's buffer.
                return bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()


def recognize_scan(image) -> str | None:
    """Return recognized text, or None when the OCR extra is unavailable."""
    with _OCR_LOCK:
        engine = _ocr_engine()
        if engine is None:
            return None
        result = engine(image)
        return "\n".join(result.txts or ())
