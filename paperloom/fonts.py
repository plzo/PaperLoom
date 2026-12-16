"""Bounded subset-byte cache with deterministic Unicode cmap mapping."""
from __future__ import annotations

from collections import OrderedDict
from io import BytesIO
import hashlib
from pathlib import Path
import sys
import threading

import pymupdf as fitz

_LOCK = threading.Lock()
_FONT_FILENAME = "NotoSerifCJKsc-Regular.otf"
_BASE_CHARACTERS = frozenset(range(32, 127))
_CACHE_MAX_ENTRIES = 8
_CACHE_MAX_BYTES = 16 * 1024 * 1024
_CACHE: OrderedDict[tuple[Path, int, int, frozenset[int]], bytes] = OrderedDict()
_CACHE_BYTES = 0


def _subset_font(path: Path, characters: frozenset[int]) -> bytes:
    from fontTools import subset
    from fontTools.ttLib import TTFont

    # Outlines and metrics are unchanged; recomputing CFF bounds would walk
    # tens of thousands of retained (mostly empty) glyph IDs again on save.
    font = TTFont(path, lazy=True, recalcBBoxes=False, recalcTimestamp=False)
    try:
        # CJK compatibility characters can share a glyph with an ordinary
        # Unicode character. Remove unused aliases before MuPDF builds ToUnicode.
        for table in font["cmap"].tables:
            if table.isUnicode():
                table.cmap = {key: glyph for key, glyph in table.cmap.items() if key in characters}
        # MuPDF caches fonts by name. Name the effective character set, not the
        # text's order/repetitions, and mark it as an already-subsetted font so
        # subset_fonts(fallback=True) will not subset our CFF a second time.
        digest = hashlib.sha256("".join(map(chr, sorted(characters))).encode("utf-8", "surrogatepass")).digest()
        tag = "".join(chr(ord("A") + value % 26) for value in digest[:6])
        unique = tag + "+PaperLoomSerif-" + digest.hex()[:12]
        for record in font["name"].names:
            if record.nameID in (1, 3, 4, 6):
                record.string = unique.encode(record.getEncoding(), errors="replace")
        options = subset.Options()
        options.retain_gids = True
        options.layout_features = []
        options.name_IDs = [0, 1, 2, 3, 4, 5, 6]
        options.name_legacy = True
        options.notdef_glyph = True
        options.recalc_bounds = False
        options.recalc_timestamp = False
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(unicodes=characters)
        subsetter.subset(font)
        data = BytesIO()
        font.save(data)
        return data.getvalue()
    finally:
        font.close()


def font_archive(text: str) -> fitz.Archive | None:
    global _CACHE_BYTES
    path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "assets" / "fonts" / _FONT_FILENAME
    try:
        source = path.stat()
    except FileNotFoundError:
        return None
    characters = frozenset(map(ord, text)) | _BASE_CHARACTERS
    key = (path, source.st_mtime_ns, source.st_size, characters)
    # Keep the cache miss inside the lock: concurrent requests for the same
    # set must not do the expensive subset twice. No TTFont is shared either.
    with _LOCK:
        data = _CACHE.get(key)
        if data is not None:
            _CACHE.move_to_end(key)
        else:
            data = _subset_font(path, characters)
            if len(data) < _CACHE_MAX_BYTES:
                while _CACHE and (len(_CACHE) >= _CACHE_MAX_ENTRIES or _CACHE_BYTES + len(data) >= _CACHE_MAX_BYTES):
                    _, evicted = _CACHE.popitem(last=False)
                    _CACHE_BYTES -= len(evicted)
                _CACHE[key] = data
                _CACHE_BYTES += len(data)
    # ASCII/non-CJK pages still need the font resource referenced by current
    # CSS. Cache immutable bytes only; MuPDF Archive objects stay caller-local.
    return fitz.Archive((data, _FONT_FILENAME))
