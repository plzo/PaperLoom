import json
import pymupdf as fitz
import pytest

from paperloom.document_context import source_chunks, build_context
from paperloom.models import Block, PageResult, Settings
from paperloom.intelligence import review_translations
from paperloom.providers import Translator, TranslationError


def test_source_chunks_cover_all_text_without_truncation():
    with fitz.open() as doc:
        for i in range(3):
            p=doc.new_page()
            p.insert_text((40,60),f"Paper section {i}.")
        chunks=source_chunks(doc,limit=20)
        assert {p['page'] for c in chunks for p in c['pages']}=={1,2,3}
        combined=''.join(p['text'] for c in chunks for p in c['pages'])
        assert all(f"section {i}" in combined for i in range(3))


def test_context_saved_and_reused(tmp_path,monkeypatch):
    translator=Translator(Settings(base_url='http://localhost',model='test'))
    def forbidden(*args, **kwargs):
        pytest.fail('整理全文不应额外请求模型')
    monkeypatch.setattr(translator,'request_json',forbidden)
    with fitz.open() as doc:
        doc.new_page().insert_text((40,60),'Attention paper.')
        path=tmp_path/'context.json'
        first=build_context(doc,translator,path)
        second=build_context(doc,translator,path)
        assert first == second
        assert first['pages_covered']==1
        assert 'Attention paper.' in first['paper_text']
        assert first['context_version']==2


def test_unchanged_source_requires_explicit_keep_reason(monkeypatch):
    translator=Translator(Settings(base_url='http://localhost',model='test'))
    result=PageResult(0,blocks=[Block('a',0,(0,0,100,30),'OpenAI')],translations={'a':'OpenAI'})
    monkeypatch.setattr(translator,'request_json',lambda *args:{'reviews':[{'id':'a','action':'keep','text':'OpenAI','reason':'机构专名保留官方拼写'}]})
    review_translations(result,translator)
    assert '机构' in result.blocks[0].keep_reason
    monkeypatch.setattr(translator,'request_json',lambda *args:{'reviews':[{'id':'a','action':'translate','text':'OpenAI','reason':''}]})
    with pytest.raises(TranslationError):
        review_translations(result,translator)


def test_inline_formula_tokens_must_survive_review(monkeypatch):
    translator=Translator(Settings(base_url='http://localhost',model='test'))
    block=Block('a',0,(0,0,100,30),'The value is [[M0]].',inline_math=[{'token':'[[M0]]'}])
    result=PageResult(0,blocks=[block],translations={'a':'数值。'})
    monkeypatch.setattr(translator,'request_json',lambda *args:{'reviews':[{'id':'a','action':'translate','text':'数值。','reason':''}]})
    with pytest.raises(TranslationError):
        review_translations(result,translator)
    monkeypatch.setattr(translator,'request_json',lambda *args:{'reviews':[{'id':'a','action':'translate','text':'数值为 [[M0]]。','reason':''}]})
    review_translations(result,translator)
    assert '[[M0]]' in result.translations['a']
