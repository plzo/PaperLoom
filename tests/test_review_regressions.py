"""Regression tests from independent correctness verification."""
import threading
import pymupdf as fitz
import pytest

from paperloom.models import Block, PageResult, Settings
from paperloom.pdf_engine import compose_page, extract_page
from paperloom.intelligence import analyze_page
from paperloom.providers import Translator


@pytest.mark.parametrize("length", [1, 1601])
def test_appendix_always_consumes_short_tail(tmp_path, length):
    with fitz.open() as doc:
        doc.new_page()
        block = Block("a", 0, (40, 40, 80, 60), "English", placement="appendix")
        result = PageResult(0, blocks=[block], translations={"a": "甲" * length})
        output = tmp_path / "appendix.pdf"
        compose_page(doc, result, output)
        with fitz.open(output) as out:
            assert sum(p.get_text().count("甲") for p in out) == length


def test_tightly_adjacent_formula_survives_redaction(tmp_path):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 100), "Ordinary prose paragraph", fontsize=12)
        page.insert_text((40, 114), "x = 1 + 2", fontsize=12)
        result = extract_page(doc, 0)
        result.translations = {b.id: "OK" for b in result.blocks}
        output = tmp_path / "adjacent.pdf"
        compose_page(doc, result, output)
        with fitz.open(output) as out:
            assert "x = 1 + 2" in out[0].get_text()


def test_vision_cannot_paint_over_native_formula(tmp_path, monkeypatch):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((40, 100), "x = 1 + 2", fontsize=12)
        result = extract_page(doc, 0)
        translator = Translator(Settings(base_url="http://localhost", model="test"))
        response = {"regions": [{"bbox": [38, 86, 130, 104], "source": "Input", "translation": "输入", "background": [1,1,1], "placement": "overlay"}],
                    "formulas": [{"bbox": [38,86,130,104], "latex":"x=1+2"}], "ocr_corrections": []}
        monkeypatch.setattr(translator, "request_json", lambda *args: response)
        analyze_page(page, result, translator)
        assert result.blocks[0].placement == "appendix"
        output = tmp_path / "protected.pdf"
        compose_page(doc, result, output)
        with fitz.open(output) as out:
            assert "x = 1 + 2" in out[0].get_text()
            assert "输入" in out[1].get_text()


def test_rotated_page_uses_one_coordinate_system(tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((40, 600), "This page is rotated.", fontsize=12)
        page.set_rotation(90)
        before = page.get_pixmap().samples
        result = extract_page(doc, 0)
        assert doc[0].rotation == 0
        assert doc[0].get_pixmap().samples == before
        result.translations = {b.id: "旋转页也应显示完整译文。" for b in result.blocks}
        output = tmp_path / "rotated.pdf"
        compose_page(doc, result, output)
        with fitz.open(output) as out:
            assert "旋转页" in out[0].get_text()
        assert not result.overflow


def test_short_appendix_labels_share_a_page(tmp_path):
    with fitz.open() as doc:
        doc.new_page()
        blocks = [Block(str(i), 0, (40, 40+i*20, 90, 50+i*20), "Input", placement="appendix") for i in range(14)]
        result = PageResult(0, blocks=blocks, translations={b.id: "输入" for b in blocks})
        output = tmp_path / "labels.pdf"
        compose_page(doc, result, output)
        with fitz.open(output) as out:
            assert len(out) <= 3
            assert sum(p.get_text().count("输入") for p in out) == 14


def test_computer_modern_roman_prose_is_not_formula():
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 80), "An ordinary academic paragraph about experimental results.", fontname="tiro", fontsize=12)
        doc.xref_set_key(page.get_fonts()[0][0], "BaseFont", "/CMR10")
        data = doc.tobytes()
    with fitz.open(stream=data, filetype="pdf") as doc:
        result = extract_page(doc, 0)
        assert any("ordinary academic" in block.text for block in result.blocks)


def test_export_preserves_internal_links(tmp_path):
    from paperloom.pdf_engine import export_pdf
    source = tmp_path / "links.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.new_page()
        doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(10,10,80,30), "page":1, "to":fitz.Point(0,0)})
        doc.save(source)
    target = tmp_path / "export.pdf"
    export_pdf(str(source), {}, str(target))
    with fitz.open(target) as doc:
        assert doc[0].get_links()[0]["page"] == 1


def test_non_latin_source_can_be_translated():
    from paperloom.pdf_engine import needs_translation
    assert needs_translation("这是需要翻译的中文论文段落。")
    assert needs_translation("これは日本語の文章です。")
    assert not needs_translation("x = α + β")
