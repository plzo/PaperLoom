"""Regression cases for coherent prose units, not line-shaped fragments."""
import pymupdf as fitz
from paperloom.pdf_engine import extract_page,normalize_prose
from paperloom.models import Block,PageResult
from paperloom.intelligence import suspicious_blocks,review_translations


def test_same_baseline_leadin_and_indented_first_line_stay_one_paragraph():
    with fitz.open() as doc:
        page=doc.new_page(width=600,height=800)
        page.insert_text((50,100),'Encoder:',fontname='hebo',fontsize=10)
        page.insert_text((105,100),'Each layer has two',fontsize=10)
        page.insert_text((50,111),'sub-layers. The first is self-attention.',fontsize=10)
        result=extract_page(doc,0)
        assert len(result.blocks)==1
        assert result.blocks[0].text=='Encoder: Each layer has two sub-layers. The first is self-attention.'


def test_centered_short_last_line_does_not_split_sentence():
    with fitz.open() as doc:
        page=doc.new_page(width=600,height=800)
        page.insert_text((120,100),'This permission applies only to journalistic or',fontsize=10)
        page.insert_text((250,111),'scholarly works.',fontsize=10)
        result=extract_page(doc,0)
        assert len(result.blocks)==1
        assert result.blocks[0].text.endswith('or scholarly works.')


def test_compound_words_survive_line_joining():
    assert normalize_prose('self-\nattention and trans-\nduction with position-\nwise layers')=='self-attention and transduction with position-wise layers'


def test_suspect_review_does_not_retranslate_valid_chinese(monkeypatch):
    from paperloom.models import Settings
    from paperloom.providers import Translator
    blocks=[Block('good',0,(0,0,50,20),'A complete sentence.'),Block('bad',0,(0,30,50,50),'Untranslated sentence.')]
    result=PageResult(0,blocks=blocks,translations={'good':'完整的中文句子。','bad':'Untranslated sentence.'})
    assert [b.id for b in suspicious_blocks(result,'简体中文')]==['bad']
    translator=Translator(Settings(base_url='http://localhost',model='test'))
    requests=[]
    def request(payload,*args):
        requests.append(payload)
        return {'reviews':[{'id':'bad','action':'translate','text':'补译的句子。','reason':''}]}
    monkeypatch.setattr(translator,'request_json',request)
    review_translations(result,translator,only_suspicious=True)
    assert len(requests)==1 and [b['id'] for b in requests[0]['items']]==['bad']
    assert result.translations['good']=='完整的中文句子。'


def test_partial_response_retries_only_missing_blocks(monkeypatch):
    import json
    from paperloom.models import Settings
    from paperloom.providers import Translator
    translator=Translator(Settings(base_url='http://localhost',model='test'))
    seen=[]
    def response(payload,*args,**kwargs):
        ids=[b['id'] for b in json.loads(payload.split('\nRepair only')[0])['items']]
        seen.append(ids)
        if len(seen)==1:
            return json.dumps({'translations':[{'id':'a','text':'第一段完整译文。'}]})
        return json.dumps({'translations':[{'id':'b','text':'第二段补全译文。'}]})
    monkeypatch.setattr(translator,'_openai',response)
    blocks=[Block('a',0,(0,0,100,20),'First paragraph.'),Block('b',0,(0,30,100,50),'Second paragraph.')]
    assert translator.translate(blocks)=={'a':'第一段完整译文。','b':'第二段补全译文。'}
    assert seen==[['a','b'],['b']]
