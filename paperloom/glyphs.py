"""Pixel/glyph protection helpers for safe native text replacement."""
from __future__ import annotations
import pymupdf as fitz


def glyph_hits(rect: fitz.Rect, character: dict) -> bool:
    if not character.get("c", "").strip():
        return False
    x0,y0,x1,y1=character["bbox"]
    if x1<=x0 or y1<=y0 or rect.x1<=x0 or rect.x0>=x1 or rect.y1<=y0 or rect.y0>=y1:
        return False
    width,height=x1-x0,y1-y0
    return (rect.x1>x0+width*.12 and rect.x0<x1-width*.12 and
            rect.y1>y0+height*.22 and rect.y0<y1-height*.16)
