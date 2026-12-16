"""Region OCR contracts, with real MuPDF clips and deterministic fake OCR."""
from __future__ import annotations

from io import BytesIO
from threading import Event

import numpy as np
from PIL import Image
import pymupdf as fitz
import pytest

from paperloom.region_ocr import extract_regions


class Engine:
    def __init__(self, result=None):
        self.result = result if result is not None else [([[3, 3], [21, 3], [21, 15], [3, 15]], "Label", 0.99)]
        self.images = []

    def __call__(self, image):
        self.images.append(image.copy())
        return self.result, None


def bitmap(page, rect, *, patterned=False, size=(40, 40)):
    image = np.full((size[1], size[0], 3), 255, dtype=np.uint8)
    if patterned:
        image[3:7, 3:25] = 0
    stream = BytesIO()
    Image.fromarray(image).save(stream, format="PNG")
    page.insert_image(rect, stream=stream.getvalue(), keep_proportion=False)


def native(page):
    page.insert_text((15, 380), "Native content, equations and titles must remain intact. " * 3, fontsize=7)


def test_disjoint_regions_and_pdf_coordinates_leave_page_unchanged():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        bitmap(page, (30.25, 40.25, 80.25, 90.25), patterned=True)
        bitmap(page, (200, 100, 250, 180), patterned=True)
        before = page.get_pixmap().samples
        text = page.get_text()
        engine = Engine()
        result, warnings = extract_regions(page, engine)
        assert len(engine.images) == len(result) == 2
        assert max(engine.images[0].shape[:2]) < 170
        # Padded clip starts at 29.25; MuPDF raster origin is floor(29.25*3).
        assert result[0]["points"][0] == pytest.approx([30, 40])
        assert result[1]["points"][0] == pytest.approx([200, 100])
        assert set(result[0]) == {"points", "text", "confidence", "background"}
        assert result[0]["confidence"] == 0.99
        assert warnings == []
        assert page.get_text() == text
        assert page.get_pixmap().samples == before


@pytest.mark.parametrize("rectangles", [
    [(30, 40, 80, 90), (30, 40, 80, 90)],
    [(30, 40, 80, 90), (60, 40, 110, 90), (100, 40, 150, 90)],
    [(30, 40, 80, 90), (80, 40, 130, 90)],
])
def test_repeated_overlapping_and_stitched_images_run_once(rectangles):
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        for rect in rectangles:
            bitmap(page, rect, patterned=True)
        engine = Engine()
        result, _ = extract_regions(page, engine)
        assert len(engine.images) == len(result) == 1


def test_small_label_has_ink_and_is_not_skipped():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        bitmap(page, (20, 20, 26, 27), patterned=True)
        engine = Engine()
        result, warnings = extract_regions(page, engine)
        assert len(engine.images) == len(result) == 1
        assert not any("skipped" in warning for warning in warnings)


def test_tiny_uniform_logo_is_reported_not_silently_covered():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        bitmap(page, (20, 20, 21, 21), size=(1, 1))
        engine = Engine()
        result, warnings = extract_regions(page, engine)
        assert not engine.images and not result
        assert any("skipped" in warning and "no visible text evidence" in warning for warning in warnings)


@pytest.mark.parametrize("sparse", [True, False])
def test_full_page_fallback_for_sparse_or_vector_pages(sparse):
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        if not sparse:
            native(page)
            for index in range(13):
                page.draw_rect((20, 30 + 10 * index, 100, 38 + 10 * index))
        engine = Engine()
        _, warnings = extract_regions(page, engine)
        assert len(engine.images) == 1
        assert engine.images[0].shape[:2] == (880, 880)
        assert any("full-page fallback" in warning for warning in warnings)


def test_small_bitmap_does_not_hide_vector_diagram():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        bitmap(page, (300, 20, 320, 40), patterned=True)
        for index in range(13):
            page.draw_line((20, 30 + 10 * index), (100, 30 + 10 * index))
        engine = Engine()
        _, warnings = extract_regions(page, engine)
        assert any("full-page fallback" in warning for warning in warnings)
        assert len(engine.images) == 1  # Do not OCR bitmap and full page twice.


def test_plain_native_page_does_not_ocr():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        engine = Engine()
        assert extract_regions(page, engine) == ([], [])
        assert not engine.images


def test_large_image_tiled_at_three_times_and_overlap_deduplicated():
    class TileEngine(Engine):
        def __call__(self, image):
            self.images.append(image.copy())
            # For the two horizontal tiles, the same 585pt label is in overlap.
            x = 1755 if len(self.images) == 1 else 570
            return [([[x, 30], [x + 15, 30], [x + 15, 45], [x, 45]], "Linear", 0.98)], None

    with fitz.open() as doc:
        page = doc.new_page(width=1000, height=200)
        bitmap(page, (0, 0, 995, 100), patterned=True)
        engine = TileEngine()
        result, warnings = extract_regions(page, engine)
        assert len(engine.images) == 2
        assert max(max(image.shape[:2]) for image in engine.images) <= 1801
        assert len(result) == 1
        assert any("tiled" in warning for warning in warnings)


def test_background_uses_interior_not_external_frame():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        native(page)
        bitmap(page, (20, 20, 120, 120))
        page.draw_rect((39, 39, 61, 51), color=(1, 0, 0), width=2)
        engine = Engine([([[63, 63], [123, 63], [123, 87], [63, 87]], "Title", 0.99)])
        result, _ = extract_regions(page, engine)
        assert result[0]["background"] == pytest.approx((1, 1, 1))


def test_cancellation_before_and_after_engine():
    from paperloom.pdf_engine import Cancelled
    event = Event()
    event.set()
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        with pytest.raises(Cancelled):
            extract_regions(page, Engine(), event)
        event.clear()
        class CancellingEngine(Engine):
            def __call__(self, image):
                event.set()
                return super().__call__(image)
        with pytest.raises(Cancelled):
            extract_regions(page, CancellingEngine(), event)


def test_engine_errors_propagate_and_empty_pass_is_reported():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        bitmap(page, (20, 20, 120, 120))
        class BrokenEngine:
            def __call__(self, image):
                raise RuntimeError("OCR failed")
        with pytest.raises(RuntimeError, match="OCR failed"):
            extract_regions(page, BrokenEngine())
        result, warnings = extract_regions(page, Engine([]))
        assert result == []
        assert any("no text" in warning for warning in warnings)


def test_invalid_detection_is_explicitly_reported():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=400)
        bitmap(page, (20, 20, 120, 120))
        engine = Engine([([[float("nan"), 1]] * 4, "Bad", 0.99),
                         ([[4, 4]] * 4, "Degenerate", 0.99)])
        result, warnings = extract_regions(page, engine)
        assert not result
        assert len(warnings) == 2


def test_blocks_bounds_used_if_image_info_is_unavailable():
    with fitz.open() as doc:
        actual = doc.new_page(width=400, height=400)
        native(actual)
        bitmap(actual, (20, 20, 120, 120), patterned=True)
        class PageProxy:
            def __getattr__(self, name):
                return getattr(actual, name)
            def get_image_info(self):
                raise RuntimeError("No image-info support")
        engine = Engine()
        result, warnings = extract_regions(PageProxy(), engine)
        assert len(result) == len(engine.images) == 1
        assert any("image bounds unavailable" in warning for warning in warnings)
