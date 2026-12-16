import pymupdf as fitz

from paperloom.pdf_engine import compose_page, extract_page


def test_table_cells_are_independently_translated_and_rules_remain(tmp_path):
    source = fitz.open()
    page = source.new_page(width=500, height=500)
    for x in (40, 220, 400):
        page.draw_line((x, 40), (x, 160))
    for y in (40, 80, 120, 160):
        page.draw_line((40, y), (400, y))
    for text, point in [("Model", (50, 65)), ("Accuracy", (230, 65)), ("Baseline", (50, 105)),
                        ("85.2", (230, 105)), ("Transformer", (50, 145)), ("91.4", (230, 145))]:
        page.insert_text(point, text, fontsize=10)
    result = extract_page(source, 0)
    assert any(b.kind == "table" and b.text == "Accuracy" for b in result.blocks)
    translations = {"Model": "模型", "Accuracy": "准确率", "Baseline": "基线", "Transformer": "变换器"}
    result.translations = {b.id: translations.get(b.text, b.text) for b in result.blocks}
    target = tmp_path / "table.pdf"
    original_lines = len(page.get_drawings())
    compose_page(source, result, target)
    with fitz.open(target) as out:
        text = out[0].get_text()
        assert all(v in text for v in translations.values())
        assert "85.2" in text and "91.4" in text
        assert len(out[0].get_drawings()) >= original_lines
    source.close()


def test_math_adjacent_to_paragraph_is_not_erased(tmp_path):
    with fitz.open() as source:
        page = source.new_page(width=400, height=400)
        page.insert_text((40, 50), "We compute the following expression:", fontsize=10)
        page.insert_text((40, 65), "x = 1 + 2", fontsize=10)
        page.insert_text((40, 80), "The final result is shown above.", fontsize=10)
        result = extract_page(source, 0)
        result.translations = {b.id: "根据公式计算得到结果。" for b in result.blocks}
        target = tmp_path / "math.pdf"
        compose_page(source, result, target)
        with fitz.open(target) as out:
            assert "x = 1 + 2" in out[0].get_text()


def test_cjk_fonts_are_subset_and_deduplicated(tmp_path):
    from paperloom.models import Block, PageResult
    with fitz.open() as source:
        source.new_page(width=500, height=700)
        blocks = [Block(f"b{i}", 0, (40, 40+i*28, 400, 64+i*28), "English text", 11) for i in range(12)]
        result = PageResult(0, blocks=blocks, translations={b.id: "中文字体应去重并使用子集。" for b in blocks})
        target = tmp_path / "fonts.pdf"
        compose_page(source, result, target)
        assert target.stat().st_size < 1_000_000
        with fitz.open(target) as out:
            assert out[0].get_text().count("中文字体") == 12


def test_superscript_does_not_determine_paragraph_font_size():
    with fitz.open() as source:
        page = source.new_page(width=500, height=700)
        page.insert_text((40, 47), "1", fontsize=5)
        page.insert_text((44, 50), "This is the complete footnote sentence.", fontsize=10)
        result = extract_page(source, 0)
        block = next(b for b in result.blocks if "footnote" in b.text)
        assert block.font_size == 10
