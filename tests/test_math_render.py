"""Render translated PDF preserves source glyph identity for math symbols."""
from pathlib import Path
import base64
import pymupdf as fitz
from PIL import Image
from io import BytesIO
import numpy as np
from paperloom.math_render import math_image

ROOT=Path(__file__).resolve().parents[1]


def test_sum_glyph_render_uses_original_glyph_id_not_extracted_letter_p():
    with fitz.open(ROOT/'paper/Attention Is All You Need.pdf') as doc:
        page=doc[3]
        raw=page.get_text('rawdict',flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
        span=next(s for b in raw['blocks'] if b['type']==0 for l in b['lines'] for s in l['spans']
                  if s['font']=='CMEX9' and any(c['c']=='P' for c in s['chars']))
        span=dict(span,text=''.join(c['c'] for c in span['chars']))
        trace={}
        for item in page.get_texttrace():
            for ucs,gid,origin,bbox in item['chars']:
                trace[(item['font'],round(origin[0],2),round(origin[1],2))]=(ucs,gid,origin)
        bbox=fitz.Rect(span['bbox'])
        data,_,_=math_image(page,[span],bbox,[],trace)
        actual=np.asarray(Image.open(BytesIO(data)).convert('RGBA'))[:,:,3]
        # Render the glyph alone using exact GID and compare to source ink, not
        # merely Unicode P (the source uses a custom TeX sum encoding).
        source=page.get_pixmap(matrix=fitz.Matrix(4,4),clip=bbox,alpha=True)
        alpha=np.asarray(Image.frombytes('RGBA',(source.width,source.height),source.samples))[:,:,3]
        assert actual.shape==alpha.shape
        assert np.count_nonzero(actual)>0
        assert abs(np.count_nonzero(actual)-np.count_nonzero(alpha)) < np.count_nonzero(alpha)*.2
