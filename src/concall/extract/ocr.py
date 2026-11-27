"""OCR fallback for scanned pages.

Needs the `tesseract` binary on PATH. Without it, scanned pages are listed in the transcript
warnings and the rest of the document is still extracted.
"""

from __future__ import annotations

import logging
import shutil
from functools import cache
from typing import Any

import pymupdf

log = logging.getLogger(__name__)

MIN_TEXT_CHARS = 40


@cache
def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def needs_ocr(page: pymupdf.Page, text: str) -> bool:
    """Almost no text layer, but the page carries an image: a scan."""
    return len(text.strip()) < MIN_TEXT_CHARS and bool(page.get_images(full=False))  # type: ignore[no-untyped-call]


def ocr_textpage(page: pymupdf.Page) -> Any | None:
    """A TextPage built by OCR, or None when OCR isn't possible."""
    if not ocr_available():
        return None
    try:
        return page.get_textpage_ocr(language="eng", dpi=300, full=True)  # type: ignore[no-untyped-call]
    except Exception:  # a broken image or tesseract crash shouldn't sink the whole document
        log.warning("OCR failed", extra={"page": page.number + 1}, exc_info=True)
        return None
