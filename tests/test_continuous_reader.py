"""Native Qt continuous reader regressions; no network or pytest-qt required."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pymupdf as fitz
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from paperloom.continuous_reader import (
    CACHE_LIMIT_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, ContinuousPdfPane,
    _RenderJob, _Request, _Result,
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture
def pane(app):
    widget = ContinuousPdfPane()
    widget.resize(670, 750)
    widget.show()
    app.processEvents()
    yield widget
    widget.close()
    widget.pool.waitForDone()
    app.processEvents()
    widget.deleteLater()
    app.processEvents()


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "continuous.pdf"
    with fitz.open() as doc:
        for number in range(40):
            page = doc.new_page(width=500 if number % 3 else 700,
                                height=700 if number % 3 else 500)
            page.insert_text((40, 70), f"Continuous page {number + 1}", fontsize=20)
            page.insert_text((40, 130), "Drag to select this readable text.", fontsize=13)
            page.draw_rect((40, 180, 180, 230), color=(0.1, 0.5, 0.45), fill=(0.8, 0.94, 0.91))
        doc.save(path)
    return str(path)


def settle(app, pane, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        pane._update_wanted()
        missing = [i for i in pane._wanted if pane._pages[i][0]
                   and i not in pane._errors and i not in pane._messages
                   and pane._key(i) not in pane.cache]
        if not pane._jobs and not missing:
            return
        QTest.qWait(10)
    raise AssertionError(f"Render did not settle: wanted={pane._wanted}, missing={missing}")


def test_auto_open_and_navigation_keeps_document(app, pane, pdf):
    pane.show_page(pdf, 0)
    settle(app, pane)
    assert pane.page_count == 40
    old_cache = set(pane.cache)
    changes = []
    pane.current_page_changed.connect(changes.append)
    pane.show_page(pdf, 12)
    settle(app, pane)
    assert pane.page == 12 and pane.path == pdf
    assert changes[-1] == 12
    assert pane.page_count == 40
    assert old_cache & set(pane.cache)
    pane.set_scroll_position(12, 0.3)
    before = pane.scroll_position()
    pane.show_page(pdf, 12, reset_scroll=False)
    assert pane.scroll_position() == before
    # The final page is landscape and shorter than the viewport: still reachable.
    pane.show_page(pdf, 39)
    settle(app, pane)
    assert pane.page == 39


def test_placeholders_and_live_translation_replacement(app, pane, pdf):
    pane.set_document([("", 0)] * 40)
    pane.set_placeholder("Waiting for translation")
    pane.show_page(pdf, 11)  # Source path must NOT masquerade as a translation.
    settle(app, pane)
    assert pane.page == 11
    assert pane.path == "" and not pane.cache and not pane._jobs
    assert all(not source for source, _ in pane._pages)
    pane.set_scroll_position(11, 0.23)
    before = pane.scroll_position()
    pane.set_page_source(11, pdf, 3)
    settle(app, pane)
    assert pane.path == pdf
    assert pane._pages[11] == (pdf, 3)
    assert pane.scroll_position()[0] == before[0]
    assert pane.scroll_position()[1] == pytest.approx(before[1], abs=0.002)
    assert {key[:2] for key in pane.cache} == {(pdf, 3)}
    token, cache = pane.token, list(pane.cache)
    pane.set_page_source(11, pdf, 3)
    assert pane.token == token and list(pane.cache) == cache  # UI refresh is a no-op.
    pane.set_page_source(11, "")
    settle(app, pane)
    assert pane.path == "" and not pane.cache


def test_scroll_sync_different_heights_zoom_and_resize(app, pane, pdf):
    other = ContinuousPdfPane()
    other.resize(420, 600)
    other.show()
    try:
        pane.set_document([(pdf, i) for i in range(40)])
        other.set_document([(pdf, (i + 1) % 40) for i in range(40)])
        pane.set_scroll_position(13, 0.37)
        settle(app, pane)
        page, fraction = pane.scroll_position()
        other.set_scroll_position(page, fraction)
        settle(app, other)
        assert other.scroll_position()[0] == page
        assert other.scroll_position()[1] == pytest.approx(fraction, abs=0.003)
        pane.set_zoom(2.7)
        settle(app, pane)
        assert pane.scroll_position()[0] == page
        assert pane.scroll_position()[1] == pytest.approx(fraction, abs=0.003)
        pane.resize(850, 900)
        settle(app, pane)
        assert pane.scroll_position()[0] == page
        assert pane.scroll_position()[1] == pytest.approx(fraction, abs=0.003)
    finally:
        other.close()
        other.pool.waitForDone()
        app.processEvents()
        other.deleteLater()


def test_fast_scroll_has_no_queue_and_only_renders_hot_pages(app, pane, pdf):
    pane.set_document([(pdf, i) for i in range(40)])
    for index in range(1, 39):
        pane.set_scroll_position(index, 0.25)
        app.processEvents()
        assert len(pane._jobs) <= 1
    pane.set_scroll_position(33, 0.2)
    settle(app, pane)
    assert pane.page == 33
    assert set(pane._sizes) <= set(pane._wanted)
    assert all(key[1] in pane._wanted for key in pane.cache)
    assert len(pane.cache) <= 4


def test_stale_job_not_cached_after_resize_or_zoom(app, pane, pdf):
    pane.set_document([(pdf, i) for i in range(40)])
    pane.timer.stop()
    pane.pool.waitForDone()
    app.processEvents()
    request = _Request(9999, pane.token, 0, pdf, 0, pane._requested_width())
    job = _RenderJob(request)
    pane._jobs[request.serial] = job
    pane.set_zoom(2.0)
    pane.resize(810, 700)
    image = QImage(8, 8, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.red)
    pane._rendered(request.serial, _Result(image=image, size=(500, 700)))
    assert request.key not in pane.cache
    settle(app, pane)
    assert all(key[2] == pane._requested_width() for key in pane.cache)


def test_cache_and_pixel_budgets(app, pane, pdf):
    pane.show_page(pdf, 0)
    pane.set_zoom(8)
    for index in range(0, 40, 4):
        pane.set_scroll_position(index, 0.2)
        settle(app, pane)
        assert pane.cache_bytes <= CACHE_LIMIT_BYTES
        assert pane.cache_bytes == sum(image.sizeInBytes() for image in pane.cache.values())
        for image in pane.cache.values():
            assert image.width() * image.height() <= MAX_IMAGE_PIXELS
            assert max(image.width(), image.height()) <= MAX_IMAGE_SIDE


def test_selection_copy_and_current_page_hits(app, pane, pdf):
    pane.show_page(pdf, 1)
    settle(app, pane)
    selected = []
    selections = []
    pane.text_selected.connect(selected.append)
    pane.selection_changed.connect(lambda page, boxes, text: selections.append((page, boxes, text)))
    rect = pane._page_rect(1)
    size = pane._sizes[1]
    start = QPoint(round(rect.x() + 25 * rect.width() / size[0]),
                   round(rect.y() + 40 * rect.height() / size[1]))
    end = QPoint(round(rect.x() + 450 * rect.width() / size[0]),
                 round(rect.y() + 145 * rect.height() / size[1]))
    QTest.mousePress(pane.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(pane.viewport(), end)
    QTest.mouseRelease(pane.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert any("Continuous page 2" in text for text in selected)
    assert selections[0][0] == 1
    assert selections[0][1][0] == pytest.approx((25, 40, 450, 145), abs=1)
    assert selections[0][2] == selected[0]
    QTest.keyClick(pane, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert "Drag to select" in QApplication.clipboard().text()
    assert selected[-1] == "__copy__"
    pane.set_hits([(40, 580, 180, 610)], 0)
    assert pane._hit_page == 1
    assert pane._hits and pane._active_hit == 0
    assert pane._page_rect(1).y() < 0  # Search result below the fold was revealed.
    pane.show_page(pdf, 8)
    assert pane._hit_page == 1  # Never paint this page's highlights on page 8.


def test_duplicate_source_geometry_and_first_render_search(app, pane, pdf):
    pane.set_document([(pdf, 0), (pdf, 0), (pdf, 0), (pdf, 1)])
    settle(app, pane)
    assert pane._key(0) == pane._key(1)
    assert pane._page_size(0) == pane._page_size(1) == (700, 500)
    assert pane._heights[0] == pane._heights[1]
    pane.show_page(pdf, 3)
    pane.set_hits([(40, 600, 180, 630)])
    settle(app, pane)
    assert pane._hit_page == 3
    rect = pane._page_rect(3)
    hit_y = rect.y() + 600 * rect.height() / pane._page_size(3)[1]
    assert 0 <= hit_y < pane.viewport().height()


def test_eye_mode_and_annotations_do_not_mutate_cached_images(app, pane, pdf):
    pane.show_page(pdf, 1)
    settle(app, pane)
    image = pane.cache[pane._key(1)]
    original = image.copy()
    token, cache_bytes = pane.token, pane.cache_bytes
    rect = pane._page_rect(1)
    size = pane._page_size(1)
    x = round(rect.x() + 300 * rect.width() / size[0])
    y = round(rect.y() + 250 * rect.height() / size[1])
    before = pane.viewport().grab().toImage().pixelColor(x, y)
    pane.set_eye_mode(True)
    app.processEvents()
    warm = pane.viewport().grab().toImage().pixelColor(x, y)
    assert warm.red() > warm.blue() and warm != before
    pane.set_annotations(1, [{"bbox": [250, 220, 350, 280], "kind": "highlight"},
                             {"bbox": [250, 300, 350, 330], "kind": "note", "text": "A useful note"},
                             {"bbox": [0, 0, 0, 10], "kind": "highlight"}])
    app.processEvents()
    marked = pane.viewport().grab().toImage().pixelColor(x, y)
    assert marked != warm
    assert len(pane._annotations[1]) == 2
    assert pane.token == token and pane.cache_bytes == cache_bytes
    assert pane.cache[pane._key(1)] == original
    pane.set_annotations(1, [])
    pane.set_eye_mode(False)
    app.processEvents()
    restored = pane.viewport().grab().toImage().pixelColor(x, y)
    assert restored == before
    pane.set_annotations(1, [{"bbox": [1, 2, 3, 4], "kind": "note"}])
    pane.set_document([])
    assert not pane._annotations


def test_zoomed_search_reveals_whole_hit_horizontally(app, pane, pdf):
    pane.show_page(pdf, 1)
    pane.set_zoom(1.7)
    settle(app, pane)
    pane.set_hits([(220, 100, 400, 130)])
    rect = pane._page_rect(1)
    right_edge = rect.x() + 400 * rect.width() / pane._page_size(1)[0]
    assert right_edge <= pane.viewport().width() - 24


def test_search_near_page_top_does_not_jump_to_previous_page(app, pane, pdf):
    pane.set_document([(pdf, i) for i in range(40)])
    pane.show_page(pdf, 5)
    pane.set_hits([(40, 10, 180, 30)])
    settle(app, pane)
    assert pane.page == 5
    assert pane._hit_page == 5
    assert pane.scroll_position()[0] == 5
    assert pane.verticalScrollBar().value() >= pane._tops[5]


def test_rotated_page_drag_selection(app, pane, tmp_path):
    path = str(tmp_path / "rotated.pdf")
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((40, 100), "Rotated readable selection", fontsize=18)
        page.set_rotation(90)
        doc.save(path)
    pane.show_page(path, 0)
    settle(app, pane)
    with fitz.open(path) as doc:
        clip = doc[0].search_for("Rotated readable selection")[0] * doc[0].rotation_matrix
    rect = pane._page_rect(0)
    size = pane._page_size(0)
    start = QPoint(round(rect.x() + (clip.x0 - 3) * rect.width() / size[0]),
                   round(rect.y() + (clip.y0 - 3) * rect.height() / size[1]))
    end = QPoint(round(rect.x() + (clip.x1 + 3) * rect.width() / size[0]),
                 round(rect.y() + (clip.y1 + 3) * rect.height() / size[1]))
    selected = []
    pane.text_selected.connect(selected.append)
    QTest.mousePress(pane.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(pane.viewport(), end)
    QTest.mouseRelease(pane.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert selected == ["Rotated readable selection"]


def test_close_during_active_render_is_safe(app, pdf):
    widget = ContinuousPdfPane()
    widget.resize(1000, 1000)
    widget.show()
    widget.show_page(pdf, 20)
    widget._pump()
    assert widget._jobs
    widget.close()
    widget.pool.waitForDone()
    app.processEvents()
    assert not widget._jobs
    assert not widget.cache
    widget.deleteLater()
    app.processEvents()


def test_empty_document_and_invalid_inputs(app, pane):
    pane.set_document([])
    pane.set_placeholder("Open a document")
    pane.set_scroll_position(1, 0.5)
    pane.set_hits([])
    assert pane.page_count == 0
    assert pane.scroll_position() == (0, 0.0)
    assert pane.verticalScrollBar().maximum() == 0
    with pytest.raises(IndexError):
        pane.set_page_source(0, "x.pdf")
    with pytest.raises(ValueError):
        pane.set_document([("x.pdf", -1)])
    for zoom in (0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            pane.set_zoom(zoom)
