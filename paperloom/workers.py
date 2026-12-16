"""Qt workers; results cross threads as plain values, not MuPDF objects."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
import threading

import pymupdf as fitz
from PySide6.QtCore import QObject, Signal, Slot

from .models import PageResult, Settings
from .pdf_engine import Cancelled, LocalOCR, check_cancel, compose_page, export_pdf, extract_page
from .providers import Translator
from .storage import DocumentCache, file_digest


class TranslationWorker(QObject):
    progress = Signal(int, int, str)
    page_ready = Signal(int, object, str)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, path: str, pages: list[int], settings: Settings, cancel: threading.Event, force: bool = False):
        super().__init__()
        self.path, self.pages, self.settings, self.cancel = path, pages, replace(settings), cancel
        self.force = force

    def _needs_review(self, result: PageResult) -> bool:
        from .intelligence import suspicious_blocks
        # Use the same defect filter as selective review, including wrong-language
        # prose; healthy blocks never need a mandatory second model pass.
        return bool(suspicious_blocks(result, self.settings.target_language))

    def _translate_page(self, index, cache, context, ocr_local, ocr_slots, report):
        check_cancel(self.cancel)
        # Neither documents/pages nor OCR engines are shared between task threads.
        with fitz.open(self.path) as document:
            translator = Translator(self.settings, self.cancel)
            translator.force = self.force
            translator.document_context = context  # Shared, read-only full native source.
            paper_text = context["paper_text"]
            translator.page_context = {"page": index + 1, "adjacent_pages": [
                {"page": entry["page"], "text": paper_text[entry["start"]:entry["end"]]}
                for entry in context["page_index"][max(0, index - 1):index + 2]
                if entry["page"] != index + 1]}
            report(index, 8, "分析排版与图内文字…")
            page = document[index]
            native_text = page.get_text().strip()
            needs_ocr = self.settings.ocr_enabled and (
                not native_text or bool(page.get_images()) or len(page.get_drawings()) > 12)
            direct_vision = needs_ocr and self.settings.vision_enabled
            ocr_failed = False
            try:
                if needs_ocr and not direct_vision:
                    # Default: two engines reused by their owning pool threads.
                    # Even with four page workers at most two OCR passes run together.
                    while not ocr_slots.acquire(timeout=0.05):
                        check_cancel(self.cancel)
                    try:
                        check_cancel(self.cancel)
                        if not hasattr(ocr_local, "engine"):
                            ocr_local.engine = LocalOCR()
                        result = extract_page(document, index, ocr_local.engine, self.cancel)
                    finally:
                        ocr_slots.release()
                else:
                    result = extract_page(document, index, None, self.cancel)
            except Cancelled:
                raise
            except Exception as error:
                if not needs_ocr or not self.settings.vision_enabled:
                    raise
                ocr_failed = True
                result = extract_page(document, index, None, self.cancel)
                result.warnings.append("本地 OCR 不可用，已改由视觉模型识别：" + str(error))
            if direct_vision:
                result.warnings = [message for message in result.warnings if message != "本次未启用 OCR，位图中的文字未翻译。"]
            check_cancel(self.cancel)
            if self.settings.vision_enabled and (direct_vision or ocr_failed or not native_text
                                                  or any(b.kind == "ocr" for b in result.blocks)):
                from .intelligence import analyze_page
                report(index, 35, "视觉识别扫描页/图内文字…")
                try:
                    analyze_page(document[index], result, translator)
                except Cancelled:
                    raise
                except Exception as error:
                    if direct_vision:
                        report(index, 42, "视觉分析失败，使用本地 OCR 恢复…")
                        while not ocr_slots.acquire(timeout=0.05):
                            check_cancel(self.cancel)
                        try:
                            if not hasattr(ocr_local, "engine"):
                                ocr_local.engine = LocalOCR()
                            result = extract_page(document, index, ocr_local.engine, self.cancel)
                        finally:
                            ocr_slots.release()
                    result.warnings.append("视觉分析未完成，已使用本地文字/OCR 继续翻译：" + str(error))
            if not result.blocks:
                raise ValueError("该页未识别到可翻译文字；请启用视觉模型或 OCR 后重试。")
            check_cancel(self.cancel)
            report(index, 55, "模型翻译…")
            remaining = [b for b in result.blocks if b.id not in result.translations]
            translator.progress_callback = lambda done, total: report(
                index, 55 + round(20 * done / max(1, total)), f"翻译文字块 {done} / {total}")
            if remaining:
                result.translations.update(translator.translate(remaining))
            check_cancel(self.cancel)
            if self._needs_review(result):
                from .intelligence import review_translations
                report(index, 78, "复核异常译文字段…")
                review_translations(result, translator, only_suspicious=True)
            if self._needs_review(result):
                raise ValueError("本页存在缺失或未经确认的译文，未生成完成页面。")
            check_cancel(self.cancel)
            report(index, 88, "正在生成译文页面…")
            # Write one real candidate, not a preflight followed by the same work.
            warnings = compose_page(document, result, cache.page_pdf(index))
            repairable = [item for item in result.overflow if item.get("reason") == "原位置空间不足"]
            if repairable:
                from .intelligence import repair_overflow
                report(index, 93, "修复原位置空间不足的译文…")
                check_cancel(self.cancel)
                original = dict(result.translations)
                overflow = result.overflow
                try:
                    result.overflow = repairable
                    repair_overflow(result, translator)
                    if self._needs_review(result):
                        raise ValueError("精简后的译文未通过校验")
                except Cancelled:
                    raise
                except Exception:
                    result.translations = original
                    result.warnings.append("自动精简未通过校验，已用完整译文生成补充页。")
                finally:
                    result.overflow = overflow
                check_cancel(self.cancel)
                if result.translations != original:
                    warnings = compose_page(document, result, cache.page_pdf(index))
            from . import block_cache
            for block in result.blocks:
                if block.id in result.translations:
                    block_cache.put(self.settings,block,context,result.translations[block.id])
            result.warnings = list(dict.fromkeys([*result.warnings, *warnings]))
            check_cancel(self.cancel)
            result.state = "warning" if result.warnings else "complete"
            cache.save(result)
            return result

    @Slot()
    def run(self):
        try:
            total = len(self.pages) * 100
            stages = {index: 0 for index in self.pages}
            progress_lock = threading.Lock()
            completed = 0

            def report(index, stage, message):
                nonlocal completed
                with progress_lock:
                    if stage == 100 and stages[index] < 100:
                        completed += 1
                    stages[index] = max(stages[index], min(100, stage))
                    self.progress.emit(sum(stages.values()), total,
                                       f"已处理 {completed} / {len(self.pages)} 页 · 第 {index + 1} 页 · {message}")

            self.progress.emit(0, total, "正在检查本地译文缓存…")
            check_cancel(self.cancel)
            cache = DocumentCache(file_digest(self.path), self.settings)
            uncached = []
            failures = 0
            for index in self.pages:
                check_cancel(self.cancel)
                cached = None if self.force else cache.load(index)
                if cached is not None:
                    self.page_ready.emit(index, cached, str(cache.page_pdf(index)))
                    report(index, 100, "已恢复缓存")
                else:
                    uncached.append(index)
            if uncached:
                from .document_context import build_context
                with fitz.open(self.path) as document:
                    context = build_context(document, self, cache.path / "document-context.json", force=self.force,
                                            progress=lambda message: self.progress.emit(sum(stages.values()), total, message))
                parallel = max(1, min(4, int(getattr(self.settings, "parallel_pages", 2))))
                ocr_local = threading.local()
                ocr_slots = threading.BoundedSemaphore(2)
                pages = iter(uncached)
                # Only the configured number of futures exists, not one per paper page.
                # Exiting this context joins running tasks BEFORE finished/failed signals.
                with ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="paperloom-page") as executor:
                    pending = {}
                    try:
                        while True:
                            check_cancel(self.cancel)
                            while len(pending) < parallel:
                                index = next(pages, None)
                                if index is None:
                                    break
                                check_cancel(self.cancel)
                                future = executor.submit(self._translate_page, index, cache, context,
                                                         ocr_local, ocr_slots, report)
                                pending[future] = index
                            if not pending:
                                break
                            done, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
                            for future in done:
                                index = pending.pop(future)
                                try:
                                    result = future.result()
                                    output = str(cache.page_pdf(index))
                                except Cancelled:
                                    raise
                                except Exception as error:
                                    failures += 1
                                    result = PageResult(index, state="failed", error=str(error))
                                    output = ""
                                self.page_ready.emit(index, result, output)
                                report(index, 100, "已完成" if output else "失败，待重试")
                    finally:
                        for future in pending:
                            future.cancel()
            check_cancel(self.cancel)
            self.finished.emit(f"翻译任务结束：{len(self.pages) - failures} 页已生成" + (f"，{failures} 页待重试。" if failures else "。"))
        except Cancelled as error:
            self.finished.emit(str(error))
        except fitz.FileDataError:
            self.failed.emit("无法打开：文件损坏或不是有效 PDF。请重新下载，或换一份文件后重试。")
        except Exception as error:
            self.failed.emit(str(error))


class ExportWorker(QObject):
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, source: str, translated: dict[int, Path], destination: str, cancel: threading.Event):
        super().__init__()
        self.source, self.translated, self.destination, self.cancel = source, translated, destination, cancel

    @Slot()
    def run(self):
        try:
            export_pdf(self.source, self.translated, self.destination, self.cancel)
            self.finished.emit(f"已导出：{self.destination}")
        except Cancelled as error:
            self.finished.emit(str(error))
        except fitz.FileDataError:
            self.failed.emit("无法打开：文件损坏或不是有效 PDF。请重新下载，或换一份文件后重试。")
        except Exception as error:
            self.failed.emit(str(error))


class ServiceWorker(QObject):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, settings: Settings, action: str):
        super().__init__()
        self.settings, self.action = replace(settings), action

    @Slot()
    def run(self):
        try:
            from .services import discover_models, test_connection
            self.ready.emit(discover_models(self.settings) if self.action == "models" else test_connection(self.settings))
        except fitz.FileDataError:
            self.failed.emit("无法打开：文件损坏或不是有效 PDF。请重新下载，或换一份文件后重试。")
        except Exception as error:
            self.failed.emit(str(error))


class OpenWorker(QObject):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, path: str, settings: Settings):
        super().__init__()
        self.path, self.settings = path, replace(settings)

    @Slot()
    def run(self):
        try:
            with fitz.open(self.path) as document:
                if document.needs_pass:
                    raise ValueError("此 PDF 需要密码。请先使用其他工具解密后再打开。")
                if not len(document):
                    raise ValueError("PDF 没有页面。")
                digest = file_digest(self.path)
                cache = DocumentCache(digest, self.settings)
                results = {}
                for i in range(len(document)):
                    if result := cache.load(i):
                        results[i] = (result, str(cache.page_pdf(i)))
                self.ready.emit({"path": self.path, "digest": digest, "count": len(document), "toc": document.get_toc(),
                                 "title": document.metadata.get("title", ""), "results": results})
        except fitz.FileDataError:
            self.failed.emit("无法打开：文件损坏或不是有效 PDF。请重新下载，或换一份文件后重试。")
        except Exception as error:
            self.failed.emit(str(error))
