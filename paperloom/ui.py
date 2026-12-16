"""Native desktop reader and translation workspace."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sys
import threading

import pymupdf as fitz
from PySide6.QtCore import QThread, QTimer, Qt
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QInputDialog, QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QSpinBox, QSplitter,
    QStackedWidget, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import __version__
from .models import Settings
from .continuous_reader import ContinuousPdfPane as PdfPane
from .storage import app_root, load_settings, parse_pages, save_settings
from .workers import ExportWorker, OpenWorker, ServiceWorker, TranslationWorker


STYLE = """
QWidget {font-family:'Segoe UI','Microsoft YaHei UI'; font-size:13px; color:#243c43;}
QMainWindow, QDialog {background:#f5f7f6;}
QFrame#header {background:#fcfdfc; border-bottom:1px solid #dce5e2;}
QFrame#sidebar {background:#f9fbfa; border-right:1px solid #dce5e2;}
QLabel#brand {font-size:21px; font-weight:700; color:#126d64;}
QLabel#eyebrow {color:#718780; font-size:11px; font-weight:600;}
QLabel#title {font-size:25px; font-weight:700; color:#173d37;}
QLabel#muted {color:#748781;}
QPushButton, QToolButton {border:1px solid #d8e2df; border-radius:7px; background:#ffffff; padding:7px 12px;}
QPushButton:hover, QToolButton:hover {background:#edf4f1; border-color:#aacfc3;}
QPushButton:disabled {color:#a2aeaa; background:#f1f4f2; border-color:#e3e8e5;}
QPushButton#primary {background:#147d6e; color:white; border:1px solid #147d6e; font-weight:600;}
QPushButton#primary:hover {background:#106858;}
QPushButton#primary:disabled {background:#9abcb1; border-color:#9abcb1;}
QPushButton:checked, QToolButton:checked {background:#dceee6; border-color:#97c8b5; color:#116556;}
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit {background:white; border:1px solid #d7e2dc; border-radius:6px; padding:6px; selection-background-color:#2b9380;}
QLineEdit:focus, QPlainTextEdit:focus {border-color:#2b9380;}
QListWidget, QTreeWidget {background:transparent; border:0; outline:0;}
QListWidget::item, QTreeWidget::item {padding:9px 7px; border-radius:5px;}
QListWidget::item:selected, QTreeWidget::item:selected {background:#dfeee6; color:#145d4c;}
QProgressBar {background:#e6eee9; border:0; border-radius:4px; height:7px; text-align:center;}
QProgressBar::chunk {background:#27927e; border-radius:4px;}
QScrollBar:vertical {background:transparent; width:9px; margin:0;}
QScrollBar::handle:vertical {background:#bbcfc5; border-radius:4px; min-height:30px;}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height:0;}
QSplitter::handle {background:#d4dfd9; width:3px;}
QToolTip {background:#173d37; color:white; border:0; padding:6px;}
"""


def label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    result = QLabel(text)
    if name:
        result.setObjectName(name)
    result.setWordWrap(wrap)
    return result


def button(text: str, slot=None, primary: bool = False) -> QPushButton:
    result = QPushButton(text)
    if primary:
        result.setObjectName("primary")
    if slot:
        result.clicked.connect(slot)
    return result


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, remember: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("模型与翻译设置")
        self.setMinimumWidth(580)
        self.original = settings
        self.service_thread = None
        self.service_worker = None
        self.service_action = ""
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.addWidget(label("连接你的翻译模型", "title"))
        layout.addWidget(label("阅读和 OCR 在本机完成。翻译时会发送整篇论文文本用于语境分析；启用视觉时还发送选定页面图像。服务可能计费。", "muted", True))
        form = QFormLayout()
        form.setSpacing(12)
        self.protocol = QComboBox()
        self.protocol.addItem("OpenAI 兼容 · Chat Completions", "openai")
        self.protocol.addItem("Anthropic · Messages", "anthropic")
        self.protocol.setCurrentIndex(0 if settings.protocol == "openai" else 1)
        self.url = QLineEdit(settings.base_url)
        self.url.setPlaceholderText("https://your-provider.example/v1")
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.model.setCurrentText(settings.model)
        self.model.lineEdit().setPlaceholderText("刷新后选择模型，或手动填写 ID")
        model_row = QWidget()
        model_layout = QHBoxLayout(model_row)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.addWidget(self.model, 1)
        self.refresh_models = button("刷新模型", lambda: self.service_request("models"))
        model_layout.addWidget(self.refresh_models)
        self.key = QLineEdit(settings.api_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("API Key（不会写入日志或论文）")
        self.remember = QCheckBox("使用 Windows 账户加密保存密钥")
        self.remember.setChecked(remember)
        self.source_language = QComboBox()
        self.source_language.setEditable(True)
        self.source_language.addItems(["自动识别", "English", "简体中文", "繁體中文", "日本語", "한국어", "Deutsch", "Français", "Español", "Русский", "العربية"])
        self.source_language.setCurrentText(settings.source_language)
        self.language = QComboBox()
        self.language.setEditable(True)
        self.language.addItems(["简体中文", "繁體中文", "English", "日本語", "한국어", "Deutsch", "Français", "Español", "Русский", "العربية"])
        self.language.setCurrentText(settings.target_language)
        self.timeout = QSpinBox()
        self.timeout.setRange(10, 600)
        self.timeout.setSuffix(" 秒")
        self.timeout.setValue(settings.timeout)
        self.parallel = QSpinBox()
        self.parallel.setRange(1, 4)
        self.parallel.setValue(settings.parallel_pages)
        self.parallel.setSuffix(" 页")
        self.parallel.setToolTip("默认两页并发；服务限流时设为一页。不会改变已完成缓存。")
        self.ocr = QCheckBox("识别图内文字与扫描页（按需执行本地 OCR）")
        self.ocr.setChecked(settings.ocr_enabled)
        self.vision = QCheckBox("图内/OCR 疑难区域由视觉模型补译（不重复分析普通正文页）")
        self.vision.setChecked(settings.vision_enabled)
        self.glossary = QPlainTextEdit(settings.glossary)
        self.glossary.setPlaceholderText("可选，例如：attention → 注意力；token → 词元")
        self.glossary.setMaximumHeight(85)
        self.test_button = button("测试连接", lambda: self.service_request("test"))
        self.service_status = label("刷新获取当前 Key 可用的模型；连接测试会产生少量模型请求费用，不发送论文。", "muted", True)
        connection_row = QWidget()
        connection_layout = QHBoxLayout(connection_row)
        connection_layout.setContentsMargins(0, 0, 0, 0)
        connection_layout.addWidget(self.test_button)
        connection_layout.addWidget(self.service_status, 1)
        for title, widget in [("接口协议", self.protocol), ("服务地址", self.url), ("模型名称", model_row),
                              ("API Key", self.key), ("连接状态", connection_row), ("", self.remember), ("原文语言", self.source_language), ("目标语言", self.language),
                              ("请求超时", self.timeout), ("并发处理", self.parallel), ("图内文字", self.ocr), ("智能处理", self.vision), ("术语偏好", self.glossary)]:
            form.addRow(title, widget)
        layout.addLayout(form)
        layout.addWidget(label("OpenAI 兼容地址通常以 /v1 结尾；Anthropic 可填服务根地址。仅本机服务允许 HTTP。官方 Anthropic 接口启用服务端拒绝回退；第三方网关不强制使用。", "muted", True))
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        actions.button(QDialogButtonBox.StandardButton.Save).setText("保存设置")
        actions.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        actions.accepted.connect(self.accept)
        actions.rejected.connect(self.reject)
        self.actions = actions
        layout.addWidget(actions)
        self.protocol.currentIndexChanged.connect(self.protocol_changed)

    def protocol_changed(self):
        if self.url.text() in ("https://api.openai.com/v1", "https://api.anthropic.com"):
            self.url.setText("https://api.anthropic.com" if self.protocol.currentData() == "anthropic" else "https://api.openai.com/v1")
        if not self.model.currentText():
            if self.protocol.currentData() == "anthropic":
                self.model.setCurrentText("claude-opus-5-5")

    def values(self) -> Settings:
        return Settings(protocol=self.protocol.currentData(), base_url=self.url.text().strip(),
                        model=self.model.currentText().strip(), api_key=self.key.text().strip(),
                        target_language=self.language.currentText().strip(), source_language=self.source_language.currentText().strip(),
                        eye_mode=self.original.eye_mode, ocr_enabled=self.ocr.isChecked(),
                        vision_enabled=self.vision.isChecked(), parallel_pages=self.parallel.value(), timeout=self.timeout.value(), glossary=self.glossary.toPlainText().strip())

    def service_request(self, action: str):
        if self.service_thread is not None:
            return
        settings = self.values()
        try:
            replace(settings, model=settings.model or "discovery").validate()
            if action == "test":
                settings.validate()
        except ValueError as error:
            self.service_status.setText(str(error))
            return
        self.service_action = action
        self.service_status.setText("正在获取可选模型…" if action == "models" else "正在实际调用模型测试…（不发送论文）")
        self.service_thread = QThread(self)
        self.service_worker = ServiceWorker(settings, action)
        self.service_worker.moveToThread(self.service_thread)
        self.service_thread.started.connect(self.service_worker.run)
        self.service_worker.ready.connect(self.service_ready)
        self.service_worker.failed.connect(self.service_failed)
        for signal in (self.service_worker.ready, self.service_worker.failed):
            signal.connect(self.service_thread.quit)
            signal.connect(self.service_worker.deleteLater)
        self.service_thread.finished.connect(self.service_finished)
        self.service_thread.finished.connect(self.service_thread.deleteLater)
        for widget in (self.protocol, self.url, self.key, self.model, self.refresh_models, self.test_button, self.vision, self.timeout):
            widget.setEnabled(False)
        self.actions.setEnabled(False)
        self.service_thread.start()

    def service_ready(self, value):
        if self.service_action == "models":
            current = self.model.currentText()
            self.model.clear()
            self.model.addItems(value)
            if current:
                self.model.setCurrentText(current)
            self.service_status.setText(f"已更新 {len(value)} 个模型。请选择一个，再测试连接。")
        else:
            self.service_status.setText(value)

    def service_failed(self, text):
        self.service_status.setText(text)

    def service_finished(self):
        self.service_thread, self.service_worker = None, None
        for widget in (self.protocol, self.url, self.key, self.model, self.refresh_models, self.test_button, self.vision, self.timeout):
            widget.setEnabled(True)
        self.actions.setEnabled(True)

    def reject(self):
        if self.service_thread is not None:
            self.service_status.setText("请求仍在进行中，请等待本次请求结束后关闭（最多约请求超时）。")
            return
        super().reject()

    def closeEvent(self, event):
        if self.service_thread is not None:
            event.ignore()
        else:
            event.accept()

    def accept(self):
        settings = self.values()
        try:
            settings.validate()
            save_settings(settings, self.remember.isChecked())
        except Exception as error:
            QMessageBox.warning(self, "设置未保存", str(error))
            return
        self.settings = settings
        super().accept()


class MainWindow(QMainWindow):
    def __init__(self, initial: str = "", workspace=None):
        super().__init__()
        self.workspace = workspace
        if workspace is not None:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.setWindowTitle("PaperLoom · 译览")
        self.resize(1440, 940)
        self.setMinimumSize(1040, 700)
        assets = Path(getattr(sys, "_MEIPASS", app_root())) / "assets" / "icon.ico"
        if assets.exists():
            self.setWindowIcon(QIcon(str(assets)))
        self.settings, self.remember_key, warning = load_settings()
        self.path = ""
        self.count, self.current, self.zoom = 0, 0, 1.0
        self.results, self.translated = {}, {}
        self.thread, self.worker = None, None
        self.cancel = threading.Event()
        self._syncing = False
        self._navigating = False
        self._right_document_key = None
        self.selected_text = ""
        self.selection_page, self.selection_boxes = -1, []
        self.note_store = None
        self._recent = []
        self.search_page = -1
        self.search_query = ""
        self.search_hits = []
        self.search_hit = -1
        self.setAcceptDrops(True)
        self.build_ui()
        self.bind_keys()
        self.usage_timer = QTimer(self)
        self.usage_timer.setInterval(2000)
        self.usage_timer.timeout.connect(self.update_usage)
        self.usage_timer.start()
        self.update_usage()
        self.refresh_recent()
        self.apply_eye_mode()
        self.header.setVisible(workspace is None)
        self.setMinimumSize(540 if workspace is not None else 1040, 520 if workspace is not None else 700)
        if workspace is not None:
            self.usage_timer.stop()
        if warning:
            self.status.setText(warning)
        if initial:
            QTimer.singleShot(0, lambda: self.open_pdf(initial))

    def build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = QFrame()
        self.header = header
        header.setObjectName("header")
        row = QHBoxLayout(header)
        row.setContentsMargins(22, 14, 22, 14)
        row.addWidget(label("▥  PaperLoom", "brand"))
        row.addWidget(label("译 览  /  专 注 读 懂", "eyebrow"))
        row.addStretch()
        self.filename = label("本地优先的论文阅读空间", "muted")
        self.filename.setMaximumWidth(300)
        row.addWidget(self.filename)
        self.panel_button = button("☰ 工具", self.toggle_panel)
        row.addWidget(self.panel_button)
        self.eye_button = button("护眼", self.toggle_eye)
        self.eye_button.setCheckable(True)
        self.eye_button.setChecked(self.settings.eye_mode)
        row.addWidget(self.eye_button)
        self.open_button = button("打开 PDF", self.choose_pdf)
        row.addWidget(self.open_button)
        row.addWidget(button("首页", self.show_home))
        self.settings_button = button("模型设置", self.configure)
        row.addWidget(self.settings_button)
        row.addWidget(button("用量与费用", self.show_usage))
        self.usage_summary = label("Token 0 · 费用待计价", "muted")
        row.addWidget(self.usage_summary)
        outer.addWidget(header)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        self.sidebar = sidebar
        sidebar.setFixedWidth(260)
        sidebar.setVisible(False)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(14, 20, 14, 16)
        side.setSpacing(12)
        side.addWidget(label("文 档 导 航", "eyebrow"))
        self.nav_mode = QComboBox()
        self.nav_mode.addItems(["页面", "论文目录"])
        side.addWidget(self.nav_mode)
        self.nav_stack = QStackedWidget()
        self.pages = QListWidget()
        self.pages.currentRowChanged.connect(self.go_page)
        self.toc = QTreeWidget()
        self.toc.setHeaderHidden(True)
        self.toc.itemClicked.connect(lambda item, column: self.go_page(item.data(0, Qt.ItemDataRole.UserRole)))
        self.nav_stack.addWidget(self.pages)
        self.nav_stack.addWidget(self.toc)
        self.nav_mode.currentIndexChanged.connect(self.nav_stack.setCurrentIndex)
        side.addWidget(self.nav_stack, 1)
        side.addWidget(label("翻 译 任 务", "eyebrow"))
        self.range = QLineEdit()
        self.range.setPlaceholderText("全部页面，或 1-3,5")
        self.range.setToolTip("留空翻译全文；页码从 1 开始")
        side.addWidget(self.range)
        self.force_translation = QCheckBox("重新翻译（忽略已有缓存）")
        self.force_translation.setToolTip("更换提示或希望重试已完成/自动降级页面时启用；会重新产生模型费用。")
        side.addWidget(self.force_translation)
        self.translate_button = button("开始翻译", self.start_translation, True)
        self.translate_button.setEnabled(False)
        side.addWidget(self.translate_button)
        self.stop_button = button("停止任务", self.stop_task)
        self.stop_button.setEnabled(False)
        side.addWidget(self.stop_button)
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.setFormat("%p%")
        self.progress.setMinimumHeight(18)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        side.addWidget(self.progress)
        self.task_note = label("配置模型后即可开始\n未翻译的页面不会显示成译文", "muted", True)
        side.addWidget(self.task_note)
        self.export_button = button("导出译文 PDF", self.export)
        self.export_button.setEnabled(False)
        side.addWidget(self.export_button)
        side.addWidget(label("标 记 与 笔 记", "eyebrow"))
        note_actions = QHBoxLayout()
        note_actions.addWidget(button("高亮选区", lambda: self.add_note("highlight")))
        note_actions.addWidget(button("添加笔记", lambda: self.add_note("note")))
        side.addLayout(note_actions)
        self.notes_list = QListWidget()
        self.notes_list.setMaximumHeight(135)
        self.notes_list.itemClicked.connect(self.jump_note)
        self.notes_list.itemDoubleClicked.connect(self.edit_note)
        side.addWidget(self.notes_list)
        note_actions2 = QHBoxLayout()
        note_actions2.addWidget(button("删除所选", self.delete_note))
        note_actions2.addWidget(button("导出批注PDF", self.export_notes))
        side.addLayout(note_actions2)
        side.addWidget(label(f"PaperLoom {__version__}  ·  Windows", "eyebrow"))
        body.addWidget(sidebar)
        work = QVBoxLayout()
        work.setContentsMargins(0, 0, 0, 0)
        work.setSpacing(0)
        tools = QHBoxLayout()
        tools.setContentsMargins(18, 12, 18, 12)
        self.mode_buttons = []
        for i, name in enumerate(["对照阅读", "仅原文", "仅译文"]):
            b = button(name, lambda checked=False, mode=i: self.set_mode(mode))
            b.setCheckable(True)
            self.mode_buttons.append(b)
            tools.addWidget(b)
        self.mode_buttons[0].setChecked(True)
        tools.addStretch()
        tools.addWidget(button("−", lambda: self.change_zoom(-1)))
        self.zoom_label = label("适合宽度")
        tools.addWidget(self.zoom_label)
        tools.addWidget(button("＋", lambda: self.change_zoom(1)))
        tools.addWidget(button("适宽", lambda: self.change_zoom(0)))
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索原文 / Enter 下一处")
        self.search.setMaximumWidth(225)
        self.search.returnPressed.connect(self.find_next)
        tools.addWidget(self.search)
        work.addLayout(tools)
        captions = QHBoxLayout()
        captions.setContentsMargins(22, 4, 22, 9)
        self.original_caption = label("ORIGINAL  /  原文", "eyebrow")
        self.translation_caption = label("TRANSLATION  /  译文", "eyebrow")
        captions.addWidget(self.original_caption, 1)
        captions.addWidget(self.translation_caption, 1)
        self.continuation = QComboBox()
        self.continuation.setMinimumWidth(145)
        self.continuation.setVisible(False)
        self.continuation.currentIndexChanged.connect(self.show_continuation)
        captions.addWidget(self.continuation)
        work.addLayout(captions)
        self.reader_stack = QStackedWidget()
        welcome = QWidget()
        welcome_layout = QVBoxLayout(welcome)
        welcome_layout.setContentsMargins(65, 65, 65, 65)
        welcome_layout.addStretch()
        welcome_layout.addWidget(label("READ BEYOND LANGUAGE", "eyebrow"))
        welcome_layout.addSpacing(20)
        welcome_layout.addWidget(label("让好论文，不止于读懂。", "title"))
        welcome_layout.addWidget(label("原文与译文并肩阅读。\n保留公式与图表，在熟悉的版面中理解新的知识。", "muted", True))
        welcome_layout.addSpacing(20)
        start = button("打开论文  →", self.choose_pdf, True)
        start.setMaximumWidth(180)
        welcome_layout.addWidget(start)
        welcome_layout.addSpacing(18)
        welcome_layout.addWidget(label("最近打开", "eyebrow"))
        self.recent_list = QListWidget()
        self.recent_list.setMaximumHeight(235)
        self.recent_list.itemClicked.connect(self.open_recent)
        welcome_layout.addWidget(self.recent_list)
        welcome_layout.addSpacing(25)
        welcome_layout.addWidget(label("也可以把 PDF 文件拖到这里\n\nCtrl+O 打开   ·   Ctrl+F 搜索   ·   ← → 翻页   ·   Ctrl+滚轮缩放", "muted", True))
        welcome_layout.addStretch()
        self.reader_stack.addWidget(welcome)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.left = PdfPane()
        self.right = PdfPane()
        self.splitter.addWidget(self.left)
        self.splitter.addWidget(self.right)
        self.splitter.setSizes([600, 600])
        for pane in (self.left, self.right):
            pane.zoom_requested.connect(self.change_zoom)
            pane.text_selected.connect(self.on_selection)
        self.left.selection_changed.connect(self.on_note_selection)
        self.left.current_page_changed.connect(lambda index: self.scrolled_page(self.left, index))
        self.right.current_page_changed.connect(lambda index: self.scrolled_page(self.right, index))
        self.left.verticalScrollBar().valueChanged.connect(lambda value: self.sync_scroll(self.left, self.right, value))
        self.right.verticalScrollBar().valueChanged.connect(lambda value: self.sync_scroll(self.right, self.left, value))
        self.reader_stack.addWidget(self.splitter)
        work.addWidget(self.reader_stack, 1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(18, 10, 18, 10)
        bottom.addWidget(button("← 上一页", lambda: self.go_page(self.current - 1)))
        self.page_number = QSpinBox()
        self.page_number.setMinimum(1)
        self.page_number.setMaximum(1)
        self.page_number.valueChanged.connect(lambda value: self.go_page(value - 1))
        bottom.addWidget(self.page_number)
        self.page_total = label("/ 0 页", "muted")
        bottom.addWidget(self.page_total)
        bottom.addWidget(button("下一页 →", lambda: self.go_page(self.current + 1)))
        bottom.addStretch()
        self.page_state = label("等待打开论文", "muted")
        bottom.addWidget(self.page_state)
        bottom.addWidget(button("查看本页处理详情", self.details))
        work.addLayout(bottom)
        body.addLayout(work, 1)
        outer.addLayout(body, 1)
        self.status = label("就绪 · 阅读无需网络；只有主动翻译时才会连接模型服务", "muted")
        self.status.setContentsMargins(18, 7, 18, 9)
        outer.addWidget(self.status)

    def bind_keys(self):
        if self.workspace is not None:
            return  # The host routes shortcuts only to the active document.
        bindings = [("Ctrl+O", self.choose_pdf), ("Ctrl+F", lambda: self.search.setFocus()),
                    ("Ctrl+C", self.copy_selection), ("Right", lambda: self.go_page(self.current + 1)),
                    ("Left", lambda: self.go_page(self.current - 1)), ("Ctrl+0", lambda: self.change_zoom(0)),
                    ("Ctrl+E", self.export)]
        for key, fn in bindings:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(fn)

    def busy(self) -> bool:
        return self.thread is not None

    def set_busy(self, value: bool):
        for b in (self.open_button, self.settings_button):
            b.setEnabled(not value)
        self.translate_button.setEnabled(bool(self.path) and not value)
        self.export_button.setEnabled(bool(self.translated) and not value)
        self.stop_button.setEnabled(value)
        self.range.setEnabled(not value)

    def launch(self, worker, on_ready=None):
        self.thread = QThread(self)
        self.worker = worker
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        if on_ready is not None:
            worker.ready.connect(on_ready)
            worker.ready.connect(self.thread.quit)
            worker.ready.connect(worker.deleteLater)
        else:
            worker.finished.connect(self.task_finished)
            worker.finished.connect(self.thread.quit)
            worker.finished.connect(worker.deleteLater)
        worker.failed.connect(self.task_failed)
        worker.failed.connect(self.thread.quit)
        worker.failed.connect(worker.deleteLater)
        self.thread.finished.connect(self.thread_finished)
        self.thread.finished.connect(self.thread.deleteLater)
        self.set_busy(True)
        self.thread.start()

    def thread_finished(self):
        self.worker, self.thread = None, None
        self.set_busy(False)

    def task_finished(self, text):
        self.status.setText(text)
        self.task_note.setText(text)
        self.refresh_page()

    def task_failed(self, text):
        self.status.setText("任务未完成：" + text)
        self.task_note.setText(text)

    def choose_pdf(self):
        if self.workspace is not None:
            self.workspace.choose_pdfs()
            return
        if self.busy():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "打开论文", "", "PDF 文档 (*.pdf)")
        if paths:
            self.open_pdf(paths[0])

    def open_pdf(self, path: str):
        if self.workspace is not None:
            self.workspace.open_pdf(path)
            return
        self.load_document(path)

    def load_document(self, path: str):
        """Load into this session; only the document host chooses replacement."""
        if self.busy():
            return
        self.status.setText("正在打开论文并检查译文缓存…")
        self.launch(OpenWorker(str(Path(path).resolve()), self.settings), self.document_ready)

    def document_ready(self, value):
        self.path, self.count, self.current = value["path"], value["count"], 0
        self.results, self.translated = {}, {}
        for i, (result, path) in value["results"].items():
            self.results[i], self.translated[i] = result, Path(path)
        self.filename.setText(Path(self.path).name)
        self.filename.setToolTip(self.path)
        self.setWindowTitle(f"{Path(self.path).stem} — PaperLoom · 译览")
        self.pages.blockSignals(True)
        self.pages.clear()
        for i in range(self.count):
            self.pages.addItem(f"{i+1:03d}    {'已翻译' if i in self.translated else '原文'}")
        self.pages.blockSignals(False)
        self.toc.clear()
        parents = {}
        for level, title, page in value["toc"]:
            item = QTreeWidgetItem([title])
            item.setData(0, Qt.ItemDataRole.UserRole, max(0, page - 1))
            if level > 1 and level - 1 in parents:
                parents[level - 1].addChild(item)
            else:
                self.toc.addTopLevelItem(item)
            parents[level] = item
        if not value["toc"]:
            self.toc.addTopLevelItem(QTreeWidgetItem(["这篇论文没有内置目录"]))
        self.left.set_document([(self.path, i) for i in range(self.count)])
        self.right.set_document([(str(self.translated[i]), 0) if i in self.translated else ("", 0) for i in range(self.count)])
        self.right.set_placeholder("本页尚未翻译\n\n展开“工具”即可开始翻译。")
        self._right_document_key = ("main", self.path)
        self._navigating = False
        from .library import record_recent
        from .notes import NoteStore
        record_recent(self.path, value.get("title") or Path(self.path).stem)
        try:
            self.note_store = NoteStore(value["digest"])
            self.refresh_notes()
        except Exception as error:
            self.note_store = None
            self.status.setText("笔记暂不可用：" + str(error))
        self.refresh_recent()
        self.page_number.setMaximum(self.count)
        self.page_total.setText(f"/ {self.count} 页")
        self.reader_stack.setCurrentIndex(1)
        self.task_note.setText("已恢复本地译文，可继续翻译。" if self.translated else "配置模型后即可开始翻译。")
        self.progress.setValue(0)
        self.go_page(0)
        self.set_mode(1)
        self.search_query, self.search_hits, self.search_hit, self.search_page = "", [], -1, -1
        self.status.setText(f"已打开 {self.count} 页 · 恢复 {len(self.translated)} 页本地译文")

    def go_page(self, index):
        if not self.path or index is None or not 0 <= index < self.count:
            return
        self._navigating = True
        try:
            self.current = index
            self.page_number.blockSignals(True)
            self.page_number.setValue(index + 1)
            self.page_number.blockSignals(False)
            self.pages.blockSignals(True)
            self.pages.setCurrentRow(index)
            self.pages.blockSignals(False)
            self.refresh_page()
            self.left.set_scroll_position(index, 0)
            if self._right_document_key and self._right_document_key[0] == "main":
                self.right.set_scroll_position(index, 0)
        finally:
            self._navigating = False

    def scrolled_page(self, pane, index):
        if self._navigating or self._syncing or not self.path or not 0 <= index < self.count:
            return
        if pane is self.right and self._right_document_key and self._right_document_key[0] != "main":
            return
        if self.current == index:
            return
        self.current = index
        self.page_number.blockSignals(True)
        self.page_number.setValue(index + 1)
        self.page_number.blockSignals(False)
        self.pages.blockSignals(True)
        self.pages.setCurrentRow(index)
        self.pages.blockSignals(False)
        self.refresh_page()

    def refresh_page(self):
        if not self.path:
            return
        if self._right_document_key != ("main", self.path):
            self.right.set_document([(str(self.translated[i]), 0) if i in self.translated else ("", 0) for i in range(self.count)])
            self._right_document_key = ("main", self.path)
        result = self.results.get(self.current)
        self.continuation.blockSignals(True)
        self.continuation.clear()
        if self.current in self.translated:
            path = str(self.translated[self.current])
            with fitz.open(path) as document:
                parts = len(document)
            self.continuation.addItem("译文原页", 0)
            for part in range(1, parts):
                self.continuation.addItem(f"补充译文 {part}", part)
            self.continuation.setVisible(parts > 1)
            self.right.set_page_source(self.current, path, 0)
            note = (f"译文已生成 · {len(result.overflow)} 处见补充译文" if result and result.overflow
                    else "译文已生成 · 图文结果请核对" if result and result.warnings else "译文已生成")
        else:
            self.continuation.setVisible(False)
            note = "本页待翻译" if not result else "本页未完成 · 可重试"
            if self._navigating:
                self.right.show_page("", self.current, reset_scroll=False)
            if result and result.error:
                self.status.setText("本页待重试：" + result.error)
        self.continuation.blockSignals(False)
        self.page_state.setText(note)
        self.export_button.setEnabled(bool(self.translated) and not self.busy())

    def show_continuation(self, index):
        if self.current not in self.translated or index < 0:
            return
        if index == 0:
            self._right_document_key = None
            self.refresh_page()
            self.right.set_scroll_position(self.current, 0)
            return
        path = str(self.translated[self.current])
        self._right_document_key = ("appendix", self.current)
        with fitz.open(path) as doc:
            self.right.set_document([(path, i) for i in range(1, len(doc))])
        self.right.set_scroll_position(index - 1, 0)

    def set_mode(self, mode):
        for i, b in enumerate(self.mode_buttons):
            b.setChecked(i == mode)
        self.left.setVisible(mode != 2)
        self.right.setVisible(mode != 1)
        self.original_caption.setVisible(mode != 2)
        self.translation_caption.setVisible(mode != 1)

    def change_zoom(self, delta):
        self.zoom = 1.0 if delta == 0 else min(3.0, max(0.5, round(self.zoom + 0.15 * delta, 2)))
        self.zoom_label.setText("适合宽度" if self.zoom == 1 else f"{self.zoom:.0%}")
        self.left.set_zoom(self.zoom)
        self.right.set_zoom(self.zoom)

    def sync_scroll(self, source, target, value):
        if self._syncing or self._navigating or (self._right_document_key and self._right_document_key[0] != "main"):
            return
        self._syncing = True
        try:
            page, fraction = source.scroll_position()
            target.set_scroll_position(page, fraction)
        finally:
            self._syncing = False

    def toggle_panel(self):
        self.sidebar.setVisible(not self.sidebar.isVisible())

    def show_home(self):
        if self.workspace is not None:
            self.workspace.show_home()
            return
        self.refresh_recent()
        self.reader_stack.setCurrentIndex(0)

    def refresh_recent(self):
        from .library import recent_documents
        try:
            self._recent = recent_documents()
        except Exception:
            self._recent = []
        self.recent_list.clear()
        for record in self._recent:
            item = QListWidgetItem(("" if record.get("exists", True) else "[文件已移动] ") + record.get("title", Path(record["path"]).stem))
            item.setData(Qt.ItemDataRole.UserRole, record["path"])
            item.setToolTip(record["path"])
            self.recent_list.addItem(item)
        if not self._recent:
            item = QListWidgetItem("尚无打开记录，点击上方打开论文。")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.recent_list.addItem(item)

    def open_recent(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            if not Path(path).is_file():
                self.status.setText("历史记录中的文件已移动或删除，请重新选择 PDF。")
                return
            self.open_pdf(path)

    def toggle_eye(self):
        self.settings.eye_mode = self.eye_button.isChecked()
        self.apply_eye_mode()
        try:
            save_settings(self.settings, self.remember_key)
        except Exception:
            self.status.setText("护眼模式已切换，本机偏好暂未保存。")

    def apply_eye_mode(self):
        enabled = self.settings.eye_mode
        self.left.set_eye_mode(enabled)
        self.right.set_eye_mode(enabled)
        eye = "QMainWindow,QDialog,QWidget#central{background:#e9e5d5;} QFrame#header,QFrame#sidebar{background:#e4e3d4;}" if enabled else ""
        self.setStyleSheet(eye)

    def on_note_selection(self, page, boxes, text):
        self.selection_page, self.selection_boxes = page, boxes
        self.selected_text = text
        self.status.setText("已选择原文区域 · 展开工具可高亮或添加笔记")

    def refresh_notes(self):
        self.notes_list.clear()
        if not self.note_store:
            return
        records = self.note_store.list()
        for page in range(self.count):
            self.left.set_annotations(page, [item for item in records if item["page"] == page])
        for record in records:
            text = record.get("text") or record.get("quote") or "高亮标记"
            item = QListWidgetItem(f"第 {record['page']+1} 页 · {text[:60]}")
            item.setData(Qt.ItemDataRole.UserRole, record)
            item.setToolTip(text)
            self.notes_list.addItem(item)

    def add_note(self, kind):
        if not self.note_store or self.selection_page < 0 or not self.selection_boxes:
            self.status.setText("先在原文页面拖选文字或区域，再添加高亮/笔记。")
            return
        text = ""
        if kind == "note":
            text, ok = QInputDialog.getMultiLineText(self, "添加笔记", "笔记会自动保存在本机，可导出至新 PDF：")
            if not ok or not text.strip():
                return
        try:
            for box in self.selection_boxes:
                self.note_store.add(self.selection_page, box, text=text.strip(), kind=kind, quote=self.selected_text)
            self.refresh_notes()
            self.status.setText("标记已自动保存，重新打开文档后仍可查看。")
        except Exception as error:
            self.status.setText("笔记保存失败：" + str(error))

    def jump_note(self, item):
        record = item.data(Qt.ItemDataRole.UserRole)
        self.go_page(record["page"])
        self.left.set_hits([record["bbox"]])
        self.set_mode(1)

    def edit_note(self, item):
        record = item.data(Qt.ItemDataRole.UserRole)
        text, ok = QInputDialog.getMultiLineText(self, "编辑笔记", "内容：", record.get("text", ""))
        if ok and self.note_store:
            self.note_store.update(record["id"], text)
            self.refresh_notes()

    def delete_note(self):
        item = self.notes_list.currentItem()
        if item and self.note_store:
            self.note_store.delete(item.data(Qt.ItemDataRole.UserRole)["id"])
            self.refresh_notes()

    def export_notes(self):
        if not self.path or not self.note_store:
            return
        destination, _ = QFileDialog.getSaveFileName(self, "导出带批注的原文", str(Path(self.path).with_name(Path(self.path).stem + "_笔记.pdf")), "PDF (*.pdf)")
        if not destination:
            return
        from .notes import export_annotated_pdf
        try:
            export_annotated_pdf(self.path, destination, self.note_store.list())
            self.status.setText("已导出带高亮和批注的原文 PDF。")
        except Exception as error:
            self.status.setText("笔记导出失败：" + str(error))

    def update_usage(self):
        try:
            from .usage import get_ledger
            summary = get_ledger().summary()
            tokens = summary.get("input_tokens", 0) + summary.get("output_tokens", 0)
            cost = summary.get("total_cost_usd")
            self.usage_summary.setText(f"Token {tokens:,} · " + (f"约 ${cost:.4f}" if cost is not None else "费用未完整计价"))
            self.usage_summary.setToolTip(f"输入含缓存；缺少用量响应 {summary.get('missing_usage_count', 0)} 次。点击“用量与费用”查看明细与费率来源。")
        except Exception:
            self.usage_summary.setText("用量记录暂不可用")

    def show_usage(self):
        from .usage_ui import UsageDialog
        UsageDialog(self.settings, self).exec()
        self.update_usage()

    def configure(self):
        if self.busy():
            return False
        old = self.settings.fingerprint()
        dialog = SettingsDialog(self.settings, self.remember_key, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        self.settings = dialog.settings
        self.remember_key = dialog.remember.isChecked()
        self.eye_button.setChecked(self.settings.eye_mode)
        self.apply_eye_mode()
        if self.path and self.settings.fingerprint() != old:
            self.results, self.translated = {}, {}
            self.load_document(self.path)
        self.status.setText("模型设置已保存。")
        return True

    def start_translation(self):
        if self.busy() or not self.path:
            return
        try:
            self.settings.validate()
        except ValueError:
            if self.configure():
                self.status.setText("设置已保存；请点击开始翻译。")
            return
        try:
            pages = parse_pages(self.range.text(), self.count)
        except ValueError as error:
            self.status.setText(str(error))
            return
        answer = QMessageBox.question(self, "开始模型翻译", f"将向 {self.settings.base_url}\n发送整篇论文文本建立全文语境，以及选定 {len(pages)} 页的翻译文本" + ("与页面图像" if self.settings.vision_enabled else "") +
                                      f"，目标语言：{self.settings.target_language}。\n模型：{self.settings.model}\n\n可能产生模型费用。是否继续？")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.cancel = threading.Event()
        worker = TranslationWorker(self.path, pages, self.settings, self.cancel, force=self.force_translation.isChecked())
        worker.progress.connect(self.task_progress)
        worker.page_ready.connect(self.page_ready)
        self.launch(worker)

    def task_progress(self, done, total, text):
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(done)
        self.task_note.setText(text)
        self.status.setText(text)

    def page_ready(self, index, result, path):
        first_translation = not self.translated and bool(path)
        self.results[index] = result
        if path:
            self.translated[index] = Path(path)
        # The user chooses comparison explicitly; default always stays original-only.
        self.pages.item(index).setText(f"{index+1:03d}    {'已翻译' if path else '待重试'}")
        if index == self.current:
            self.refresh_page()

    def stop_task(self):
        self.cancel.set()
        self.status.setText("正在停止… 等待当前网络读取或本地步骤结束；已完成页面会保留。")
        self.stop_button.setEnabled(False)

    def export(self):
        if self.busy() or not self.translated:
            return
        missing = self.count - len(self.translated)
        if missing and QMessageBox.question(self, "部分页面未翻译", f"尚有 {missing} 页未生成译文。导出时这些页面将保留原文。是否继续？") != QMessageBox.StandardButton.Yes:
            return
        destination, _ = QFileDialog.getSaveFileName(self, "导出译文 PDF", str(Path(self.path).with_name(Path(self.path).stem + "_译文.pdf")), "PDF 文档 (*.pdf)")
        if not destination:
            return
        if not destination.lower().endswith(".pdf"):
            destination += ".pdf"
        self.cancel = threading.Event()
        self.status.setText("正在导出译文 PDF…")
        self.launch(ExportWorker(self.path, dict(self.translated), destination, self.cancel))

    def details(self):
        result = self.results.get(self.current)
        if not result:
            self.status.setText("本页尚未翻译。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"第 {self.current + 1} 页 · 处理详情")
        dialog.resize(680, 510)
        layout = QVBoxLayout(dialog)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        states = {"complete": "译文已生成", "warning": "译文已生成，请核对处理记录", "failed": "本页未完成，请重试", "pending": "等待处理"}
        lines = [f"状态：{states.get(result.state, result.state)}", f"处理文字块：{len(result.blocks)}", result.error]
        lines += result.warnings
        if result.formulas:
            lines += ["\n公式 LaTeX（模型识别，未做语义核验；PDF 保留原始公式）\n"]
            lines += [formula["latex"] for formula in result.formulas]
        lines += ["\n原文 → 译文\n"]
        lines += [f"{b.text}\n→ {result.translations.get(b.id, '未生成')}" + (f"\n模型保留理由：{b.keep_reason}" if b.keep_reason else "") + "\n" for b in result.blocks]
        view.setPlainText("\n".join(filter(None, lines)))
        layout.addWidget(view)
        layout.addWidget(button("关闭", dialog.accept))
        dialog.exec()

    def find_next(self):
        query = self.search.text().strip()
        if not self.path or not query:
            return
        if query == self.search_query and self.search_page == self.current and self.search_hit + 1 < len(self.search_hits):
            self.search_hit += 1
            self.left.set_hits(self.search_hits, self.search_hit)
            self.status.setText(f"第 {self.current + 1} 页 · 匹配 {self.search_hit + 1} / {len(self.search_hits)}；Enter 下一处。")
            return
        if query != self.search_query:
            self.search_page = -1
        self.search_query = query
        self.set_mode(1 if not self.translated else 0)
        # Search uses a separate MuPDF document; bounded to one page at a time.
        with fitz.open(self.path) as doc:
            start = self.current + (1 if self.search_page == self.current else 0)
            for offset in range(self.count):
                i = (start + offset) % self.count
                page = doc[i]
                hits = page.search_for(query)
                if hits:
                    hits = [tuple(hit * page.rotation_matrix) for hit in hits]
                    self.go_page(i)
                    self.search_hits, self.search_hit = hits, 0
                    self.left.set_hits(hits, 0)
                    self.search_page = i
                    self.status.setText(f"第 {i + 1} 页 · 匹配 1 / {len(hits)}；Enter 下一处。")
                    return
        self.status.setText("原文中未找到匹配文字；扫描图像中的文字不能直接搜索。")

    def on_selection(self, text):
        if text == "__copy__":
            self.copy_selection()
        else:
            self.selected_text = text
            self.status.setText("已选中文字 · Ctrl+C 复制")

    def copy_selection(self):
        if self.selected_text:
            QApplication.clipboard().setText(self.selected_text)
            self.status.setText("已复制所选文字。")

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile().lower().endswith(".pdf")]
        if self.workspace is not None:
            self.workspace.open_pdfs(paths)
        elif paths:
            self.open_pdf(paths[0])

    def closeEvent(self, event):
        if self.busy():
            self.stop_task()
            self.status.setText("任务尚在结束中，请稍候再关闭窗口。")
            event.ignore()
            return
        for pane in (self.left, self.right):
            pane.pool.waitForDone()
        event.accept()
