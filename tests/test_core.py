"""Durable regression tests for layout safety, provider contracts and local storage."""
from dataclasses import replace
from pathlib import Path
import threading

import pymupdf as fitz
import pytest

from paperloom.models import Block, PageResult, Settings
from paperloom.pdf_engine import Cancelled, compose_page, export_pdf, extract_page, needs_translation
from paperloom.providers import TranslationError, Translator, parse_response
from paperloom.storage import DocumentCache, _dpapi, parse_pages


def test_page_ranges():
    assert parse_pages("1-3,5,2", 6) == [0, 1, 2, 4]
    assert parse_pages("", 2) == [0, 1]
    for value in ("0", "3-1", "1-9", "bad", "1,", "1-2-3"):
        with pytest.raises(ValueError):
            parse_pages(value, 6)


def test_key_not_in_fingerprint_or_repr():
    settings = Settings(api_key="secret", model="model")
    assert settings.fingerprint() == replace(settings, api_key="other").fingerprint()
    assert "secret" not in repr(settings)
    assert settings.fingerprint() != replace(settings, target_language="English").fingerprint()


def test_endpoint_security():
    for url in ("http://evil.example/v1", "https://key:pass@example.com", "https://example.com?api_key=s", "file:///test"):
        with pytest.raises(ValueError):
            Settings(base_url=url, model="test", api_key="x").validate()
    Settings(base_url="http://127.0.0.1:9999/v1", model="local").validate()


def test_strict_provider_response():
    blocks = [Block("a", 0, (0, 0, 100, 50), "Hello")]
    assert parse_response('{"translations":[{"id":"a","text":"你好"}]}', blocks) == {"a": "你好"}
    for text in ('{"translations":[]}', '{"translations":[{"id":"b","text":"x"}]}',
                 '{"translations":[{"id":"a","text":""}]}',
                 '{"translations":[{"id":"a","text":"x"},{"id":"a","text":"y"}]}', 'bad'):
        with pytest.raises(TranslationError):
            parse_response(text, blocks)


def test_formula_filter():
    assert needs_translation("Multi-Head Attention")
    assert needs_translation("This is an academic paragraph.")
    assert not needs_translation("1234")
    assert not needs_translation("x = α + β")
    assert not needs_translation("https://example.org/paper")


def make_pdf(path: Path):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((40, 70), "Attention Is All You Need", fontsize=16)
        page.insert_textbox(fitz.Rect(40, 100, 240, 170), "This is the first column. A translation should keep the original figures and equations.", fontsize=11)
        page.insert_text((290, 115), "Second column text", fontsize=10)
        page.draw_rect(fitz.Rect(40, 250, 450, 400), color=(0, 0.5, 0.5))
        page.insert_text((50, 300), "x = 1 + 2", fontsize=12)
        doc.set_toc([[1, "Introduction", 1]])
        doc.save(path)


def test_translate_compose_preserves_source_and_vectors(tmp_path):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    original = source.read_bytes()
    with fitz.open(source) as doc:
        result = extract_page(doc, 0)
        assert len(result.blocks) >= 3
        result.translations = {b.id: "注意力机制与学术论文翻译。" for b in result.blocks}
        output = tmp_path / "translated.pdf"
        compose_page(doc, result, output)
    assert source.read_bytes() == original
    with fitz.open(output) as doc:
        text = doc[0].get_text()
        assert "注意力" in text
        assert "Attention Is All" not in text
        assert "x = 1 + 2" in text
        assert doc[0].get_drawings()
    exported = tmp_path / "export.pdf"
    export_pdf(str(source), {0: output}, str(exported))
    with fitz.open(exported) as doc:
        assert doc.get_toc()[0][1] == "Introduction"
    with pytest.raises(ValueError):
        export_pdf(str(source), {}, str(source))


def test_overflow_has_complete_appendix_not_silent_loss(tmp_path):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    with fitz.open(source) as doc:
        block = Block("tiny", 0, (10, 10, 14, 14), "tiny", 10)
        result = PageResult(0, blocks=[block], translations={"tiny": "这是一段必须完整保留的译文。" * 40})
        output = tmp_path / "translated.pdf"
        compose_page(doc, result, output)
        assert result.overflow
    with fitz.open(output) as doc:
        assert len(doc) > 1
        assert "必须完整保留" in doc[1].get_text()


def test_cancel_export_does_not_replace_existing_file(tmp_path):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    output = tmp_path / "existing.pdf"
    output.write_bytes(b"existing file")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        export_pdf(str(source), {}, str(output), cancel)
    assert output.read_bytes() == b"existing file"


def test_cache_requires_pdf_and_matching_settings(tmp_path, monkeypatch):
    monkeypatch.setattr("paperloom.storage.data_root", lambda: tmp_path)
    settings = Settings(model="test")
    cache = DocumentCache("sha256", settings)
    result = PageResult(0, state="complete")
    cache.save(result)
    assert cache.load(0) is None
    make_pdf(cache.page_pdf(0))
    assert cache.load(0).state == "complete"
    assert DocumentCache("sha256", replace(settings, model="another")).load(0) is None


def test_windows_dpapi_roundtrip():
    import sys
    if sys.platform != "win32":
        pytest.skip("Windows-only DPAPI")
    encrypted = _dpapi(b"test-api-key", True)
    assert b"test-api-key" not in encrypted
    assert _dpapi(encrypted, False) == b"test-api-key"
