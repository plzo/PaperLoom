"""Preserve PDF reading order while reconnecting local mathematical fragments."""
from __future__ import annotations
import re
import statistics
import pymupdf as fitz

_MATH = re.compile(r"^(CMMI|CMSY|CMEX|MS[AB]M|STIX.*Math|.*MathJax|Symbol)")


def _same_baseline_lines(lines):
    """Join justified words on one physical line without mixing different rows."""
    result=[]
    for line in lines:
        active=[s for s in line['spans'] if s['text'].strip()]
        if not active:
            continue
        baseline=statistics.median(s['origin'][1] for s in active)
        size=max(s['size'] for s in active)
        previous=result[-1] if result else None
        if previous and abs(previous['baseline']-baseline)<size*.35:
            a,b=fitz.Rect(previous['bbox']),fitz.Rect(line['bbox'])
            if b.x0>=a.x1-.5 and b.x0-a.x1<max(80,size*10):
                copied=[dict(s) for s in line['spans']]
                if copied and b.x0-a.x1>size*.15:
                    copied[0]['text']=' '+copied[0]['text']
                previous['spans'].extend(copied);previous['bbox']=tuple(a|b)
                continue
        result.append(dict(line,spans=[dict(s) for s in line['spans']],baseline=baseline))
    return result


def reconnect_fraction_blocks(blocks):
    """Local native blocks split around a denominator are one prose paragraph."""
    result=[]
    for block in blocks:
        if block.get('type')!=0:
            result.append(block);continue
        previous=result[-1] if result and result[-1].get('type')==0 else None
        if previous:
            first=block['lines'][0]['spans']
            leading=' '.join(s['text'] for line in block['lines'][:2] for s in line['spans'])
            previous_text=''.join(s['text'] for line in previous['lines'] for s in line['spans'])
            a,b=fitz.Rect(previous['bbox']),fitz.Rect(block['bbox'])
            fraction_lead=first and first[0]['font'].startswith(('CMMI','CMSY','CMR7','CMR6')) and ('∂' in leading or re.match(r'^\s*[dqi]',leading))
            continuation=bool(re.search(r'\b(approaches|where|is|can|with)\b',leading))
            if fraction_lead and continuation and not re.search(r'[.!?]$',previous_text) and b.y0<a.y1+10 and abs(a.x0-b.x0)<20:
                merged=dict(previous,lines=previous['lines']+block['lines'],bbox=tuple(a|b))
                result[-1]=merged;continue
        result.append(block)
    return result


def paragraph_lines(raw: dict) -> list[dict]:
    """Use native order, not nearest-baseline reassignment of an entire block.

    In prose blocks a fraction's numerator and denominator may be separate native
    lines. Flatten the contiguous prose unit first, then let inline-math grouping
    capture their union. Tables/diagrams retain their original cell/line identity.
    """
    lines=raw["lines"]
    numeric_rows=sum(bool(re.fullmatch(r'[\d\s.,±%+−–()-]+',''.join(s['text'] for s in line['spans']).strip())) for line in lines)
    short_lines=sum(len(''.join(s['text'] for s in line['spans']).strip())<25 for line in lines)
    same_baselines=[round(line['spans'][0]['origin'][1],1) for line in lines if line['spans']]
    narrow_cells=sum(fitz.Rect(line['bbox']).width < fitz.Rect(raw['bbox']).width*.58 for line in lines)
    tabular_header=(len(lines)>=6 and (short_lines/len(lines)>.8 or narrow_cells/len(lines)>.85) and len(set(same_baselines))<len(lines)*.75)
    if (numeric_rows>=3 and numeric_rows/max(1,len(lines))>.35) or tabular_header:
        return [dict(line,table_cell=True) for line in lines]
    spans=[s for line in lines for s in line["spans"] if s["text"].strip()]
    if not spans or not any(_MATH.match(s["font"]) for s in spans):
        return lines
    full=fitz.Rect(raw["bbox"])
    prose=[s for s in spans if not _MATH.match(s["font"]) and len(re.findall(r"[A-Za-z]{2,}",s["text"]))>=3]
    prose_chars=sum(len(s["text"]) for s in prose)
    prose_lines=sum(any(s in prose for s in line["spans"]) for line in lines)
    # Sparse table rows and many-column numerical blocks must never become one
    # formula object or one translation paragraph. Native source order is retained.
    row_widths=[fitz.Rect(line["bbox"]).width for line in lines if any(s in prose for s in line["spans"])]
    paragraph=(prose_chars>=70 and prose_lines>=1 and row_widths and max(row_widths)>full.width*.55
               and len(lines)<45 and sum(len(re.findall(r"[A-Za-z]{2,}",s["text"])) for s in prose)>=10)
    if not paragraph:
        return _same_baseline_lines(lines)
    if any(abs(line.get("dir",(1,0))[1])>.1 for line in lines):
        return lines
    copied=[]
    for index,line in enumerate(lines):
        for position,source in enumerate(line["spans"]):
            span=dict(source)
            if index and position==0:
                span["text"]="\n"+span["text"]
            elif copied:
                previous=copied[-1]
                a,b=fitz.Rect(previous["bbox"]),fitz.Rect(span["bbox"])
                if (abs(previous["origin"][1]-span["origin"][1])<span["size"]*.3 and b.x0-a.x1>span["size"]*.2
                    and not previous["text"].endswith((' ','\n')) and not span["text"].startswith(' ')):
                    span["text"]=' '+span["text"]
            copied.append(span)
    size=statistics.median(s["size"] for s in prose)
    return [{"spans":copied,"bbox":tuple(full),"dir":(1,0),"baseline":min(s["origin"][1] for s in prose),"body_size":size,"paragraph":True}]
