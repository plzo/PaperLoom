"""Multi-document host: independent sessions in two movable tab groups."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import sys

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QMainWindow,
    QPushButton, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

from .storage import app_root, load_settings
from .ui import MainWindow, button, label


class DocumentWindow(QMainWindow):
    """One application window, many persistent document sessions, optional split."""

    def __init__(self, paths=None):
        super().__init__()
        self.setWindowTitle("PaperLoom · 译览")
        self.resize(1580, 960)
        self.setMinimumSize(1100, 700)
        icon = Path(getattr(sys, "_MEIPASS", app_root())) / "assets" / "icon.ico"
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))
        self.settings, self.remember_key, _ = load_settings()
        self.active_session = None
        self._closing = False
        self.setAcceptDrops(True)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("header")
        row = QHBoxLayout(header)
        row.setContentsMargins(18, 10, 18, 10)
        row.addWidget(label("▥  PaperLoom", "brand"))
        row.addWidget(button("打开 PDF", self.choose_pdfs))
        row.addWidget(button("首页", self.show_home))
        row.addWidget(button("工具", self.toggle_tools))
        self.eye = button("护眼", self.toggle_eye)
        self.eye.setCheckable(True)
        self.eye.setChecked(self.settings.eye_mode)
        row.addWidget(self.eye)
        self.split_button = button("左右并排", self.toggle_split)
        self.split_button.setCheckable(True)
        row.addWidget(self.split_button)
        self.move_button = button("移到另一侧 →", self.move_to_other_side)
        self.move_button.setToolTip("将当前 PDF 移到另一组，与其他 PDF 并排阅读。")
        row.addWidget(self.move_button)
        row.addStretch()
        row.addWidget(button("模型设置", self.configure))
        row.addWidget(button("用量与费用", self.show_usage))
        self.usage = label("", "muted")
        row.addWidget(self.usage)
        layout.addWidget(header)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.groups = []
        for _ in range(2):
            group = QTabWidget()
            group.setTabsClosable(True)
            group.setMovable(True)
            group.setDocumentMode(True)
            group.setMinimumWidth(540)
            group.tabCloseRequested.connect(lambda index, tab=group: self.close_tab(tab, index))
            group.currentChanged.connect(lambda index, tab=group: self.tab_changed(tab, index))
            self.groups.append(group)
            self.splitter.addWidget(group)
        self.groups[1].hide()
        self.splitter.setSizes([790, 790])
        layout.addWidget(self.splitter, 1)
        self.hint = label("Ctrl+O 多选打开 · 标签保留各自阅读与翻译状态 · 左右并排用于不同 PDF，不会同步翻页", "muted")
        self.hint.setContentsMargins(18, 6, 18, 8)
        layout.addWidget(self.hint)
        self.new_session(self.groups[0])
        self._bind_shortcuts()
        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh_host)
        self.timer.start()
        self.refresh_host()
        if paths:
            paths = [paths] if isinstance(paths, str) else list(paths)
            QTimer.singleShot(0, lambda: self.open_pdfs(paths))

    def sessions(self):
        return [group.widget(index) for group in self.groups for index in range(group.count())]

    def active_group(self):
        session = self.active_session
        return next((group for group in self.groups if group.indexOf(session) >= 0), self.groups[0])

    def new_session(self, group):
        session = MainWindow(workspace=self)
        session.settings = replace(self.settings)
        session.remember_key = self.remember_key
        session.requested_path = ""
        session.setMinimumWidth(520)
        session.search.setMaximumWidth(180)
        session.windowTitleChanged.connect(lambda title, doc=session: self.update_title(doc))
        group.addTab(session, "首页")
        group.setCurrentWidget(session)
        self.set_active(session)
        return session

    def set_active(self, session):
        if session is None or session not in self.sessions():
            return
        self.active_session = session
        for group in self.groups:
            group.setProperty("activeDocumentGroup", group.indexOf(session) >= 0)
            group.tabBar().setStyleSheet("QTabBar::tab:selected {border-bottom:2px solid #16806f;}" if group.indexOf(session) >= 0 else "")
        self.setWindowTitle(session.windowTitle() if session.path else "PaperLoom · 译览")

    def eventFilter(self, watched, event):
        if not self._closing and event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            if isinstance(watched, QWidget):
                for session in self.sessions():
                    if watched is session or session.isAncestorOf(watched):
                        self.set_active(session)
                        break
        return super().eventFilter(watched, event)

    def tab_changed(self, group, index):
        if index >= 0:
            self.set_active(group.widget(index))

    def update_title(self, session):
        for group in self.groups:
            index = group.indexOf(session)
            if index >= 0:
                path = session.path or session.requested_path
                group.setTabText(index, Path(path).name if path else "首页")
                group.setTabToolTip(index, path or "最近打开的论文")
        if session is self.active_session:
            self.set_active(session)

    def choose_pdfs(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "打开论文（可多选）", "", "PDF 文档 (*.pdf)")
        self.open_pdfs(paths)

    def open_pdfs(self, paths):
        for path in paths:
            self.open_pdf(path)

    def open_pdf(self, path: str, group=None):
        path = str(Path(path).resolve())
        key = os.path.normcase(path)
        for session in self.sessions():
            existing = session.requested_path or session.path
            if existing and os.path.normcase(existing) == key:
                container = next(tab for tab in self.groups if tab.indexOf(session) >= 0)
                if container is self.groups[1] and not self.split_button.isChecked():
                    self.enable_split()
                container.setCurrentWidget(session)
                session.reader_stack.setCurrentIndex(1 if session.path else 0)
                self.set_active(session)
                if not session.path and not session.busy():
                    session.load_document(path)
                return session
        group = group or self.active_group()
        session = next((group.widget(i) for i in range(group.count())
                        if not group.widget(i).requested_path and not group.widget(i).path and not group.widget(i).busy()), None)
        session = session or self.new_session(group)
        session.requested_path = path
        group.setCurrentWidget(session)
        self.set_active(session)
        self.update_title(session)
        session.load_document(path)
        return session

    def show_home(self):
        group = self.active_group()
        home = next((group.widget(i) for i in range(group.count()) if not group.widget(i).requested_path), None)
        home = home or self.new_session(group)
        home.refresh_recent()
        home.reader_stack.setCurrentIndex(0)
        group.setCurrentWidget(home)
        self.set_active(home)

    def enable_split(self):
        self.split_button.setChecked(True)
        self.groups[1].show()
        self.splitter.setSizes([self.width() // 2, self.width() // 2])

    def toggle_split(self):
        if self.split_button.isChecked():
            active = self.active_session
            self.enable_split()
            if self.groups[1].count() == 0:
                other = next((session for session in self.sessions() if session is not active and session.path), None)
                if other is not None:
                    self._move_session(active, self.groups[1])
                    self.groups[0].setCurrentWidget(other)
                    self.set_active(active)
                else:
                    self.new_session(self.groups[1])
        else:
            current = self.active_session
            right = self.groups[1]
            while right.count():
                self._move_session(right.widget(0), self.groups[0])
            right.hide()
            if current is not None:
                self.groups[0].setCurrentWidget(current)
                self.set_active(current)

    def _move_session(self, session, target):
        if session is None:
            return
        source = next((group for group in self.groups if group.indexOf(session) >= 0), None)
        if source is target:
            return
        if source is not None:
            index = source.indexOf(session)
            title = source.tabText(index)
            tooltip = source.tabToolTip(index)
            source.removeTab(index)
            target.addTab(session, title)
            target.setTabToolTip(target.indexOf(session), tooltip)
            target.setCurrentWidget(session)
            self.set_active(session)

    def move_to_other_side(self):
        session = self.active_session
        source = self.active_group()
        self.enable_split()
        self._move_session(session, self.groups[1] if source is self.groups[0] else self.groups[0])
        if source.count() == 0:
            self.new_session(source)
            self.set_active(session)

    def close_tab(self, group, index):
        session = group.widget(index)
        if session is None:
            return False
        if session.busy():
            session.status.setText("该文档仍有任务，请停止并等待结束后再关闭；其他 PDF 不受影响。")
            self.hint.setText("文档任务尚未结束，标签保留。可继续查看其他 PDF。")
            return False
        session.usage_timer.stop()
        for pane in (session.left, session.right):
            pane.close()
            pane.pool.waitForDone()
        group.removeTab(index)
        session.deleteLater()
        if not self.sessions():
            self.new_session(self.groups[0])
        elif self.active_session is session:
            self.set_active(next((tab.currentWidget() for tab in self.groups if tab.currentWidget()), None))
        if self.groups[1].count() == 0:
            self.groups[1].hide()
            self.split_button.setChecked(False)
        elif self.groups[0].count() == 0:
            while self.groups[1].count():
                self._move_session(self.groups[1].widget(0), self.groups[0])
            self.groups[1].hide()
            self.split_button.setChecked(False)
        return True

    def toggle_tools(self):
        if self.active_session:
            self.active_session.toggle_panel()

    def toggle_eye(self):
        active = self.active_session
        if active is None:
            return
        active.eye_button.setChecked(self.eye.isChecked())
        active.toggle_eye()
        self.settings.eye_mode = active.settings.eye_mode
        for session in self.sessions():
            session.settings.eye_mode = self.settings.eye_mode
            session.eye_button.setChecked(self.settings.eye_mode)
            session.apply_eye_mode()
        self.setStyleSheet("QFrame#header {background:#e4e3d4;}" if self.settings.eye_mode else "")

    def configure(self):
        session = self.active_session
        if session is None:
            return
        if session.busy():
            self.hint.setText("当前文档正在处理，请切换到空闲文档设置模型，或等待任务结束。")
            return
        if session.configure():
            self.settings, self.remember_key = replace(session.settings), session.remember_key
            for other in self.sessions():
                if other is not session and not other.path and not other.busy():
                    other.settings = replace(self.settings)
                    other.remember_key = self.remember_key
            self.hint.setText("模型设置已更新，应用于当前文档和之后打开的文档；其他文档任务设置不变。")

    def show_usage(self):
        if self.active_session:
            self.active_session.show_usage()

    def refresh_host(self):
        if self.active_session:
            self.active_session.update_usage()
            self.usage.setText(self.active_session.usage_summary.text())
        for session in self.sessions():
            self.update_title(session)

    def busy(self):
        return any(session.busy() for session in self.sessions())

    def _bind_shortcuts(self):
        actions = {"Ctrl+O": self.choose_pdfs, "Ctrl+W": self.close_active,
                   "Ctrl+F": lambda: self.active_session.search.setFocus() if self.active_session else None,
                   "Ctrl+C": lambda: self.active_session.copy_selection() if self.active_session else None,
                   "Ctrl+E": lambda: self.active_session.export() if self.active_session else None,
                   "Ctrl+0": lambda: self.active_session.change_zoom(0) if self.active_session else None,
                   "Right": lambda: self.active_session.go_page(self.active_session.current+1) if self.active_session else None,
                   "Left": lambda: self.active_session.go_page(self.active_session.current-1) if self.active_session else None,
                   "Ctrl+Tab": lambda: self.cycle_tab(1), "Ctrl+Shift+Tab": lambda: self.cycle_tab(-1)}
        for key, action in actions.items():
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(action)

    def cycle_tab(self, delta):
        group = self.active_group()
        if group.count():
            group.setCurrentIndex((group.currentIndex()+delta) % group.count())

    def close_active(self):
        group = self.active_group()
        self.close_tab(group, group.indexOf(self.active_session))

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(url.toLocalFile().lower().endswith(".pdf") for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.open_pdfs([url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile().lower().endswith(".pdf")])

    def closeEvent(self, event):
        if self.busy():
            self.hint.setText("仍有文档在处理，正在停止；请等待任务结束后再关闭。")
            for session in self.sessions():
                if session.busy():
                    session.stop_task()
            event.ignore()
            return
        self._closing = True
        QApplication.instance().removeEventFilter(self)
        self.timer.stop()
        for session in self.sessions():
            session.usage_timer.stop()
            for pane in (session.left, session.right):
                pane.close()
                pane.pool.waitForDone()
        event.accept()
