"""Native extraction accuracy against real fraction and Computer Modern papers."""
from pathlib import Path
import base64
import pymupdf as fitz

from paperloom.pdf_engine import extract_page,compose_page
from paperloom.models import Block,PageResult

ROOT=Path(__file__).resolve().parents[1]


def test_attention_page4_mathematical_prose_is_not_split_or_silently_protected():
    with fitz.open(ROOT/'paper/Attention Is All You Need.pdf') as doc:
        result=extract_page(doc,3)
        query=next(b for b in result.blocks if b.text.startswith('We call our particular'))
        assert 'query with all keys' in query.text and 'weights on the values.' in query.text
        assert len(query.inline_math)==3
        additive=next(b for b in result.blocks if b.text.startswith('The two most commonly'))
        assert 'a single hidden layer' in additive.text and 'matrix multiplication code.' in additive.text
        footnote=next(b for b in result.blocks if 'To illustrate why' in b.text)
        assert 'has mean' in footnote.text and 'variance' in footnote.text
        assert any('i' in m['source'] and '=' in m['source'] for m in footnote.inline_math)
        for b in result.blocks:
            assert len({m['token'] for m in b.inline_math})==len(b.inline_math)


def test_detr_computer_modern_math_does_not_swallow_prose():
    with fitz.open(ROOT/'paper/End-to-End Object Detection with Transformers.pdf') as doc:
        result=extract_page(doc,4)
        text=' '.join(b.text for b in result.blocks)
        assert 'DETR infers a fixed-size set' in text
        assert 'Hungarian algorithm' in text
        assert 'pair-wise matching cost' in text
        assert 'down-weight the log-probability' in text
        formulas=' '.join(m['source'] for b in result.blocks for m in b.inline_math)
        assert 'is a pair-wise' not in formulas
        assert 'where' not in formulas


def test_appendix_restores_inline_objects_not_internal_tokens(tmp_path):
    with fitz.open() as doc:
        page=doc.new_page()
        page.insert_text((40,60),'x + y',fontsize=12)
        png=page.get_pixmap(clip=fitz.Rect(40,47,80,64),alpha=True).tobytes('png')
        block=Block('a',0,(40,47,200,80),'Formula [[M0]] remains.',placement='appendix',
                    inline_math=[{'token':'[[M0]]','source':'x+y','png':base64.b64encode(png).decode(),'width':40,'height':17}])
        result=PageResult(0,blocks=[block],translations={'a':'公式 [[M0]] 应完整保留。'})
        output=tmp_path/'appendix.pdf'
        compose_page(doc,result,output)
        with fitz.open(output) as saved:
            assert len(saved)>1
            assert '[[M0]]' not in ''.join(p.get_text() for p in saved)
            assert '完整保留' in saved[1].get_text()
            assert saved[1].get_images()


def test_af2s3net_math_tokens_unique_after_continuation_merge():
    with fitz.open(ROOT/'paper/Voxel-2021-CVPR-AF2S3Net.skit.no1.pdf') as doc:
        for index in (3,4,5,6,8):
            for b in extract_page(doc,index).blocks:
                tokens=[m['token'] for m in b.inline_math]
                assert len(tokens)==len(set(tokens)),(index,b.id,tokens)


def test_pass_at_k_and_equality_table_fields_are_prose_not_email_or_formula():
    from paperloom.pdf_engine import needs_translation
    assert needs_translation('pass@k on matched subsets. Table 15 reports pass@1 and pass@2.')
    with fitz.open(ROOT/'paper/Harness or Model Isolating the Harness Effect in Agentic.pdf') as doc:
        text=' '.join(b.text for b in extract_page(doc,4).blocks)
        assert 'Repeats' in text and 'timeout = fail' in text and 'Ceiling' in text


def test_math_image_cannot_include_foreign_english_from_union_rectangle():
    with fitz.open(ROOT/'paper/Voxel-2021-CVPR-AF2S3Net.skit.no1.pdf') as doc:
        result=extract_page(doc,4)
        selected=[m for b in result.blocks for m in b.inline_math if 'MLGA' in m['source'] or 'mIoU' in m['source']]
        assert selected
        for formula in selected:
            assert formula['width'] < 160


def test_negative_exponent_sign_not_filtered_as_pure_numeric_symbol():
    with fitz.open(ROOT/'paper/End-to-End Object Detection with Transformers.pdf') as doc:
        result=extract_page(doc,22)
        backbone=next(b for b in result.blocks if b.text.startswith('Backbone'))
        transformer=next(b for b in result.blocks if b.text.startswith('Transformer'))
        assert any('−5' in o['source'] for o in backbone.inline_math)
        assert any('−4' in o['source'] for o in transformer.inline_math)


def test_detr_code_assignments_are_not_reflowed_into_paragraphs():
    with fitz.open(ROOT/'paper/End-to-End Object Detection with Transformers.pdf') as doc:
        blocks=extract_page(doc,25).blocks
        assert not any('self.conv =' in b.text or 'self.transformer =' in b.text for b in blocks)
