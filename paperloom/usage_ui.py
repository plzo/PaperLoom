"""User-visible token ledger and explicit reference/manual price configuration."""
from __future__ import annotations

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from .models import Settings
from .pricing import apply_price, get_price, query_price, set_price
from .usage import get_ledger


class PriceWorker(QObject):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, settings):
        super().__init__()
        self.settings = settings

    @Slot()
    def run(self):
        try:
            s=self.settings
            self.ready.emit(query_price(s.protocol,s.base_url,s.model))
        except Exception as error:
            self.failed.emit(str(error))


class UsageDialog(QDialog):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings=settings
        self.thread=None
        self.worker=None
        self.setWindowTitle("累计用量与费用估算")
        self.resize(720,680)
        layout=QVBoxLayout(self)
        heading=QLabel("累计用量与费用")
        heading.setObjectName("title")
        layout.addWidget(heading)
        self.summary=QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.details=QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(200)
        layout.addWidget(self.details)
        layout.addWidget(QLabel(f"当前计价模型：{settings.model or '尚未选择'}\n服务：{settings.base_url}"))
        form=QFormLayout()
        self.rates=[]
        for title in ("普通输入", "输出", "缓存读取", "缓存写入"):
            field=QLineEdit()
            field.setPlaceholderText("未知留空；0 表示明确免费")
            form.addRow(title+" · USD / 百万 token",field)
            self.rates.append(field)
        layout.addLayout(form)
        self.source=QLabel("未设置费率，费用显示未知。")
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        row=QHBoxLayout()
        self.lookup=QPushButton("联网查询参考价格")
        self.lookup.clicked.connect(self.lookup_price)
        row.addWidget(self.lookup)
        self.save=QPushButton("保存手动费率")
        self.save.clicked.connect(self.save_rates)
        row.addWidget(self.save)
        layout.addLayout(row)
        note=QLabel("用量来自服务响应，包含翻译、全文语境、复核、视觉和连接测试。公开目录仅作参考；第三方网关可能加价。费用按请求时费率快照估算，未知用量或未知价格不会按免费计算，最终以服务商账单为准。")
        note.setWordWrap(True)
        note.setObjectName("muted")
        layout.addWidget(note)
        self.close_button=QPushButton("关闭")
        self.close_button.clicked.connect(self.accept)
        layout.addWidget(self.close_button)
        self.timer=QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.load_price()
        self.refresh()

    def refresh(self):
        try:
            ledger=get_ledger()
            s=ledger.summary()
            cost=s.get('total_cost_usd')
            cost_text=f"约 ${cost:.6f}" if cost is not None else f"未知（已计价部分 ${s.get('known_cost_usd',0):.6f}）"
            self.summary.setText(f"累计 token：{s.get('input_tokens',0)+s.get('output_tokens',0):,}  ·  输入 {s.get('input_tokens',0):,} / 输出 {s.get('output_tokens',0):,}\n"
                                 f"其中缓存读取 {s.get('cache_read_tokens',0):,} / 写入 {s.get('cache_creation_tokens',0):,}  ·  请求 {s.get('requests',0)} 次\n"
                                 f"费用估算：{cost_text}  ·  {s.get('missing_usage_count',0)} 次未返回用量 / {s.get('unknown_cost_count',0)} 次费用未知")
            lines=[]
            for group in ledger.grouped_totals():
                value=group.get('total_cost_usd')
                lines.append(f"{group['model']}  |  {group['base_url']}\n输入 {group['input_tokens']:,} / 输出 {group['output_tokens']:,}  ·  " + (f"${value:.6f}" if value is not None else "费用未完整计价"))
            self.details.setPlainText('\n\n'.join(lines) or "尚无模型调用记录。")
        except Exception as error:
            self.summary.setText("暂时无法读取本机用量记录："+str(error))

    def load_price(self):
        try:
            p=get_price(self.settings.protocol,self.settings.base_url,self.settings.model)
            if p:
                self.populate_price(p)
        except ValueError:
            pass

    def populate_price(self,p):
        for field,value in zip(self.rates,(p.input,p.output,p.cache_read,p.cache_creation)):
            field.setText(str(value) if value is not None else '')
        self.source.setText(f"来源：{p.source}\n{p.source_url}\n查询/设置时间：{p.queried_at} · 单位 USD/百万 token")

    def lookup_price(self):
        if self.thread is not None:
            return
        try:
            self.settings.validate()
        except ValueError as error:
            self.source.setText(str(error));return
        self.source.setText("正在查询公开参考目录，不发送 API Key…")
        self.thread=QThread(self)
        self.worker=PriceWorker(self.settings)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.ready.connect(self.price_ready)
        self.worker.failed.connect(self.source.setText)
        for signal in (self.worker.ready,self.worker.failed):
            signal.connect(self.thread.quit)
            signal.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.finished_lookup)
        self.thread.finished.connect(self.thread.deleteLater)
        self.lookup.setEnabled(False);self.save.setEnabled(False);self.close_button.setEnabled(False)
        self.thread.start()

    def price_ready(self,price):
        self.populate_price(price)
        message=(f"查询来源：{price.source}\n输入 ${price.input} / 输出 ${price.output}（每百万 token）\n\n"
                 "这不是当前服务商的账单价格。是否确认将此参考费率用于当前地址与模型的后续估算？")
        if QMessageBox.question(self,"应用参考费率",message)==QMessageBox.StandardButton.Yes:
            apply_price(price,confirmed=True)
            self.source.setText(self.source.text()+"\n已确认应用于后续请求。")

    def finished_lookup(self):
        self.thread,self.worker=None,None
        self.lookup.setEnabled(True);self.save.setEnabled(True);self.close_button.setEnabled(True)

    def save_rates(self):
        try:
            values=[field.text().strip() or None for field in self.rates]
            p=set_price(self.settings.protocol,self.settings.base_url,self.settings.model,*values)
            self.populate_price(p)
            self.source.setText(self.source.text()+"\n已保存；仅用于后续请求，不改写历史费用。")
        except ValueError as error:
            self.source.setText(str(error))

    def reject(self):
        if self.thread is None:
            super().reject()

    def accept(self):
        if self.thread is None:
            super().accept()

    def closeEvent(self,event):
        if self.thread is not None:
            event.ignore()
        else:
            event.accept()
