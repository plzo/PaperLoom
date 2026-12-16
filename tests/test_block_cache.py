"""Validated block cache avoids paying for correct text again after layout fixes."""
from dataclasses import replace
import json

from paperloom.models import Block,Settings
from paperloom.providers import Translator
from paperloom import block_cache


def test_successful_block_reused_with_new_id_and_force_can_bypass(monkeypatch):
    s=Settings(base_url='http://localhost',model='mock')
    calls=[]
    def respond(payload,*a,**kw):
        values=json.loads(payload)['items'];calls.append(values)
        return json.dumps({'translations':[{'id':v['id'],'text':'准确的完整译文。'} for v in values]})
    monkeypatch.setattr(Translator,'_openai',lambda self,*a,**kw:respond(*a,**kw))
    first=Translator(s)
    assert first.translate([Block('old',0,(0,0,50,20),'Source paragraph.')])=={'old':'准确的完整译文。'}
    second=Translator(s)
    assert second.translate([Block('new',0,(0,0,60,30),'Source paragraph.')])=={'new':'准确的完整译文。'}
    assert len(calls)==1
    second.force=True
    second.translate([Block('new',0,(0,0,60,30),'Source paragraph.')])
    assert len(calls)==2


def test_uncertain_original_not_cached_and_language_context_isolated():
    s=Settings(base_url='http://localhost',model='mock')
    block=Block('a',0,(0,0,50,20),'Keep this sentence.')
    block_cache.put(s,block,{},block.text)
    assert block_cache.get(s,block,{}) is None
    block_cache.put(s,block,{'paper':'one'},'完整译文。')
    assert block_cache.get(s,block,{'paper':'one'})['text']=='完整译文。'
    assert block_cache.get(s,block,{'paper':'two'}) is None
    assert block_cache.get(replace(s,target_language='日本語'),block,{'paper':'one'}) is None
