"""Render selected math glyphs with their embedded source fonts, without source prose."""
from __future__ import annotations
from collections import OrderedDict
import threading
import pymupdf as fitz

_FONT_BUFFERS=OrderedDict()
_FONT_LOCK=threading.Lock()


def _font_bytes(document,xref):
    # Immutable font bytes are safe to reuse; MuPDF Font objects remain local.
    from pathlib import Path
    source=Path(document.name) if document.name else None
    stamp=(source.stat().st_mtime_ns,source.stat().st_size) if source and source.is_file() else (id(document),document.xref_length())
    key=(document.name,stamp,xref)
    with _FONT_LOCK:
        value=_FONT_BUFFERS.get(key)
        if value is None:
            value=document.extract_font(xref)[-1]
            _FONT_BUFFERS[key]=value
            while len(_FONT_BUFFERS)>64:_FONT_BUFFERS.popitem(last=False)
        else:_FONT_BUFFERS.move_to_end(key)
        return value


def math_image(page,spans,clip,paths,trace_index=None):
    mapping={item[3].split('+')[-1]:item[0] for item in page.get_fonts(full=True)}
    target=fitz.open()
    try:
        sheet=target.new_page(width=page.rect.width,height=page.rect.height)
        fonts={}
        for span in spans:
            name=span['font'].split('+')[-1]
            if name not in fonts:
                xref=mapping.get(name)
                if xref is None:raise ValueError('Missing original math font '+name)
                data=_font_bytes(page.parent,xref)
                fonts[name]=fitz.Font(fontbuffer=data)
            writer=fitz.TextWriter(sheet.rect)
            chars=span.get('chars')
            if not chars:raise ValueError('Math rendering requires exact character positions')
            for char in chars:
                if char['c'].strip():
                    exact=(trace_index or {}).get((name,round(char['origin'][0],2),round(char['origin'][1],2)))
                    if exact:
                        ucs,gid,origin=exact
                        matrix=fitz.mupdf.FzMatrix(span['size'],0,0,span['size'],origin[0],sheet.rect.height-origin[1])
                        fitz.mupdf.fz_show_glyph(writer.this,fonts[name].this,matrix,gid,ucs,0,0,0,0)
                    else:
                        writer.append(char['origin'],char['c'],font=fonts[name],fontsize=span['size'])
            writer.write_text(sheet)
        for vector in paths:
            r=fitz.Rect(vector)
            sheet.draw_line(r.tl,r.br,color=(0,0,0),width=.35)
        pix=sheet.get_pixmap(matrix=fitz.Matrix(4,4),clip=clip,alpha=True)
        from PIL import Image
        from io import BytesIO
        image=Image.frombytes('RGBA',(pix.width,pix.height),pix.samples)
        # Crop away unused rectangular whitespace for wrapped formulas, keeping
        # each connected mathematical cluster in its original source order.
        components=[]
        for span in spans:
            r=fitz.Rect(span['bbox'])
            if components:
                previous=components[-1]
                gap=max(0,max(r.x0-previous.x1,previous.x0-r.x1))
                if gap<4 and abs(r.y0-previous.y0)<max(r.height,previous.height)*1.8:
                    components[-1]|=r;continue
            components.append(r)
        if len(components)>1:
            strips=[]
            for r in components:
                r&=clip
                box=(max(0,round(r.x0*4-pix.x)),max(0,round(r.y0*4-pix.y)),min(pix.width,round(r.x1*4-pix.x)+1),min(pix.height,round(r.y1*4-pix.y)+1))
                if box[2]>box[0] and box[3]>box[1]:strips.append(image.crop(box))
            if strips:
                packed=Image.new('RGBA',(sum(s.width for s in strips)+3*(len(strips)-1),max(s.height for s in strips)),(0,0,0,0))
                x=0
                for strip in strips:
                    packed.alpha_composite(strip,(x,packed.height-strip.height));x+=strip.width+3
                image=packed
        data=BytesIO();image.save(data,format='PNG')
        return data.getvalue(),image.width/4,image.height/4
    finally:target.close()
