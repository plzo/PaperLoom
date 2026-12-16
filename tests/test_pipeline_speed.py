"""Offline call-count/concurrency regressions for the real translation worker."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace
import threading

import pymupdf as fitz
from PySide6.QtCore import Qt
import pytest

from paperloom import intelligence, workers
from paperloom.document_context import build_context, source_chunks
from paperloom.models import Block, PageResult, Settings
from paperloom.pdf_engine import check_cancel


@dataclass
class _PipelineSettings(Settings):
    parallel_pages: int = 2


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    h = SimpleNamespace(
        source=tmp_path / "paper.pdf", settings=Settings(base_url="http://localhost", model="offline"),
        cancel=threading.Event(), lock=threading.Lock(), active=0, maximum=0,
        translators=[], translations=[], extracted=[], composed=[], reviews=[], visual=[], repairs=[],
        progress=[], ready=[], finished=[], failed=[], futures=[], future_maximum=0,
        two_submitted=threading.Event(),
        translate_hook=None, extract_hook=None, compose_hook=None, vision_hook=None, ready_hook=None,
        ocr_owners=[], ocr_calls=[], ocr_active=0, ocr_maximum=0, ocr_hook=None,
    )

    def make_source(count=6, blank=False):
        with fitz.open() as doc:
            doc.set_metadata({"title": "Complete local paper"})
            for index in range(count):
                page = doc.new_page()
                if not blank:
                    page.insert_text((40, 60), f"Native source page {index + 1}: a complete paragraph for translation.")
            doc.save(h.source)
        h.count = count

    make_source()
    h.make_source = make_source

    class FakeTranslator:
        def __init__(self, settings, cancel, **kwargs):
            self.settings, self.cancel, self.progress_callback = settings, cancel, None
            with h.lock:
                h.translators.append(self)

        def request_json(self, *args, **kwargs):
            pytest.fail("Offline pipeline must not issue a context/model request")

        def translate(self, blocks):
            with h.lock:
                h.active += 1
                h.maximum = max(h.maximum, h.active)
                h.translations.append((self, list(blocks)))
            try:
                if self.progress_callback:
                    self.progress_callback(1, len(blocks))
                    self.progress_callback(0, len(blocks))  # Deliberate stale progress.
                if h.translate_hook:
                    return h.translate_hook(self, blocks)
                return {block.id: "译文：" + block.text for block in blocks}
            finally:
                with h.lock:
                    h.active -= 1

    class FakeOCR:
        def __init__(self):
            self.owner = threading.get_ident()
            with h.lock:
                h.ocr_owners.append(self.owner)

        def extract(self, page, native, cancel):
            assert self.owner == threading.get_ident()
            with h.lock:
                h.ocr_calls.append((self, page.number))
                h.ocr_active += 1
                h.ocr_maximum = max(h.ocr_maximum, h.ocr_active)
            try:
                if h.ocr_hook:
                    h.ocr_hook(page.number)
                return [Block(f"o{page.number}", page.number, (20, 30, 120, 70), "Scanned phrase", kind="ocr")]
            finally:
                with h.lock:
                    h.ocr_active -= 1

    class ObservedExecutor(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            with h.lock:
                h.futures.append(future)
                h.future_maximum = max(h.future_maximum, sum(not f.done() for f in h.futures))
                if len(h.futures) >= 2:
                    h.two_submitted.set()
            return future

    def extract(document, index, ocr=None, cancel=None):
        check_cancel(cancel)
        with h.lock:
            h.extracted.append((index, document, threading.get_ident(), ocr))
        if h.extract_hook:
            return h.extract_hook(document, index, ocr, cancel)
        text = document[index].get_text().strip()
        blocks = [Block(f"b{index}", index, (40, 40, 500, 80), text)] if text else []
        if ocr is not None:
            blocks.extend(ocr.extract(document[index], blocks, cancel))
        return PageResult(index, blocks=blocks)

    def compose(document, result, destination, preflight=False):
        assert preflight is False
        assert result.blocks and all(result.translations.get(b.id) for b in result.blocks)
        with h.lock:
            h.composed.append((result.page, preflight))
            count = sum(page == result.page for page, _ in h.composed)
            assert any(doc is document and owner == threading.get_ident()
                       for _, doc, owner, _ in h.extracted)
        result.overflow = []
        if h.compose_hook:
            h.compose_hook(result, count)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(result.translations, ensure_ascii=False), encoding="utf-8")
        return list(result.warnings)

    def analyze(page, result, translator):
        h.visual.append(result.page)
        if h.vision_hook:
            h.vision_hook(result, translator)

    def review(result, translator, *, only_suspicious=False):
        assert only_suspicious is True
        suspicious = intelligence.suspicious_blocks(result, translator.settings.target_language)
        assert suspicious
        h.reviews.append([b.id for b in suspicious])
        for block in suspicious:
            result.translations[block.id] = "修复译文：" + block.text

    def repair(result, translator):
        assert all(item["reason"] == "原位置空间不足" for item in result.overflow)
        h.repairs.append([item["id"] for item in result.overflow])
        for item in result.overflow:
            result.translations[item["id"]] = "精简译文"

    monkeypatch.setattr(workers, "Translator", FakeTranslator)
    monkeypatch.setattr(workers, "LocalOCR", FakeOCR)
    monkeypatch.setattr(workers, "ThreadPoolExecutor", ObservedExecutor)
    monkeypatch.setattr(workers, "extract_page", extract)
    monkeypatch.setattr(workers, "compose_page", compose)
    monkeypatch.setattr(intelligence, "analyze_page", analyze)
    monkeypatch.setattr(intelligence, "review_translations", review)
    monkeypatch.setattr(intelligence, "repair_overflow", repair)

    def run(pages=None, force=False):
        worker = workers.TranslationWorker(str(h.source), list(range(h.count)) if pages is None else pages,
                                           h.settings, h.cancel, force=force)

        def ready(index, result, path):
            h.ready.append((index, result, path))
            if h.ready_hook:
                h.ready_hook(index, result)

        direct = Qt.ConnectionType.DirectConnection
        worker.progress.connect(lambda *args: h.progress.append(args), direct)
        worker.page_ready.connect(ready, direct)
        worker.finished.connect(lambda message: h.finished.append((message, h.active)), direct)
        worker.failed.connect(h.failed.append, direct)
        worker.run()
        assert not h.failed
        return worker

    h.run = run
    h.cache = lambda: workers.DocumentCache(workers.file_digest(h.source), h.settings)
    return h


def test_default_two_bounded_page_tasks_emit_out_of_order(pipeline):
    h = pipeline
    second_ready = threading.Event()

    def translate(translator, blocks):
        if blocks[0].page == 0:
            assert second_ready.wait(5), "Page one must not block delivery of page two"
        else:
            assert h.two_submitted.wait(5)
        return {block.id: "译文：" + block.text for block in blocks}

    h.translate_hook = translate
    h.ready_hook = lambda index, result: second_ready.set() if index == 1 else None
    h.run()
    assert h.maximum == h.future_maximum == 2
    assert len(h.futures) == len(h.translations) == len(h.translators) == h.count
    assert h.ready[0][0] == 1  # Completed pages need not wait for document order.
    assert len({id(doc) for _, doc, _, _ in h.extracted}) == h.count
    assert not h.visual and not h.reviews and not h.repairs and not h.ocr_owners
    assert len(h.composed) == h.count and not any(preflight for _, preflight in h.composed)
    contexts = [translator.document_context for translator in h.translators]
    assert all(context is contexts[0] for context in contexts)
    assert "Native source page 6" in contexts[0]["paper_text"]
    first = next(t for t in h.translators if t.page_context["page"] == 1)
    assert first.page_context["adjacent_pages"][0]["page"] == 2
    assert all(translator.cancel is h.cancel for translator in h.translators)
    values = [value for value, total, _ in h.progress]
    assert values == sorted(values) and values[-1] == h.count * 100
    assert all(0 <= value <= total == h.count * 100 for value, total, _ in h.progress)
    assert f"已处理 {h.count} / {h.count} 页" in h.progress[-1][2]
    for _, result, path in h.ready:
        assert result.state == "complete"
        assert json.loads(Path(path).read_text(encoding="utf-8")) == result.translations


@pytest.mark.parametrize("parallel", [1, 4])
def test_configured_parallelism_is_bounded(pipeline, parallel):
    h = pipeline
    h.settings = _PipelineSettings(base_url="http://localhost", model="offline", parallel_pages=parallel)
    barrier = threading.Barrier(parallel)

    def translate(translator, blocks):
        if blocks[0].page < parallel:
            barrier.wait(timeout=5)
        return {b.id: "译文：" + b.text for b in blocks}

    h.translate_hook = translate
    h.run()
    assert h.maximum == parallel
    assert h.future_maximum <= parallel
    assert all(result.state == "complete" for _, result, _ in h.ready)


def test_cached_pages_make_zero_calls_and_force_retranslates(pipeline):
    h = pipeline
    h.run()
    counts = (len(h.translators), len(h.translations), len(h.extracted), len(h.composed))
    h.run()
    assert counts == (len(h.translators), len(h.translations), len(h.extracted), len(h.composed))
    assert not h.visual and not h.reviews
    h.run(force=True)
    assert len(h.translations) == len(h.composed) == h.count * 2


def test_selected_page_context_still_contains_entire_native_paper(pipeline):
    h = pipeline
    h.run(pages=[2])
    context = h.translators[0].document_context
    assert context["context_version"] == 2 and context["pages_covered"] == 6
    assert all(f"Native source page {i}" in context["paper_text"] for i in range(1, 7))
    assert [p["page"] for p in h.translators[0].page_context["adjacent_pages"]] == [2, 4]
    assert len(h.translations) == 1


@pytest.mark.parametrize("defect", ["unchanged", "wrong_language", "missing"])
def test_only_suspicious_blocks_are_reviewed_once(pipeline, defect):
    h = pipeline

    def translate(translator, blocks):
        result = {b.id: "译文：" + b.text for b in blocks}
        for b in blocks:
            if b.page == 0:
                result[b.id] = {"unchanged": b.text, "wrong_language": "Different English text remains untranslated",
                                "missing": ""}[defect]
        return result

    h.translate_hook = translate
    h.run()
    assert h.reviews == [["b0"]]
    assert len(h.translations) == len(h.composed) == h.count
    assert all(result.state == "complete" for _, result, _ in h.ready)


def test_successful_pages_are_not_retried_with_a_failed_page(pipeline):
    h = pipeline

    def translate(translator, blocks):
        if blocks[0].page == 1:
            raise RuntimeError("local translation failure")
        return {b.id: "译文：" + b.text for b in blocks}

    h.translate_hook = translate
    h.run()
    assert h.cache().load(1) is None
    assert [result.page for _, result, _ in h.ready if result.state == "failed"] == [1]
    h.translate_hook = None
    h.run()
    assert len(h.translations) == h.count + 1
    assert len(h.composed) == h.count
    assert sum(blocks[0].page == 1 for _, blocks in h.translations) == 2
    assert h.cache().load(1).state == "complete"


def test_keep_reason_avoids_duplicate_review(pipeline):
    h = pipeline

    def translate(translator, blocks):
        for b in blocks:
            b.keep_reason = "机构名称保留官方拼写"
        return {b.id: b.text for b in blocks}

    h.translate_hook = translate
    h.run()
    assert not h.reviews
    assert all(result.state == "complete" for _, result, _ in h.ready)


def test_only_space_overflow_repairs_and_recomposes(pipeline):
    h = pipeline

    def overflow(result, count):
        if count == 1 and result.page in (0, 1):
            result.overflow = [{"id": result.blocks[0].id, "reason":
                                "原位置空间不足" if result.page == 0 else "保留复杂背景或邻接原始内容"}]

    h.compose_hook = overflow
    h.run()
    assert h.repairs == [["b0"]]
    assert sum(index == 0 for index, _ in h.composed) == 2
    assert all(sum(index == i for index, _ in h.composed) == 1 for i in range(1, h.count))
    assert len(h.translations) == h.count and not h.reviews


def test_scan_ocr_is_thread_local_and_capped_at_two(pipeline):
    h = pipeline
    h.make_source(count=4, blank=True)
    h.settings = _PipelineSettings(base_url="http://localhost", model="offline", parallel_pages=4, vision_enabled=False)
    barrier = threading.Barrier(2)
    h.ocr_hook = lambda index: barrier.wait(timeout=5)
    h.run()
    assert h.ocr_maximum == 2 and len(h.ocr_calls) == 4
    assert len(h.ocr_owners) == len(set(h.ocr_owners))
    assert not h.visual
    assert len(h.translations) == 4 and not h.reviews
    assert all(result.state == "complete" for _, result, _ in h.ready)


def test_visual_translations_are_not_sent_again(pipeline):
    h = pipeline
    h.make_source(count=1, blank=True)

    def visual(result, translator):
        assert not result.blocks
        block = Block("v0", 0, (20,30,120,70), "Scan source", kind="ocr")
        result.blocks.append(block)
        result.translations[block.id] = "视觉译文"

    h.vision_hook = visual
    h.run()
    assert h.visual == [0] and not h.translations and not h.reviews and not h.ocr_calls
    assert json.loads(Path(h.ready[0][2]).read_text(encoding="utf-8")) == {"v0": "视觉译文"}


@pytest.mark.parametrize("rescued", [True, False])
def test_ocr_failure_uses_vision_but_never_completes_empty_page(pipeline, rescued):
    h = pipeline
    h.make_source(count=1, blank=True)

    def fail_ocr(index):
        raise RuntimeError("offline OCR failed")

    def visual(result, translator):
        if rescued:
            block = Block("visual", 0, (20, 30, 120, 70), "Scan source", kind="ocr")
            result.blocks.append(block)
            result.translations[block.id] = "扫描译文"

    h.ocr_hook = fail_ocr
    h.vision_hook = visual
    h.run()
    assert h.visual == [0]
    assert len(h.translations) == 0
    _, result, path = h.ready[0]
    if rescued:
        assert result.state == "complete" and path and h.cache().load(0) is not None
    else:
        assert result.state == "failed" and not path and h.cache().load(0) is None
        assert not h.composed


def test_vision_failure_falls_back_to_one_local_ocr_pass(pipeline):
    h = pipeline
    h.make_source(count=1, blank=True)
    def unavailable(*args):
        raise RuntimeError('service does not support images')
    h.vision_hook = unavailable
    h.run()
    assert h.visual == [0] and len(h.ocr_calls) == 1 and len(h.translations) == 1
    assert h.ready[0][2] and h.ready[0][1].state == 'warning'


def test_invalid_translation_cannot_be_saved_as_success(pipeline, monkeypatch):
    h = pipeline
    h.translate_hook = lambda translator, blocks: {}
    monkeypatch.setattr(intelligence, "review_translations", lambda *args, **kwargs: None)
    h.run(pages=[0])
    assert h.ready[0][1].state == "failed" and not h.ready[0][2]
    assert not h.composed and h.cache().load(0) is None


def test_cancel_waits_for_active_steps_before_finished(pipeline):
    h = pipeline
    entered, release, ended = threading.Event(), threading.Event(), threading.Event()
    starts = []

    def translate(translator, blocks):
        with h.lock:
            starts.append(blocks[0].page)
            if len(starts) == 2:
                entered.set()
        assert release.wait(5)
        return {b.id: "译文：" + b.text for b in blocks}

    h.translate_hook = translate

    def run():
        try:
            h.run()
        finally:
            ended.set()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(5)
        h.cancel.set()
        assert not ended.wait(0.15)
        assert not h.finished and len(h.futures) == 2
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive() and h.active == 0
    assert h.finished and h.finished[-1][1] == 0 and "已停止" in h.finished[-1][0]
    assert len(starts) == 2 and not h.composed


def test_cancel_before_start_makes_no_calls(pipeline):
    h = pipeline
    h.cancel.set()
    h.run()
    assert not h.translators and not h.extracted and not h.futures
    assert "已停止" in h.finished[0][0]


def test_context_is_local_complete_and_reusable(tmp_path):
    translator = SimpleNamespace(cancel=threading.Event(),
                                 request_json=lambda *args: pytest.fail("No model call allowed"))
    path = tmp_path / "context.json"
    path.write_text(json.dumps({"context_version": 1, "summary": "obsolete model brief"}), encoding="utf-8")
    with fitz.open() as doc:
        doc.set_metadata({"title": "Full native source"})
        doc.new_page().insert_text((40, 60), "Beginning source paragraph.")
        doc.new_page()
        doc.new_page().insert_text((40, 60), "Last source paragraph, not an abstract.")
        result = build_context(doc, translator, path)
        assert result["context_version"] == 2 and result["paper_title"] == "Full native source"
        assert result["missing_native_pages"] == [2]
        assert "full native source" in result["basis"]
        for page, entry in zip(doc, result["page_index"]):
            assert result["paper_text"][entry["start"]:entry["end"]] == page.get_text(sort=True)
        assert build_context(doc, translator, path) == result
        doc[0].insert_text((40, 100), "New local source.")
        assert build_context(doc, translator, path, force=True) != result
        chunks = source_chunks(doc, limit=10)
        assert {entry["page"] for chunk in chunks for entry in chunk["pages"]} == {1, 2, 3}
        assert "Last source paragraph" in "".join(entry["text"] for chunk in chunks for entry in chunk["pages"])
