"""Local, complete native-paper context; building it never makes a model request."""
from __future__ import annotations

import json
from pathlib import Path

import pymupdf as fitz

from .pdf_engine import check_cancel
from .storage import atomic_json


_MISSING_TEXT = "[No native text on this page. Page-level visual/OCR analysis is required.]"


def source_chunks(document: fitz.Document, limit: int = 22000) -> list[dict]:
    """Compatibility helper: cover every page without silently truncating text."""
    if limit < 1:
        raise ValueError("Chunk size must be positive")
    chunks, entries, length = [], [], 0
    for index, page in enumerate(document):
        text = page.get_text(sort=True).strip() or _MISSING_TEXT
        for start in range(0, len(text), limit):
            part = text[start:start + limit]
            if entries and length + len(part) > limit:
                chunks.append({"pages": entries})
                entries, length = [], 0
            entries.append({"page": index + 1, "text": part, "continuation": start > 0})
            length += len(part)
    if entries:
        chunks.append({"pages": entries})
    return chunks


def build_context(document: fitz.Document, translator, path: Path, force: bool = False, progress=None) -> dict:
    """Share full native source, not an abstract or a model-generated summary.

    ``translator`` is retained for API compatibility; only its cancellation event is
    needed. Page offsets refer to the original native text inside ``paper_text``.
    Scan-only pages are explicitly missing, never claimed as full OCR coverage.
    """
    cancel = getattr(translator, "cancel", None)
    check_cancel(cancel)
    if not force:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(saved, dict) and saved.get("context_version") == 2
                    and saved.get("pages_covered") == len(document)
                    and isinstance(saved.get("paper_text"), str)
                    and isinstance(saved.get("page_index"), list)
                    and len(saved["page_index"]) == len(document)):
                return saved
        except (OSError, ValueError, TypeError):
            pass
    if progress:
        progress("正在本地整理全文原文语境（不调用模型）…")
    parts, page_index, missing = [], [], []
    offset = 0
    for index, page in enumerate(document):
        check_cancel(cancel)
        text = page.get_text(sort=True)
        header = f"\n\n--- Page {index + 1} ---\n"
        parts.append(header)
        offset += len(header)
        page_index.append({"page": index + 1, "start": offset, "end": offset + len(text),
                           "has_native_text": bool(text.strip())})
        parts.append(text)
        offset += len(text)
        if not text.strip():
            missing.append(index + 1)
            parts.append(_MISSING_TEXT)
            offset += len(_MISSING_TEXT)
    result = {
        "context_version": 2,
        "paper_title": (document.metadata or {}).get("title", ""),
        "paper_text": "".join(parts),
        "page_index": page_index,
        "pages_covered": len(document),
        "missing_native_pages": missing,
        "basis": "full native source, all pages without truncation; scan-only pages require page-level OCR/vision",
    }
    check_cancel(cancel)
    atomic_json(path, result)
    return result
