"""A bounded, asynchronous PDF page canvas with text selection and search highlights."""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import math

import pymupdf as fitz
from PySide6.QtCore import QObject, QPoint, QRect, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QScrollArea, QSizePolicy, QWidget


class RenderSignals(QObject):
    ready = Signal(int, object, float)
    failed = Signal(int, str)


class RenderJob(QRunnable):
    def __init__(self, token: int, path: str, page: int, width: int, zoom: float):
        super().__init__()
        self.token, self.path, self.page, self.width, self.zoom = token, path, page, width, zoom
        self.signals = RenderSignals()

    def run(self):
        try:
            with fitz.open(self.path) as doc:
                page = doc[self.page]
                scale = min(4.0, max(0.3, self.width / page.rect.width * self.zoom),
                            6000 / max(page.rect.width, page.rect.height),
                            math.sqrt(16_000_000 / (page.rect.width * page.rect.height)))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
                image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
                self.signals.ready.emit(self.token, image, scale)
        except Exception as error:
            self.signals.failed.emit(self.token, str(error))


class PageCanvas(QWidget):
    selected = Signal(str)

    def __init__(self):
        super().__init__()
        self.pixmap = QPixmap()
        self.scale = 1.0
        self.path, self.page = "", 0
        self.hits: list = []
        self.active_hit = 0
        self.start: QPoint | None = None
        self.selection = QRect()
        self.message = ""
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.context_menu)

    def set_image(self, image: QImage, scale: float):
        self.pixmap = QPixmap.fromImage(image)
        self.scale = scale
        self.selection = QRect()
        self.message = ""
        self.setFixedSize(image.size())
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        if not self.pixmap.isNull():
            painter.drawPixmap(0, 0, self.pixmap)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 200, 70, 100))
        for index, hit in enumerate(self.hits):
            painter.setBrush(QColor(247, 161, 45, 150) if index == self.active_hit else QColor(255, 200, 70, 70))
            painter.drawRect(QRect(round(hit[0] * self.scale), round(hit[1] * self.scale),
                                   round((hit[2] - hit[0]) * self.scale), round((hit[3] - hit[1]) * self.scale)))
        if not self.selection.isNull():
            painter.fillRect(self.selection, QColor(31, 139, 126, 50))
            painter.setPen(QPen(QColor("#18877d"), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self.selection)
        if self.message:
            painter.fillRect(self.rect(), QColor(255, 255, 255, 210))
            painter.setPen(QColor("#52656e"))
            painter.drawText(self.rect().adjusted(30, 30, -30, -30), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.start = event.position().toPoint()
            self.selection = QRect(self.start, self.start)
            self.update()

    def mouseMoveEvent(self, event):
        if self.start is not None:
            self.selection = QRect(self.start, event.position().toPoint()).normalized()
            self.update()

    def mouseReleaseEvent(self, event):
        if self.start is None:
            return
        self.start = None
        if self.selection.width() > 3 and self.path:
            try:
                r = self.selection
                with fitz.open(self.path) as document:
                    page = document[self.page]
                    rect = fitz.Rect(r.left() / self.scale, r.top() / self.scale,
                                     r.right() / self.scale, r.bottom() / self.scale) * page.derotation_matrix
                    text = page.get_textbox(rect).strip()
                    if text:
                        self.selected.emit(text)
            except Exception:
                pass

    def context_menu(self, point):
        menu = QMenu(self)
        action = menu.addAction("复制所选文字  Ctrl+C")
        action.triggered.connect(lambda: self.selected.emit("__copy__"))
        menu.exec(self.mapToGlobal(point))


class PdfPane(QScrollArea):
    navigate = Signal(int)
    zoom_requested = Signal(int)
    text_selected = Signal(str)

    def __init__(self):
        super().__init__()
        self.canvas = PageCanvas()
        self.setWidget(self.canvas)
        self.setWidgetResizable(False)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setStyleSheet("QScrollArea {background:#e8eded; border:0;} QScrollArea > QWidget > QWidget {background:#e8eded;}")
        self.path, self.page, self.zoom, self.token = "", 0, 1.0, 0
        self.canvas.setFixedSize(500, 650)
        self.canvas.message = "打开一篇论文，开始专注阅读"
        self.canvas.selected.connect(self.text_selected)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.render)
        self.cache = OrderedDict()
        self._hits = []
        self._active_hit = 0

    def show_page(self, path: str, page: int, message: str = "", reset_scroll: bool = True):
        changed = self.path != path or self.page != page
        self.path, self.page = path, page
        self.canvas.path, self.canvas.page = path, page
        self.canvas.hits = []
        self._hits = []
        if changed:
            self.canvas.pixmap = QPixmap()
        self.canvas.message = message
        if reset_scroll:
            self.verticalScrollBar().setValue(0)
        self.token += 1
        self.pool.clear()
        if path and not message:
            # Invalidate in-flight callbacks before scheduling; an old image must never
            # be cached under a new zoom/viewport key during the debounce interval.
            self.timer.start()
        self.canvas.update()

    def render(self):
        if not self.path:
            return
        self.token += 1
        token = self.token
        width = max(200, self.viewport().width() - 36)
        key = (self.path, self.page, width, self.zoom)
        if key in self.cache:
            self.apply_image(token, *self.cache[key])
            return
        self.pool.clear()
        task = RenderJob(token, self.path, self.page, width, self.zoom)
        task.signals.ready.connect(self.apply_image)
        task.signals.failed.connect(self.render_error)
        self.pool.start(task)

    def apply_image(self, token: int, image: QImage, scale: float):
        if token != self.token:
            return
        key = (self.path, self.page, max(200, self.viewport().width() - 36), self.zoom)
        self.cache[key] = (image, scale)
        self.cache.move_to_end(key)
        # Limit by bytes rather than page count (large pages cannot consume unbounded RAM).
        while sum(im.sizeInBytes() for im, _ in self.cache.values()) > 48 * 1024 * 1024 and len(self.cache) > 1:
            self.cache.popitem(last=False)
        self.canvas.set_image(image, scale)
        self.canvas.hits = self._hits
        self.canvas.active_hit = self._active_hit
        if self._hits:
            QTimer.singleShot(0, self.scroll_to_hit)

    def render_error(self, token: int, text: str):
        if token == self.token:
            self.canvas.message = "无法显示页面：" + text
            self.canvas.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.path and not self.canvas.message:
            self.token += 1
            self.timer.start()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom_requested.emit(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
        else:
            super().wheelEvent(event)

    def set_zoom(self, zoom: float):
        self.zoom = zoom
        self.token += 1
        if self.path:
            self.timer.start()

    def set_hits(self, hits, active: int = 0):
        self._hits, self._active_hit = hits, active
        self.canvas.hits, self.canvas.active_hit = hits, active
        self.canvas.update()
        self.scroll_to_hit()

    def scroll_to_hit(self):
        if self._hits:
            hit = self._hits[min(self._active_hit, len(self._hits) - 1)]
            self.ensureVisible(round(hit[0] * self.canvas.scale), round(hit[1] * self.canvas.scale), 30, 100)
