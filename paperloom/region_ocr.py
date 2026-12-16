"""Read-only OCR of embedded image regions, using a caller-owned RapidOCR engine.

``extract_regions`` returns ``(detections, warnings)``. Each detection contains
``points`` in unrotated PDF page points, ``text``, ``confidence``, and an RGB
``background`` tuple in [0, 1]. The caller owns native-span/translation filtering
and foreground selection. Normalize page rotation before calling this module.
"""
from __future__ import annotations

import math

import numpy as np
import pymupdf as fitz

_REGION_SCALE = 3.0  # Keep seven-point diagram labels readable.
_MAX_EDGE = 1800
_TILE_OVERLAP = 24.0  # PDF points, sufficient for most short diagram labels.


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        # Preserve the application's cancellation type without a module cycle.
        from .pdf_engine import Cancelled
        raise Cancelled("已停止；已完成页面已保留。")


def _valid_rect(value, bounds, *, allow_lines=False):
    try:
        rect = fitz.Rect(value)
        if not all(math.isfinite(v) for v in rect):
            return None
        if allow_lines and rect.x1 >= rect.x0 and rect.y1 >= rect.y0:
            # Horizontal/vertical drawing paths have zero-area bounds but are
            # still vector evidence (arrows, chart rules, diagram connectors).
            rect += (-0.01, -0.01, 0.01, 0.01)
        rect &= bounds
        return rect if not rect.is_empty else None
    except (TypeError, ValueError):
        return None


def _merge_regions(regions):
    """Unite intersecting/repeated images and touching pieces of tiled figures."""
    merged = []
    for region in regions:
        rect = fitz.Rect(region)
        index = 0
        while index < len(merged):
            other = merged[index]
            if (rect + (-0.5, -0.5, 0.5, 0.5)).intersects(other):
                rect |= merged.pop(index)
                index = 0
            else:
                index += 1
        merged.append(rect)
    return sorted(merged, key=lambda r: (r.y0, r.x0))


def _tiles(rect):
    """Bound memory while retaining 3x detail, rather than shrinking a huge scan."""
    # Leave one raster pixel for MuPDF's outward rounding of fractional clips.
    side = (_MAX_EDGE - 1) / _REGION_SCALE
    def starts(low, high):
        result = [low]
        while result[-1] + side < high:
            result.append(min(result[-1] + side - _TILE_OVERLAP, high - side))
        return result
    for y in starts(rect.y0, rect.y1):
        for x in starts(rect.x0, rect.x1):
            yield fitz.Rect(x, y, min(x + side, rect.x1), min(y + side, rect.y1))


def _render(page, clip, scale):
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                          colorspace=fitz.csRGB, alpha=False)
    image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    return pix, image


def _deduplicate(detections):
    """Remove overlapping tile/figure detections, not separate repeated labels."""
    kept = []
    for detection in sorted(detections, key=lambda d: (-len(d["text"]), -d["confidence"])):
        points = detection["points"]
        rect = fitz.Rect(min(p[0] for p in points), min(p[1] for p in points),
                         max(p[0] for p in points), max(p[1] for p in points))
        text = "".join(detection["text"].casefold().split())
        duplicate = False
        for existing, other in kept:
            old_text = "".join(existing["text"].casefold().split())
            same_text = text == old_text or (len(text) >= 3 and text in old_text)
            if same_text and (rect & other).get_area() / min(rect.get_area(), other.get_area()) > 0.6:
                duplicate = True
                break
        if not duplicate:
            kept.append((detection, rect))
    return [d for d, rect in sorted(kept, key=lambda item: (item[1].y0, item[1].x0))]


def extract_regions(page, engine, cancel=None) -> tuple[list[dict], list[str]]:
    """Recognize bitmap labels without changing the page or creating an engine.

    Tiny regions are skipped *only* when their rendered pixels are nearly
    uniform, never merely because of size. All skips, empty passes, resolution
    limits and vector/sparse-page fallbacks are reported. OCR/render failures
    propagate: a failed region must not masquerade as completed OCR.
    """
    _check_cancel(cancel)
    warnings = []
    bounds = page.rect
    try:
        images = page.get_image_info()
    except Exception as exc:
        images = []
        warnings.append(f"OCR image bounds unavailable ({type(exc).__name__}); trying image blocks.")
    if not images:
        # BLOCKS retains image bounds without materializing embedded image bytes.
        try:
            images = [{"bbox": b[:4]} for b in page.get_text(
                "blocks", flags=fitz.TEXTFLAGS_BLOCKS | fitz.TEXT_PRESERVE_IMAGES) if b[6] == 1]
        except Exception as exc:
            warnings.append(f"OCR image blocks unavailable ({type(exc).__name__}).")
    regions = []
    for image in images:
        rect = _valid_rect(image.get("bbox"), bounds)
        if rect is None:
            warnings.append("OCR skipped: invalid or off-page image bounds.")
        else:
            regions.append(rect)
    regions = _merge_regions(regions)
    _check_cancel(cancel)
    effective = []
    for rect in regions:
        if min(rect.width, rect.height) < 8 or rect.get_area() < 64:
            _, probe = _render(page, rect, _REGION_SCALE)
            # Conservative evidence test: ANY nontrivial ink/texture merits OCR.
            # Channel-wise range avoids treating a solid colored pixel as text.
            if probe.size and np.max(np.ptp(probe.reshape(-1, 3), axis=0)) <= 6:
                warnings.append(f"OCR skipped: tiny uniform image {tuple(round(v, 2) for v in rect)}; no visible text evidence.")
                continue
        effective.append(rect)
        _check_cancel(cancel)
    try:
        native_chars = len(page.get_text().strip())
        drawings = page.get_drawings()
    except Exception as exc:
        native_chars, drawings = 0, []
        warnings.append(f"OCR layout evidence unavailable ({type(exc).__name__}); treating page as sparse.")
    # Small bitmap decorations must not hide a vector diagram elsewhere on page.
    outside_drawings = 0
    if len(drawings) > 12:
        for drawing in drawings:
            rect = _valid_rect(drawing.get("rect"), bounds, allow_lines=True)
            if rect is not None and not any(region.contains((rect.tl + rect.br) * 0.5)
                                               for region in effective):
                outside_drawings += 1
    fallback = (not effective and (native_chars < 80 or len(drawings) > 12)) or outside_drawings > 12
    if fallback:
        warnings.append("OCR full-page fallback: sparse native text or vector drawing regions not covered by bitmaps; recognition is not guaranteed complete.")
        # Retain the previous bounded full-page path for vector-only diagrams.
        scale = min(2.2, 2000 / max(bounds.width, bounds.height))
        work = [(bounds, scale)]
    else:
        work = []
        for rect in effective:
            padded = (rect + (-1, -1, 1, 1)) & bounds
            tiles = list(_tiles(padded))
            if len(tiles) > 1:
                warnings.append(f"OCR tiled large image into {len(tiles)} overlapping regions at 3x; labels crossing tile boundaries may require review.")
            work.extend((tile, _REGION_SCALE) for tile in tiles)
    detections = []
    for clip, scale in work:
        _check_cancel(cancel)
        pix, image = _render(page, clip, scale)
        _check_cancel(cancel)
        raw, _ = engine(image)
        _check_cancel(cancel)
        if not raw:
            warnings.append(f"OCR found no text in region {tuple(round(v, 2) for v in clip)}; not evidence of complete recognition.")
        for points, text, confidence in raw or []:
            if not text or not math.isfinite(float(confidence)):
                warnings.append("OCR skipped: empty text or invalid confidence.")
                continue
            coordinates = np.asarray(points, dtype=float)
            if coordinates.shape != (4, 2) or not np.isfinite(coordinates).all():
                warnings.append("OCR skipped: invalid detection coordinates.")
                continue
            x0, y0 = np.floor(coordinates.min(axis=0)).astype(int)
            x1, y1 = np.ceil(coordinates.max(axis=0)).astype(int)
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(pix.width, x1), min(pix.height, y1)
            if x1 <= x0 or y1 <= y0:
                warnings.append("OCR skipped: empty or off-region detection.")
                continue
            # Interior median is not contaminated by exterior colored frames.
            background = tuple(float(v) / 255 for v in np.median(image[y0:y1, x0:x1], axis=(0, 1)))
            # MuPDF rounds fractional clip edges to integer raster origins.
            # Using pix.x/y (rather than rounded clip.x0/y0) avoids an offset.
            pdf_points = [[min(clip.x1, max(clip.x0, (x + pix.x) / scale)),
                           min(clip.y1, max(clip.y0, (y + pix.y) / scale))]
                          for x, y in coordinates]
            if max(p[0] for p in pdf_points) <= min(p[0] for p in pdf_points) or max(p[1] for p in pdf_points) <= min(p[1] for p in pdf_points):
                warnings.append("OCR skipped: degenerate PDF detection.")
                continue
            detections.append({"points": pdf_points, "text": str(text),
                               "confidence": float(confidence), "background": background})
    _check_cancel(cancel)
    return _deduplicate(detections), warnings
