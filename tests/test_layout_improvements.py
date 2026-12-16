import time
import pymupdf as fitz

from paperloom.pdf_engine import extract_page


def test_native_prose_skips_unneeded_neural_ocr():
    class MustNotRun:
        def extract(self,*args):
            raise AssertionError("Pure native prose does not need page OCR")
    with fitz.open() as doc:
        page=doc.new_page()
        page.insert_textbox(fitz.Rect(40,40,500,300),'A complete native academic paragraph with sufficient text content. '*4,fontsize=11)
        result=extract_page(doc,0,MustNotRun())
        assert result.blocks


def test_inline_math_reflows_with_its_complete_sentence(tmp_path):
    import base64
    from paperloom.models import Block,PageResult
    from paperloom.pdf_engine import compose_page
    with fitz.open() as doc:
        page=doc.new_page()
        page.insert_text((40,60),'x = 1 + 2',fontsize=12)
        bbox=(40,48,100,63)
        png=page.get_pixmap(matrix=fitz.Matrix(3,3),clip=fitz.Rect(bbox),alpha=True).tobytes('png')
        block=Block('a',0,(40,48,420,100),'The value is [[M0]] and this completes the sentence.',12,
                    erase_boxes=[bbox],inline_math=[{'token':'[[M0]]','source':'x = 1 + 2','png':base64.b64encode(png).decode(),'width':60,'height':15}])
        result=PageResult(0,blocks=[block],translations={'a':'数值为 [[M0]]，该结果完成了整个句子的说明。'})
        output=tmp_path/'inline.pdf'
        compose_page(doc,result,output)
        with fitz.open(output) as translated:
            text=translated[0].get_text()
            assert '数值为' in text and '整个句子' in text and '[[M0]]' not in text
            assert translated[0].get_images()
        assert not result.overflow
