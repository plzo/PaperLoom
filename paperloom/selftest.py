"""Offline release smoke test. Uses synthetic input only; never reads credentials."""
from __future__ import annotations
import json
from pathlib import Path


def run(output: str) -> int:
    import pymupdf as fitz
    from PIL import Image, ImageDraw
    from .models import Settings
    from .pdf_engine import LocalOCR, compose_page, extract_page
    from .notes import NoteStore, export_annotated_pdf
    from . import storage
    from .usage import get_ledger
    target=Path(output).resolve()
    target.mkdir(parents=True,exist_ok=True)
    data=target/"isolated-data"
    data.mkdir(exist_ok=True)
    storage.data_root=lambda:data
    source=target/"synthetic.pdf"
    with fitz.open() as doc:
        page=doc.new_page(width=595,height=842)
        page.insert_text((50,80),"Academic translation smoke test",fontsize=18)
        page.insert_text((50,120),"A complete paragraph should remain readable.",fontsize=12)
        image=Image.new("RGB",(800,130),"white")
        ImageDraw.Draw(image).text((20,25),"Input Embedding",font_size=54,fill="black")
        from io import BytesIO
        buffer=BytesIO();image.save(buffer,format="PNG")
        page.insert_image(fitz.Rect(50,180,450,245),stream=buffer.getvalue())
        doc.save(source)
    with fitz.open(source) as doc:
        result=extract_page(doc,0,LocalOCR())
        assert any(block.kind=="ocr" for block in result.blocks),"Bundled OCR did not find image text"
        result.translations={b.id:("输入嵌入" if b.kind=="ocr" else "中文论文排版应保持清晰、完整和美观。") for b in result.blocks}
        compose_page(doc,result,target/"translated.pdf")
    with fitz.open(target/"translated.pdf") as doc:
        text=''.join(p.get_text() for p in doc)
        assert "中文论文排版" in text and "输入嵌入" in text,"Font or page output failed"
        doc[0].get_pixmap().save(target/"translated.png")
    # Exercise exact source-font/GID math rendering in frozen builds too.
    math_source=target/'math-source.pdf'
    with fitz.open() as doc:
        page=doc.new_page();page.insert_text((50,80),'The value is x and stays exact.',fontname='tiro',fontsize=12)
        xref=page.get_fonts()[0][0];doc.xref_set_key(xref,'BaseFont','/CMMI10')
        doc.save(math_source)
    with fitz.open(math_source) as doc:
        result_math=extract_page(doc,0)
        assert all(m['png'] for b in result_math.blocks for m in b.inline_math)
    store=NoteStore(storage.file_digest(source))
    store.add(0,(50,65,300,88),text="本机发布验证笔记",kind="highlight")
    export_annotated_pdf(source,target/"annotated.pdf",store.list())
    assert get_ledger().summary()["requests"]==0
    report={"status":"passed","ocr_blocks":sum(b.kind=="ocr" for b in result.blocks),
            "font_output_bytes":(target/"translated.pdf").stat().st_size,"notes":len(store.list()),
            "network_requests":0,"scope":"synthetic PDF, bundled OCR, serif font subset, notes and sqlite ledger"}
    (target/"result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    return 0
