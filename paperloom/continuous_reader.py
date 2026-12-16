"""Native, virtualized continuous PDF reading without one widget/image per page.

``set_document`` supplies logical pages, including ("", 0) translation placeholders.
With that explicit mapping, ``show_page(path, page, ...)`` navigates to a *logical*
page; the mapping, not ``path``, determines its content. Without an explicit
mapping, show_page opens all pages of the supplied PDF for PdfPane compatibility.
All page numbers and scroll-position fractions are zero based.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass
import math
from threading import Event

import pymupdf as fitz
from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QMenu


CACHE_LIMIT_BYTES = 48 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_SIDE = 6000
# Four hot pages fit in the cache even at high zoom. The displayed page may be
# larger; painting scales the bounded image rather than allocating a second copy.
_RENDER_PIXELS = min(MAX_IMAGE_PIXELS, 4_000_000)
_MARGIN = 18
_GAP = 18
_DEFAULT_SIZE = (595.0, 842.0)


def _scale(size: tuple[float, float], width: int, pixel_limit: int) -> float:
    w, h = size
    return min(4.0, max(0.001, width / w),
               (MAX_IMAGE_SIDE - 1) / max(w, h),
               math.sqrt((pixel_limit - 16000) / (w * h)))


@dataclass(frozen=True)
class _Request:
    serial: int
    token: int
    index: int
    path: str
    pdf_page: int
    width: int

    @property
    def key(self) -> tuple[str, int, int]:
        return self.path, self.pdf_page, self.width


@dataclass
class _Result:
    image: QImage | None = None
    size: tuple[float, float] | None = None
    error: str = ""


class _RenderSignals(QObject):
    done = Signal(int, object)


class _RenderJob(QRunnable):
    """Own the PDF, image and signal object until this one request completes."""

    def __init__(self, request: _Request):
        super().__init__()
        self.request = request
        self.cancelled = Event()
        self.signals = _RenderSignals()

    def run(self):
        result = _Result()
        try:
            if not self.cancelled.is_set():
                with fitz.open(self.request.path) as document:
                    page = document[self.request.pdf_page]
                    result.size = (float(page.rect.width), float(page.rect.height))
                    if not self.cancelled.is_set():
                        scale = _scale(result.size, self.request.width, _RENDER_PIXELS)
                        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale),
                                              colorspace=fitz.csRGB, alpha=False)
                        if not self.cancelled.is_set():
                            result.image = QImage(pix.samples, pix.width, pix.height,
                                                  pix.stride, QImage.Format.Format_RGB888).copy()
        except Exception as error:
            result.error = str(error)
        # Always complete, including cancellation, so the GUI can release its
        # strong reference and start the newest request. No worker captures a pane.
        self.signals.done.emit(self.request.serial, result)


class ContinuousPdfPane(QAbstractScrollArea):
    text_selected = Signal(str)
    zoom_requested = Signal(int)
    current_page_changed = Signal(int)
    selection_changed = Signal(int, object, str)
    navigate = Signal(int)  # Compatibility; scrolling does not request page turns.

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path, self.page, self.zoom, self.token = "", 0, 1.0, 0
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(30)
        self.timer.timeout.connect(self._pump)
        self.cache: OrderedDict[tuple[str, int, int], QImage] = OrderedDict()
        self._cache_bytes = 0
        self._pages: list[tuple[str, int]] = []
        self._explicit_document = False
        self._automatic_path = ""
        self._sizes: dict[int, tuple[float, float]] = {}
        self._source_sizes: dict[tuple[str, int], tuple[float, float]] = {}
        self._tops: list[int] = []
        self._widths: list[int] = []
        self._heights: list[int] = []
        self._content_width = 0
        self._messages: dict[int, str] = {}
        self._errors: dict[int, str] = {}
        self._annotations: dict[int, list[dict]] = {}
        self._eye_mode = False
        self._placeholder = "本页尚未翻译\n\n生成译文后会在这里显示。"
        self._empty_message = "打开一篇论文，开始专注阅读"
        self._jobs: dict[int, _RenderJob] = {}
        self._serial = 0
        self._wanted: list[int] = []
        self._layout_busy = False
        self._closing = False
        self._hits: list = []
        self._active_hit = 0
        self._hit_page = -1
        self._selection_page = -1
        self._selection = QRectF()  # PDF coordinates in the rotated page view.
        self._drag_start: QPointF | None = None
        self._selected_text = ""
        # Compatibility alias: this is a single viewport, never a page-sized
        # canvas holding an additional pixmap. Use the pane API for page state.
        self.canvas = self.viewport()
        self.setFrameShape(QAbstractScrollArea.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.setStyleSheet("QAbstractScrollArea {background:#e8eded; border:0;}")
        self.verticalScrollBar().setSingleStep(45)
        self.horizontalScrollBar().setSingleStep(45)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.horizontalScrollBar().valueChanged.connect(self.viewport().update)

    @property
    def page_count(self) -> int:
        return len(self._pages)

    @property
    def cache_bytes(self) -> int:
        return self._cache_bytes

    def set_document(self, pages: list[tuple[str, int]]):
        """Replace the logical document. Empty paths remain genuine placeholders.

        Only visible pages and one neighbour on either side are opened/rendered.
        Page geometry is learned with those renders; unseen pages use A4 estimates.
        Replacing a document resets navigation and selection, but not the zoom.
        """
        normalized = [(str(path) if path else "", int(page)) for path, page in pages]
        if any(page < 0 for _, page in normalized):
            raise ValueError("PDF 页索引不能为负数")
        self._explicit_document = True
        self._automatic_path = ""
        self._replace_document(normalized)

    def _replace_document(self, pages: list[tuple[str, int]]):
        self._invalidate()
        self._pages = pages
        self._sizes.clear()
        self._source_sizes.clear()
        self._messages.clear()
        self._errors.clear()
        self._annotations.clear()
        self._hits, self._hit_page = [], -1
        self._clear_selection()
        self.page = 0
        self.path = pages[0][0] if pages else ""
        self._layout((0, 0.0))
        self.viewport().update()

    def set_page_source(self, index: int, path: str, pdf_page: int = 0):
        """Replace one logical page (e.g. a newly completed cached translation)."""
        if not 0 <= index < len(self._pages):
            raise IndexError(index)
        if pdf_page < 0:
            raise ValueError("PDF 页索引不能为负数")
        source = (str(path) if path else "", int(pdf_page))
        if self._pages[index] == source:
            return
        anchor = self.scroll_position()
        self._invalidate(clear_cache=False)
        old_path, old_page = self._pages[index]
        for key in list(self.cache):
            if key[:2] == (old_path, old_page):
                self._cache_bytes -= self.cache.pop(key).sizeInBytes()
        self._pages[index] = source
        self._sizes.pop(index, None)
        self._messages.pop(index, None)
        self._errors.pop(index, None)
        if self._selection_page == index:
            self._clear_selection()
        if self._hit_page == index:
            self._hits, self._hit_page = [], -1
        if self.page == index:
            self.path = source[0]
        self._layout(anchor)
        self.viewport().update()

    def set_placeholder(self, text: str):
        """Set the text for empty-path pages, or for a document with no pages."""
        self._placeholder = str(text)
        self._empty_message = str(text)
        self.viewport().update()

    def set_eye_mode(self, enabled: bool):
        """Warm the paper during painting only; cached PDF images stay untouched."""
        self._eye_mode = bool(enabled)
        self.viewport().update()

    def set_annotations(self, logical_page: int, items: list[dict]):
        """Replace in-memory highlights/notes in rotated PDF-view coordinates.

        Each item has bbox=[x0,y0,x1,y1], kind='highlight' or 'note', and optional
        text. The caller owns persistence and reloading after set_document().
        """
        index = int(logical_page)
        if not 0 <= index < len(self._pages):
            raise IndexError(index)
        annotations = []
        for item in items:
            try:
                bbox = tuple(float(value) for value in item["bbox"])
                kind = item.get("kind", "highlight")
                if len(bbox) != 4 or not all(math.isfinite(value) for value in bbox):
                    continue
                if bbox[2] <= bbox[0] or bbox[3] <= bbox[1] or kind not in ("highlight", "note"):
                    continue
                annotations.append({"bbox": bbox, "kind": kind, "text": str(item.get("text", ""))})
            except (KeyError, TypeError, ValueError):
                continue
        if annotations:
            self._annotations[index] = annotations
        else:
            self._annotations.pop(index, None)
        self.viewport().update()

    def show_page(self, path: str, page: int, message: str = "", reset_scroll: bool = True):
        """Navigate, retaining the complete logical document and rendered neighbours.

        With set_document(), ``page`` is logical and ``path`` does not replace its
        source. Without it, a new nonempty path opens the entire PDF automatically.
        Repeating the current page with reset_scroll=False never jumps to its top.
        """
        path = str(path) if path else ""
        if not self._explicit_document and (path != self._automatic_path or not self._pages):
            if path:
                try:
                    with fitz.open(path) as document:
                        pages = [(path, i) for i in range(len(document))]
                except Exception as error:
                    pages, message = [("", 0)], "无法打开文档：" + str(error)
            else:
                pages = [("", 0)]
            self._automatic_path = path
            self._replace_document(pages)
        if not self._pages:
            if message:
                self._empty_message = message
            self.viewport().update()
            return
        index = max(0, min(int(page), len(self._pages) - 1))
        changed = index != self.page
        if message:
            self._messages[index] = message
        else:
            self._messages.pop(index, None)
        if changed or reset_scroll:
            self.set_scroll_position(index, 0.0)
        self._scrolled()
        self.viewport().update()

    def set_zoom(self, zoom: float):
        zoom = float(zoom)
        if not math.isfinite(zoom) or zoom <= 0:
            raise ValueError("缩放比例必须为正数")
        zoom = min(8.0, max(0.1, zoom))
        if zoom == self.zoom:
            return
        anchor = self.scroll_position()
        self.zoom = zoom
        self._invalidate()
        self._layout(anchor)
        self.viewport().update()

    def scroll_position(self) -> tuple[int, float]:
        """Return the logical page and normalized page-y at the viewport top.

        Inter-page gaps clamp to the preceding page's bottom. At document ends
        the native scrollbar clamps positions to the available scroll range.
        """
        if not self._tops:
            return 0, 0.0
        y = self.verticalScrollBar().value()
        index = max(0, min(bisect_right(self._tops, y) - 1, len(self._tops) - 1))
        fraction = (y - self._tops[index]) / max(1, self._heights[index])
        return index, min(1.0, max(0.0, fraction))

    def set_scroll_position(self, page: int, fraction: float):
        """Restore/synchronize by logical page, independent of page pixel heights."""
        if not self._pages:
            return
        fraction = float(fraction)
        if not math.isfinite(fraction):
            raise ValueError("页内位置必须为有限数值")
        index = max(0, min(int(page), len(self._pages) - 1))
        y = self._tops[index] + round(min(1.0, max(0.0, fraction)) * self._heights[index])
        self.verticalScrollBar().setValue(y)
        self._scrolled()

    def _invalidate(self, clear_cache: bool = True):
        self.token += 1
        for job in self._jobs.values():
            job.cancelled.set()
        if clear_cache:
            self.cache.clear()
            self._cache_bytes = 0
        if not self._closing:
            self.timer.start()

    def _requested_width(self) -> int:
        return max(1, round(max(120, self.viewport().width() - 2 * _MARGIN) * self.zoom))

    def _page_size(self, index: int) -> tuple[float, float]:
        return self._sizes.get(index, self._source_sizes.get(self._pages[index], _DEFAULT_SIZE))

    def _key(self, index: int) -> tuple[str, int, int]:
        return (*self._pages[index], self._requested_width())

    def _layout(self, anchor: tuple[int, float] | None = None):
        if self._layout_busy:
            return
        self._layout_busy = True
        try:
            # Scrollbars can reduce the viewport. A second pass resolves that
            # without a resize/render loop or a separate page-widget hierarchy.
            for _ in range(3):
                viewport_width = self.viewport().width()
                width = self._requested_width()
                tops, widths, heights = [], [], []
                y = _MARGIN
                for index in range(len(self._pages)):
                    size = self._page_size(index)
                    scale = _scale(size, width, MAX_IMAGE_PIXELS)
                    w, h = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
                    tops.append(y)
                    widths.append(w)
                    heights.append(h)
                    y += h + _GAP
                self._tops, self._widths, self._heights = tops, widths, heights
                self._content_width = max(widths, default=0) + 2 * _MARGIN
                self.horizontalScrollBar().setPageStep(max(1, self.viewport().width()))
                self.horizontalScrollBar().setRange(0, max(0, self._content_width - self.viewport().width()))
                self.verticalScrollBar().setPageStep(max(1, self.viewport().height()))
                # Even a short landscape final page must be reachable as the
                # current logical page, rather than forever reporting its predecessor.
                maximum = max(0, y - self.viewport().height(), tops[-1]) if tops else 0
                self.verticalScrollBar().setRange(0, maximum)
                if self.viewport().width() == viewport_width:
                    break
            if anchor is not None and self._tops:
                index = max(0, min(anchor[0], len(self._tops) - 1))
                self.verticalScrollBar().setValue(self._tops[index] + round(anchor[1] * self._heights[index]))
        finally:
            self._layout_busy = False
        self._scrolled()

    def _page_rect(self, index: int) -> QRectF:
        width = max(self.viewport().width(), self._content_width)
        x = (width - self._widths[index]) / 2 - self.horizontalScrollBar().value()
        return QRectF(x, self._tops[index] - self.verticalScrollBar().value(),
                      self._widths[index], self._heights[index])

    def _visible_pages(self) -> list[int]:
        if not self._tops:
            return []
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        first = max(0, bisect_right(self._tops, top) - 1)
        last = min(len(self._tops), bisect_right(self._tops, bottom))
        return [i for i in range(first, last) if self._tops[i] + self._heights[i] >= top]

    def _update_wanted(self):
        visible = self._visible_pages()
        self._wanted = list(visible)
        if visible:
            if visible[0] > 0:
                self._wanted.append(visible[0] - 1)
            if visible[-1] + 1 < len(self._pages):
                self._wanted.append(visible[-1] + 1)

    @Slot()
    def _scrolled(self):
        if self._layout_busy:
            return
        index, _ = self.scroll_position()
        changed = index != self.page
        self.page = index
        self.path = self._pages[index][0] if self._pages else ""
        self._update_wanted()
        self.viewport().update()
        if not self._closing:
            self.timer.start()
        if changed:
            self.current_page_changed.emit(index)

    @Slot()
    def _pump(self):
        if self._closing or self._jobs:
            return
        self._update_wanted()
        for index in self._wanted:
            if not self._pages[index][0] or index in self._messages or index in self._errors:
                continue
            key = self._key(index)
            if key in self.cache:
                continue
            self._serial += 1
            request = _Request(self._serial, self.token, index, *self._pages[index], self._requested_width())
            job = _RenderJob(request)
            self._jobs[request.serial] = job
            job.signals.done.connect(self._rendered)
            self.pool.start(job)
            return

    @Slot(int, object)
    def _rendered(self, serial: int, result: _Result):
        job = self._jobs.pop(serial, None)
        if job is None:
            return
        request = job.request
        valid = (not self._closing and not job.cancelled.is_set()
                 and request.token == self.token and request.index < len(self._pages)
                 and self._key(request.index) == request.key)
        if valid:
            self._update_wanted()
            if request.index in self._wanted:
                if result.size is not None and self._sizes.get(request.index) != result.size:
                    anchor = self.scroll_position()
                    self._sizes[request.index] = result.size
                    self._source_sizes[(request.path, request.pdf_page)] = result.size
                    self._layout(anchor)
                    if self._hit_page == request.index and self._hits:
                        self.scroll_to_hit()
                if result.error:
                    self._errors[request.index] = result.error
                elif result.image is not None:
                    self._cache_image(request.key, result.image)
                self.viewport().update()
        if not self._closing:
            self.timer.start()

    def _cache_image(self, key: tuple[str, int, int], image: QImage):
        old = self.cache.pop(key, None)
        if old is not None:
            self._cache_bytes -= old.sizeInBytes()
        self.cache[key] = image
        self._cache_bytes += image.sizeInBytes()
        # Evict old offscreen pages first. The render budget is small enough for
        # the normal two visible pages and both neighbours to stay resident.
        wanted_keys = {self._key(index) for index in self._wanted}
        for candidate in list(self.cache):
            if self._cache_bytes <= CACHE_LIMIT_BYTES:
                break
            if candidate not in wanted_keys:
                self._cache_bytes -= self.cache.pop(candidate).sizeInBytes()
        while self._cache_bytes > CACHE_LIMIT_BYTES and self.cache:
            _, removed = self.cache.popitem(last=False)
            self._cache_bytes -= removed.sizeInBytes()

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.fillRect(self.viewport().rect(), QColor("#e8eded"))
        if not self._pages:
            painter.setPen(QColor("#52656e"))
            painter.drawText(self.viewport().rect().adjusted(30, 30, -30, -30),
                             Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self._empty_message)
            return
        for index in self._visible_pages():
            rect = self._page_rect(index)
            painter.fillRect(rect.translated(2, 3), QColor(24, 48, 51, 22))
            painter.fillRect(rect, QColor("#ffffff"))
            image = self.cache.get(self._key(index))
            message = self._messages.get(index, "")
            if index in self._errors:
                message = "无法显示页面：" + self._errors[index]
            if not self._pages[index][0]:
                message = message or self._placeholder
            if image is not None and not message:
                painter.drawImage(rect, image)
            else:
                painter.setPen(QColor("#63757c"))
                text = message or "正在呈现页面…"
                # Keep a placeholder visible even when only the top or bottom
                # portion of an untranslated page is currently on screen.
                label_rect = rect.intersected(QRectF(self.viewport().rect()))
                inset = min(28.0, max(0.0, (label_rect.height() - 35) / 2))
                painter.drawText(label_rect.adjusted(28, inset, -28, -inset),
                                 Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, text)
            if self._eye_mode:
                painter.save()
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
                painter.fillRect(rect, QColor("#f5ecd5"))
                painter.restore()
            size = self._page_size(index)
            sx, sy = rect.width() / size[0], rect.height() / size[1]
            for item in self._annotations.get(index, []):
                bbox = item["bbox"]
                annotation = QRectF(rect.x() + bbox[0] * sx, rect.y() + bbox[1] * sy,
                                    (bbox[2] - bbox[0]) * sx, (bbox[3] - bbox[1]) * sy)
                if item["kind"] == "highlight":
                    painter.fillRect(annotation, QColor(255, 213, 59, 100))
                else:
                    painter.fillRect(annotation, QColor(255, 213, 59, 48))
                    note = QRectF(annotation.right() - 14, annotation.top(), 14, 16)
                    painter.setPen(QPen(QColor("#ac7815"), 1))
                    painter.setBrush(QColor("#ffe39a"))
                    painter.drawRoundedRect(note, 2, 2)
                    painter.drawLine(QPointF(note.left() + 3, note.top() + 5),
                                     QPointF(note.right() - 3, note.top() + 5))
                    painter.drawLine(QPointF(note.left() + 3, note.top() + 9),
                                     QPointF(note.right() - 5, note.top() + 9))
            if index == self._hit_page:
                painter.setPen(Qt.PenStyle.NoPen)
                for hit_index, hit in enumerate(self._hits):
                    color = QColor(247, 161, 45, 150) if hit_index == self._active_hit else QColor(255, 200, 70, 70)
                    painter.fillRect(QRectF(rect.x() + hit[0] * sx, rect.y() + hit[1] * sy,
                                            (hit[2] - hit[0]) * sx, (hit[3] - hit[1]) * sy), color)
            if index == self._selection_page and not self._selection.isNull():
                selection = QRectF(rect.x() + self._selection.x() * sx,
                                   rect.y() + self._selection.y() * sy,
                                   self._selection.width() * sx, self._selection.height() * sy)
                painter.fillRect(selection, QColor(31, 139, 126, 50))
                painter.setPen(QPen(QColor("#18877d"), 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(selection)
            painter.setPen(QColor("#92a1a5"))
            painter.drawText(QRectF(rect.left(), rect.bottom() + 1, rect.width(), _GAP - 1),
                             Qt.AlignmentFlag.AlignCenter, str(index + 1))

    def resizeEvent(self, event):
        anchor = self.scroll_position()
        super().resizeEvent(event)
        if hasattr(self, "_jobs") and not self._layout_busy:
            self._invalidate()
            self._layout(anchor)

    def scrollContentsBy(self, dx, dy):
        # Paint from document coordinates; QWidget.scroll would move stale page
        # pixels and invalidate only the exposed strip of a virtualized viewport.
        self.viewport().update()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta:
                self.zoom_requested.emit(1 if delta > 0 else -1)
            event.accept()
        else:
            super().wheelEvent(event)

    def set_hits(self, hits, active: int = 0):
        """Highlight PDF-view rectangles on the current logical page and reveal one."""
        self._hits = list(hits)
        self._active_hit = max(0, min(int(active), len(self._hits) - 1)) if self._hits else 0
        self._hit_page = self.page
        self.viewport().update()
        self.scroll_to_hit()

    def scroll_to_hit(self):
        if not self._hits or not 0 <= self._hit_page < len(self._pages):
            return
        index = self._hit_page
        hit = self._hits[self._active_hit]
        size = self._page_size(index)
        rect = self._page_rect(index)
        x = rect.x() + hit[0] * rect.width() / size[0]
        y = rect.y() + hit[1] * rect.height() / size[1]
        if y < 35 or y + (hit[3] - hit[1]) * rect.height() / size[1] > self.viewport().height() - 35:
            target_y = self._tops[index] + round(hit[1] * rect.height() / size[1]) - 80
            # Search at the top of a page must not reveal the preceding page's
            # tail: that would make current_page_changed report the wrong result.
            self.verticalScrollBar().setValue(max(self._tops[index], target_y))
        hit_width = (hit[2] - hit[0]) * rect.width() / size[0]
        right_edge = x + hit_width
        if hit_width <= self.viewport().width() - 50 and right_edge > self.viewport().width() - 25:
            delta = right_edge - self.viewport().width() + 25
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + math.ceil(delta))
        elif x < 25 or x > self.viewport().width() - 25:
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + round(x) - 40)

    def _clear_selection(self):
        self._selection_page = -1
        self._selection = QRectF()
        self._drag_start = None
        self._selected_text = ""

    def _pdf_point(self, index: int, point: QPointF) -> QPointF:
        rect = self._page_rect(index)
        size = self._page_size(index)
        return QPointF(min(size[0], max(0.0, (point.x() - rect.x()) * size[0] / rect.width())),
                       min(size[1], max(0.0, (point.y() - rect.y()) * size[1] / rect.height())))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self._clear_selection()
            for index in self._visible_pages():
                if self._page_rect(index).contains(event.position()) and self._pages[index][0]:
                    self._selection_page = index
                    self._drag_start = self._pdf_point(index, event.position())
                    self._selection = QRectF(self._drag_start, self._drag_start)
                    break
            self.viewport().update()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_start is not None:
            point = self._pdf_point(self._selection_page, event.position())
            self._selection = QRectF(self._drag_start, point).normalized()
            self.viewport().update()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._drag_start is None:
            super().mouseReleaseEvent(event)
            return
        self._selection = QRectF(self._drag_start,
                                 self._pdf_point(self._selection_page, event.position())).normalized()
        self._drag_start = None
        if self._selection.width() > 1 and self._selection.height() > 1:
            try:
                path, number = self._pages[self._selection_page]
                with fitz.open(path) as document:
                    page = document[number]
                    r = self._selection
                    clip = fitz.Rect(r.left(), r.top(), r.right(), r.bottom()) * page.derotation_matrix
                    self._selected_text = page.get_textbox(clip).strip()
                if self._selected_text:
                    r = self._selection
                    self.selection_changed.emit(self._selection_page,
                                                [(r.left(), r.top(), r.right(), r.bottom())],
                                                self._selected_text)
                    self.text_selected.emit(self._selected_text)
            except Exception:
                self._selected_text = ""
        self.viewport().update()
        event.accept()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        action = menu.addAction("复制所选文字  Ctrl+C")
        action.setEnabled(bool(self._selected_text))
        action.triggered.connect(self._copy_selection)
        menu.exec(event.globalPos())

    def _copy_selection(self):
        if self._selected_text:
            QApplication.clipboard().setText(self._selected_text)
            self.text_selected.emit("__copy__")

    def keyPressEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_C:
            self._copy_selection()
            event.accept()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self.timer.stop()
        self.token += 1
        for job in self._jobs.values():
            job.cancelled.set()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._closing = False
        self._layout(self.scroll_position())
        self.timer.start()
