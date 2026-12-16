"""Dense result-table numeric positions must remain original, not flow into prose."""
from pathlib import Path
import pymupdf as fitz
from paperloom.pdf_engine import extract_page,compose_page

ROOT=Path(__file__).resolve().parents[1]


def test_kpconv_result_rows_only_translate_method_cells(tmp_path):
    source=next((ROOT/'paper').glob('Pointconv*.pdf'))
    with fitz.open(source) as doc:
        result=extract_page(doc,6)
        rigid=next(b for b in result.blocks if b.text=='KPConv rigid')
        deform=next(b for b in result.blocks if b.text=='KPConv deform')
        assert rigid.kind==deform.kind=='table'
        assert not any('68.6 74.6' in b.text for b in result.blocks)
        original=[(word[4],tuple(word[:4])) for word in doc[6].get_text('words') if word[4] in ('68.6','74.6','65.4','72.3')]
        result.translations={b.id:('KPConv刚性' if b.text=='KPConv rigid' else 'KPConv可变形' if b.text=='KPConv deform' else b.text) for b in result.blocks}
        output=tmp_path/'table.pdf';compose_page(doc,result,output)
    with fitz.open(output) as translated:
        after=[(word[4],tuple(word[:4])) for word in translated[0].get_text('words') if word[4] in ('68.6','74.6','65.4','72.3')]
        assert after==original


def test_glip_dense_rows_do_not_translate_or_move_numeric_results():
    with fitz.open(ROOT/'paper/Grounded Language-Image Pre-training.pdf') as doc:
        for page in (18,19):
            result=extract_page(doc,page)
            assert any(b.text=='Linear' for b in result.blocks)
            assert not any('48.2' in b.text or '31.7' in b.text for b in result.blocks)
            assert any(b.text=='PascalVOC' for b in result.blocks)
