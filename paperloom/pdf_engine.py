"""PDF layout extraction, lazy local OCR, original-coordinate translation and export.

MuPDF objects are never shared between GUI and background threads.
"""
from __future__ import annotations

from dataclasses import dataclass,replace
import base64
import html
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading

import pymupdf as fitz

# Font ascender/descender boxes can overlap adjacent lines and erase unrelated glyphs.
fitz.TOOLS.set_small_glyph_heights(True)

from .models import Block, PageResult
from .glyphs import glyph_hits as _glyph_hits


class Cancelled(Exception):
    pass


def check_cancel(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise Cancelled("已停止；已完成页面已保留。")


_COMPOUND_PREFIXES = {"self", "cross", "multi", "single", "language", "end", "point", "position", "fully", "task", "model", "low", "high", "real", "zero", "few", "fine", "pre", "encoder"}


def normalize_prose(text: str) -> str:
    for ligature, letters in {"ﬁ":"fi", "ﬂ":"fl", "ﬀ":"ff", "ﬃ":"ffi", "ﬄ":"ffl"}.items():
        text = text.replace(ligature, letters)
    text = re.sub(r"([A-Za-z]+)-\s*\n\s*([a-z]+)",
                  lambda m: m[1] + ("-" if m[1].lower() in _COMPOUND_PREFIXES else "") + m[2], text)
    return re.sub(r"\s+", " ", text).strip()


def needs_translation(text: str) -> bool:
    # Pure numbers, equations, URLs and symbolic labels should remain untouched.
    if re.match(r"^(https?://|www\.)", text.strip()) or re.fullmatch(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",text.strip()):
        return False
    words = re.findall(r"[A-Za-z]{2,}", text)
    if not words:
        letters = [c for c in text if c.isalpha()]
        return len(letters) >= 2 and not any(c in "=∑∏∫√∂∇≤≥∈⊂⊗" for c in text)
    if any(w.lower() in {"attention", "input", "output", "encoder", "decoder", "embedding", "softmax", "linear", "model", "loss"} for w in words):
        return True
    math_chars = sum(c in "=∑∏∫√∂∇≤≥∈⊂⊗αβγθλσ" for c in text)
    if math_chars and len(words) < 5:
        meaning_words=[w for w in words if len(w)>2 and w.lower() not in {'softmax','layernorm','sin','cos','log','exp','sqrt'}]
        if not meaning_words:
            return False
    if len(words) == 1 and len(words[0]) <= 2:
        return words[0].lower() in {'be','is','we','in','my','as','at','an','of','to','or','by','on','he','it','if','no','so','do','up','us'}
    return True


def _color(integer: int) -> tuple[float, float, float]:
    return ((integer >> 16 & 255) / 255, (integer >> 8 & 255) / 255, (integer & 255) / 255)


def _inside(rect: fitz.Rect, other: fitz.Rect) -> bool:
    return other.contains((rect.tl + rect.br) * 0.5)


def extract_native(page: fitz.Page) -> tuple[list[Block], list[str]]:
    output: list[Block] = []
    warnings: list[str] = []
    cells: list[fitz.Rect] = []
    try:
        for table in page.find_tables().tables:
            cells.extend(fitz.Rect(c) for c in table.cells if c)
    except Exception:
        warnings.append("表格结构检测不可用，已按文字行保留位置。")
    from .math_layout import paragraph_lines
    rawdict=page.get_text('rawdict',flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
    for raw in rawdict['blocks']:
        if raw.get('type')==0:
            for raw_line in raw['lines']:
                for raw_span in raw_line['spans']:
                    raw_span['text']=''.join(c['c'] for c in raw_span['chars'])
    from .math_layout import reconnect_fraction_blocks
    rawdict['blocks']=reconnect_fraction_blocks(rawdict['blocks'])
    trace_index={}
    for trace in page.get_texttrace():
        for ucs,gid,origin,bbox in trace['chars']:
            trace_index[(trace['font'].split('+')[-1],round(origin[0],2),round(origin[1],2))]=(ucs,gid,origin)
    for raw in rawdict["blocks"]:
        if raw.get("type") != 0:
            continue
        groups: list[list[dict]] = []
        expanded_lines = []
        math_sequence = 0
        math_paths = []
        if any(_glyph for line in raw["lines"] for _glyph in line["spans"] if re.match(r"^(CMMI|CMSY|CMEX)", _glyph["font"])):
            math_paths = page.get_drawings()
        for original_line in paragraph_lines(raw):
            from .math_spans import split_mixed_spans
            source_spans = []
            for original_span in original_line['spans']:
                raw_plain=' '.join(span['text'] for source_line in raw['lines'] for span in source_line['spans'])
                is_display=(len(re.findall(r'[A-Za-z]{3,}',raw_plain))<4 and any(symbol in raw_plain for symbol in ('=', '∑','∈')))
                if is_display:
                    source_spans.append(dict(original_span,is_math=bool(re.match(r'^(CM|MS|EUFM|dsrom)',original_span['font']))))
                    continue
                truly_math=bool(re.match(r'^(CMMI|CMSY|CMEX|MS|Symbol)',original_span['font']))
                roman_mixed=(bool(re.match(r'^CM(R|BX|SS|TT)',original_span['font'])) and
                             bool(re.search(r'[ˆ^∂∑=+−α-ω]',original_span['text'])))
                source_spans.extend(split_mixed_spans([original_span]) if truly_math or roman_mixed else [dict(original_span,is_math=False)])
            math_indexes = {i for i, span in enumerate(source_spans)
                            if re.match(r"^(CMMI|CMSY|CMEX|MS[AB]M|STIX.*Math|.*MathJax|Symbol)", span["font"])
                            and not re.fullmatch(r"[\d\s.,%+−-]+",span["text"])}
            math_indexes.update(i for i,span in enumerate(source_spans) if span['text'].strip() in {'−','–','∑','∏','∂','√'})
            if math_indexes:
                # Roman is ordinary prose in TeX papers. Only a local numerator,
                # delimiter, or named math function may join the math object.
                definite = set(math_indexes)
                for i,span in enumerate(source_spans):
                    if not re.match(r"^CM(R|BX|SS|TT)",span["font"]):
                        continue
                    neighbours=[source_spans[j] for j in definite if abs(j-i)<=2]
                    close=any(abs(span["bbox"][0]-n["bbox"][2])<4 or abs(n["bbox"][0]-span["bbox"][2])<4
                              or (fitz.Rect(span["bbox"]).intersects(fitz.Rect(n["bbox"]))) for n in neighbours)
                    mathematical=not re.search(r"[A-Za-z]{3,}",span["text"]) or bool(re.match(r"^\s*(LayerNorm|Sublayer|softmax|log|exp|arg|sin|cos|ReLU)\W",span["text"]))
                    if close and mathematical:
                        math_indexes.add(i)
            explicit_prose={i for i,span in enumerate(source_spans) if span.get('is_math') is False and re.search(r'[A-Za-z]{2,}',span['text']) and span['text'].strip() not in {'model','enc','dec','match','box'}}
            math_indexes.update(i for i,span in enumerate(source_spans) if span.get('is_math') is True
                                and ('math_split' in span or re.match(r'^(CMMI|CMSY|CMEX|MS)',span['font']))
                                and (not re.fullmatch(r'[\d\s.,%+−-]+',span['text']) or span['text'].strip()=='−'))
            math_indexes.difference_update(explicit_prose)
            maximum_size = max((s["size"] for s in source_spans), default=10)
            for i, span in enumerate(source_spans):
                if i not in explicit_prose and span["size"] < maximum_size * 0.85 and (i-1 in math_indexes or i+1 in math_indexes):
                    math_indexes.add(i)
            # Keep a complete sentence as the translation/reflow unit. Inline math is
            # an exact image object, not flattened text or disconnected fragments.
            parts, objects = [], []
            i = 0
            while i < len(source_spans):
                span = source_spans[i]
                if i not in math_indexes:
                    parts.append(span["text"])
                    i += 1
                    continue
                start_math=i
                box = fitz.Rect(span["bbox"])
                formula = span["text"]
                i += 1
                while i < len(source_spans) and i in math_indexes:
                    box |= fitz.Rect(source_spans[i]["bbox"])
                    formula += source_spans[i]["text"]
                    i += 1
                clip = box & page.rect
                # Include fraction bars/overbars inside the math object's horizontal
                # extent; they are vector paths rather than extractable glyphs.
                paths = []
                for drawing in math_paths:
                    drawn = fitz.Rect(drawing["rect"])
                    if drawn.width > .2 and drawn.width < max(60,box.width*1.5) and drawn.height < .8 and drawn.x0 >= box.x0-2 and drawn.x1 <= box.x1+2 and box.y0-1 <= drawn.y0 <= box.y1+1:
                        clip |= drawn
                        paths.append(tuple(drawn))
                token = f"[[M{math_sequence}]]"
                math_sequence += 1
                # Build a transparent formula-only image from exact math glyphs,
                # not the union rectangle, which can contain unrelated prose on
                # intervening lines for wrapped fractions or sums.
                from .math_render import math_image
                png,image_width,image_height = math_image(page,source_spans[start_math:i],clip,paths,trace_index)
                objects.append({"token": token, "source": formula, "bbox": tuple(box),
                                "png": base64.b64encode(png).decode(), "width": image_width, "height": image_height,
                                "vector_lines": paths})
                parts.append(token)
            text = "".join(parts).strip()
            line = dict(original_line, translated_text=text, inline_math=objects)
            expanded_lines.append(line)
        # MuPDF can emit an inline bold lead-in as a separate line at the same
        # baseline ("Encoder:" then indented prose). Coalesce those first;
        # otherwise x-alignment heuristics turn one paragraph into three fragments.
        coalesced = []
        raw_source='\n'.join(''.join(s['text'] for s in source_line['spans']) for source_line in raw['lines'])
        raw_is_code=bool(re.search(r'(\bself\.[A-Za-z_]+\s*=|\bdef\s+\w+\(|\bclass\s+[A-Z_]\w*\s*[:(]|^\s*import |\bnn\.[A-Z]\w*\(|\btorch\.\w+\()',raw_source,re.M))
        if raw_is_code:
            expanded_lines=[dict(source_line,translated_text=''.join(s['text'] for s in source_line['spans']),inline_math=[]) for source_line in raw['lines']]
        for line in sorted(expanded_lines, key=lambda item: (round(item["bbox"][1] / 3), item["bbox"][0])):
            previous = coalesced[-1] if coalesced else None
            same_cell = (next((i for i, c in enumerate(cells) if _inside(fitz.Rect(line["bbox"]), c)), None)
                         == next((i for i, c in enumerate(cells) if previous and _inside(fitz.Rect(previous["bbox"]), c)), None))
            if previous and not raw_is_code and not line.get('table_cell') and not previous.get('table_cell') and same_cell and abs(line["bbox"][1]-previous["bbox"][1]) < max(s["size"] for s in line["spans"])*0.35:
                a, b = fitz.Rect(previous["bbox"]), fitz.Rect(line["bbox"])
                gap = b.x0-a.x1
                if 0 <= gap < 30 and previous.get("dir", (1,0)) == line.get("dir", (1,0)):
                    previous["bbox"] = tuple(a | b)
                    previous["spans"] = previous["spans"] + line["spans"]
                    previous["translated_text"] += " " + line["translated_text"]
                    previous["inline_math"] = previous["inline_math"] + line["inline_math"]
                    continue
            coalesced.append(line)
        expanded_lines = coalesced
        full = fitz.Rect(raw["bbox"])
        for line in expanded_lines:
            spans = [s for s in line["spans"] if s["text"].strip()]
            text = line.get("translated_text", "".join(s["text"] for s in spans).strip())
            # Keep source code intact. Translate comment-only lines separately;
            # never flow assignment statements through proportional paragraph text.
            raw_code='\n'.join(''.join(s['text'] for s in raw_line['spans']) for raw_line in raw['lines'])
            code_block=(sum(bool(re.search(r'(self\.|\bdef\s+\w+\(|\bclass\s+[A-Z_]\w*\s*[:(]|^\s*import |nn\.|torch\.|^\s*#)',code_line)) for code_line in raw_code.splitlines())>=2)
            raw_has_code=bool(re.search(r'(\bself\.[A-Za-z_]+\s*=|\bdef\s+\w+\(|\bclass\s+[A-Z_]\w*\s*[:(]|^\s*import |\bnn\.[A-Z]\w*\(|\btorch\.\w+\()',raw_code,re.M))
            line_is_code=bool(re.search(r'\bself\.|\btorch\.|\bnn\.|\breturn\s|\bdim\s*=',text))
            if (raw_has_code or line_is_code) and not re.match(r'^\s*(?:\d+\s*)?#',text):
                if groups:groups.append([])
                continue
            if raw_has_code and 'self.' in text:
                if groups:groups.append([])
                continue
            probe_text = re.sub(r"\[\[M\d+\]\]", "", text)
            plain_raw=" ".join(s["text"] for line in raw["lines"] for s in line["spans"])
            # A display equation can contain words such as Attention/softmax;
            # it is still not prose. Preserve the complete original equation.
            classification_spans=[s for raw_line in raw['lines'] for s in raw_line['spans']]
            ordinary_words=[word for s in classification_spans if not re.match(r"^(CM|MS|EUFM|dsrom)",s["font"])
                            for word in re.findall(r"[A-Za-z]{3,}",s["text"])]
            cm_prose_words=[word for s in classification_spans if re.match(r"^CM(R|BX|SS|TT)",s["font"])
                            for word in re.findall(r"[A-Za-z]{3,}",s["text"]) if word.lower() not in {'attention','softmax','layernorm','sublayer','arg','min','max','log','exp','sin','cos'}]
            if ("=" in plain_raw or "∈" in plain_raw) and len(ordinary_words)+len(cm_prose_words)<3:
                if groups:groups.append([])
                continue
            if not spans or not needs_translation(probe_text):
                if groups:
                    groups.append([])
                continue
            rect = fitz.Rect(line["bbox"])
            candidate_cell=next((c for c in cells if _inside(rect,c)),None)
            # Table finders can mistake attention links/diagram grids for cells.
            # A text line spanning across cell boundaries is a caption, not a cell.
            cell = candidate_cell if candidate_cell and rect.width <= candidate_cell.width*1.2 and rect.height <= candidate_cell.height*1.2 else None
            direction = line.get("dir", (1, 0))
            angle = round(math.degrees(math.atan2(-direction[1], direction[0]))) % 360
            if angle not in (0, 90, 180, 270):
                warnings.append(f"倾斜文字保留原文：{text[:30]}")
                groups.append([])
                continue
            item = {"rect": rect, "text": text, "spans": spans, "cell": cell, "angle": angle,
                    "inline_math": line.get("inline_math", []), "baseline": line.get("baseline", max(s["origin"][1] for s in spans)), 'table_cell':line.get('table_cell',False)}
            previous = groups[-1][-1] if groups and groups[-1] else None
            reference_boundary=bool(re.match(r"^\s*\[\d+\]",text))
            merge = previous is not None and cell is None and previous["cell"] is None and angle == previous["angle"] == 0 and not reference_boundary and not item['table_cell'] and not previous.get('table_cell')
            if merge:
                a, b = previous["rect"], rect
                size = max(s["size"] for s in spans)
                overlap = max(0, min(a.x1,b.x1)-max(a.x0,b.x0)) / max(1, min(a.width,b.width))
                tail_line = a.x0-size <= b.x0 and b.x1 <= a.x1+size and b.width < a.width*0.85
                aligned = abs(a.x0-b.x0) < size*1.5 or (overlap > 0.65 and abs(b.x0-full.x0) < size*1.5) or tail_line
                baseline_step = item["baseline"] - previous["baseline"]
                merge = (aligned and -size*.25 <= baseline_step <= size*1.8
                         and abs(max(s["size"] for s in previous["spans"]) - size) < 1.5)
            if merge:
                groups[-1].append(item)
            else:
                groups.append([item])
        for group in groups:
            if not group:
                continue
            rect = fitz.Rect(group[0]["rect"])
            text = ""
            erasers = []
            for line in group:
                rect |= line["rect"]
                text += ("\n" if text else "") + line["text"]
                erasers.extend(tuple(s["bbox"]) for s in line["spans"])
            # Avoid artificial spaces around inline objects, but repair PDF line-wrap
            # hyphenation without damaging genuine compounds such as self-attention.
            text = normalize_prose(text)
            first = group[0]
            # Superscript footnote markers must not dictate an entire paragraph's font size.
            spans_all = [span for line in group for span in line["spans"]]
            representative = max(spans_all, key=lambda s: len(s["text"]))
            if first["cell"] and first["angle"]==0 and not first.get('table_cell'):
                # Cell bounds allow Chinese reflow without crossing table rules.
                cell = first["cell"]
                rect.x0, rect.x1 = max(rect.x0, cell.x0 + 1), min(cell.x1 - 1, max(rect.x1, cell.x1 - 2))
            output.append(Block(
                id=f"p{page.number}-n{len(output)}", page=page.number, bbox=tuple(rect), text=text,
                font_size=representative["size"], kind="table" if (first["cell"] and first["angle"]==0) or first.get('table_cell') else "text",
                color=_color(representative["color"]), rotation=first["angle"], erase_boxes=erasers,
                inline_math=[obj for line in group for obj in line.get("inline_math", [])],
                align="center" if ((rect.y0 < page.rect.height * 0.28 and abs((rect.x0+rect.x1)/2-page.rect.width/2) < 24)
                                   or ("figure" in text.lower() and len(text) < 150)) else "left",
                bold=(bool(representative.get("flags", 0) & 16)
                      or bool(re.search(r"(Bold|Medi|Semibold|Heavy)", representative.get("font", ""), re.I))),
            ))
    # Merge continuation tails even when MuPDF emitted separate native blocks.
    # Geometry and font constraints deliberately exclude column transitions,
    # table cells, headings and complete paragraphs.
    merged = []
    for block in output:
        previous = merged[-1] if merged else None
        if previous and previous.kind == block.kind == "text" and previous.rotation == block.rotation == 0:
            a, b = fitz.Rect(previous.bbox), fitz.Rect(block.bbox)
            overlap = max(0,min(a.x1,b.x1)-max(a.x0,b.x0))/max(1,min(a.width,b.width))
            is_tail = not re.search(r"[.!?:。！？：]$", previous.text) and block.text[:1].islower()
            if is_tail and overlap > 0.7 and 0 <= b.y0-a.y1 < previous.font_size*0.7 and abs(previous.font_size-block.font_size) < 0.8:
                existing_numbers = [int(re.search(r"\d+", obj["token"])[0]) for obj in previous.inline_math]
                offset = max(existing_numbers, default=-1) + 1
                continuation = block.text
                replacements = {obj["token"]: f"[[M{offset+index}]]" for index,obj in enumerate(block.inline_math)}
                continuation = re.sub(r"\[\[M\d+\]\]", lambda match: replacements.get(match[0],match[0]),continuation)
                for obj in block.inline_math:
                    obj["token"] = replacements[obj["token"]]
                previous.text = normalize_prose(previous.text + "\n" + continuation)
                previous.bbox = tuple(a | b)
                previous.erase_boxes.extend(block.erase_boxes)
                previous.inline_math.extend(block.inline_math)
                continue
        merged.append(block)
    for index, block in enumerate(merged):
        block.id = f"p{page.number}-n{index}"
    return merged, warnings


class LocalOCR:
    """Bundled ONNX models; initialization only when translation actually needs OCR."""
    def __init__(self):
        self.engine = None

    def extract(self, page: fitz.Page, native: list[Block], cancel: threading.Event | None = None) -> list[Block]:
        check_cancel(cancel)
        if self.engine is None:
            from rapidocr_onnxruntime import RapidOCR
            self.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        from .region_ocr import extract_regions
        detections, self.warnings = extract_regions(page, self.engine, cancel)
        check_cancel(cancel)
        # Filter against ALL native spans, not just translatable spans (equations included).
        occupied = [fitz.Rect(span["bbox"]) for block in page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
                    if block.get("type") == 0 for line in block["lines"] for span in line["spans"] if span["text"].strip()]
        result = []
        for detection in detections:
            points, text, confidence = detection["points"], detection["text"], detection["confidence"]
            if confidence < 0.65 or not needs_translation(text):
                continue
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys)) & page.rect
            if rect.is_empty:
                continue
            if any((rect & other).get_area() / min(rect.get_area(), max(1, other.get_area())) > 0.4 for other in occupied):
                continue
            bg = tuple(detection["background"])
            fg = (0, 0, 0) if sum(bg) > 1.5 else (1, 1, 1)
            block = Block(f"p{page.number}-o{len(result)}", page.number, tuple(rect), text,
                          max(5, rect.height * 0.8), "ocr", fg, bg, align="center")
            result.append(block)
        # Join wrapped labels such as “Input / Embedding” into one semantic object.
        merged = []
        for block in sorted(result, key=lambda b: (round((b.bbox[0]+b.bbox[2])/20), b.bbox[1])):
            previous = merged[-1] if merged else None
            if previous:
                a, b = fitz.Rect(previous.bbox), fitz.Rect(block.bbox)
                center_delta = abs((a.x0+a.x1-b.x0-b.x1)/2)
                if (-1 <= b.y0-a.y1 < min(a.height,b.height)*0.32 and center_delta < min(a.width,b.width)*0.35
                        and abs(previous.font_size-block.font_size) < 2
                        and sum(abs(x-y) for x,y in zip(previous.background,block.background)) < 0.04):
                    previous.bbox = tuple(a | b)
                    previous.text += " " + block.text
                    continue
            merged.append(block)
        for index, block in enumerate(merged):
            block.id = f"p{page.number}-o{index}"
        return merged


def extract_page(document: fitz.Document, index: int, ocr: LocalOCR | None = None,
                 cancel: threading.Event | None = None) -> PageResult:
    check_cancel(cancel)
    page = document[index]
    # Normalize the IN-MEMORY source page before extraction, OCR, vision and composition.
    # remove_rotation preserves its rendered appearance and adjusts native content coordinates.
    # The disk source is never saved, so the original document is unchanged.
    if page.rotation:
        page.remove_rotation()
    blocks, warnings = extract_native(page)
    if ocr is not None:
        # Native-text-only pages with no bitmap and few drawing primitives do not
        # need a full-page neural pass. Vector diagrams still trigger OCR.
        native_chars = len(page.get_text().strip())
        needs_ocr = bool(page.get_images()) or native_chars < 80 or len(page.get_drawings()) > 12
        if needs_ocr:
            # OCR failures must not silently mark an unprocessed scan complete.
            blocks.extend(ocr.extract(page, blocks, cancel))
            warnings.extend(getattr(ocr,"warnings", []))
        if any(b.kind == "ocr" for b in blocks):
            warnings.append("图内/扫描文字已由本地 OCR 识别；背景覆盖和识别结果请人工核对。")
    elif page.get_images():
        warnings.append("本次未启用 OCR，位图中的文字未翻译。")
    return PageResult(index, blocks=blocks, warnings=warnings)


def _markup(block: Block, text: str, partial_math: bool = False) -> tuple[str, str]:
    color = "#%02x%02x%02x" % tuple(round(c * 255) for c in block.color)
    font_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "assets" / "fonts"
    academic_font = font_root / "NotoSerifCJKsc-Regular.otf"
    font_css = ("@font-face{font-family:PaperSerif;src:url(NotoSerifCJKsc-Regular.otf);} " if academic_font.exists() else "")
    label_like=block.kind in ('ocr','table') or block.rotation!=0 or (block.font_size<6 and len(block.text)<50)
    family = "PaperSerif,serif" if academic_font.exists() and not label_like else "sans-serif"
    language = "zh-Hans" if any('一' <= c <= '鿿' for c in text) else "en"
    line_height = "1.04" if label_like else "1.32"
    nowrap = (block.kind == "ocr" or len(block.text)<35) and len(text.strip()) <= 12 and bool(re.search(r"[㐀-鿿]", text)) and not (re.search(r'[㐀-鿿]',text) and re.search(r'\d+x\d+',text))
    css = (font_css + f"* {{font-family:{family}; font-size:{block.font_size:.2f}pt; color:{color};}} "
           f"body {{margin:0; padding:0;}} p {{margin:0; padding:0; line-height:{line_height}; text-align:{block.align};"
           f"font-weight:{'bold' if block.bold else 'normal'}; white-space:{'nowrap' if nowrap else 'normal'}; overflow-wrap:anywhere;}} img {{vertical-align:middle;}}")
    if label_like and re.search(r'\d+x\d+',text):
        text=re.sub(r'([㐀-鿿]+)\s*\(',r'\1\n(',text)
    markup = html.escape(text).replace("\n", "<br>")
    for formula in block.inline_math:
        token = formula["token"]
        if text.count(token) != 1:
            if partial_math and text.count(token) == 0:
                continue
            raise ValueError("译文未完整保留内嵌公式标记，需模型修复后再排版。")
        image = (f'<img src="data:image/png;base64,{formula["png"]}" '
                 f'style="width:{formula["width"]:.2f}pt;height:{formula["height"]:.2f}pt;vertical-align:-{formula["height"]*0.20:.2f}pt">')
        markup = markup.replace(html.escape(token), image)
    if block.bold:
        markup = "<b>" + markup + "</b>"
    return f'<p lang="{language}">' + markup + "</p>", css


def _erase_ocr_ink(page: fitz.Page, block: Block) -> None:
    """Repaint a flat label background while preserving detected straight frame lines."""
    import cv2
    import numpy as np
    rect = fitz.Rect(block.bbox) & page.rect
    clip = (rect + (-1, -1, 1, 1)) & page.rect
    scale = 3.0
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, colorspace=fitz.csRGB, alpha=False)
    image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    background = np.array(block.background) * 255
    # Restrict removal to text-coloured pixels. Colored diagram shapes survive.
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    ink = (gray < 155).astype(np.uint8) * 255
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, max(10, round(pix.width * 0.42))), dtype=np.uint8))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((max(12, round(pix.height * 0.85)), 1), dtype=np.uint8))
    # Only the outer vertical strips can be diagram borders; don't preserve the
    # vertical stem of a letter as if it were a frame.
    strip = max(2, round(pix.width * 0.08))
    vertical[:, strip:-strip] = 0
    preserve = cv2.dilate(horizontal | vertical, np.ones((3, 3), dtype=np.uint8))
    erase = 255 - preserve
    rgba = np.zeros((pix.height, pix.width, 4), dtype=np.uint8)
    rgba[:, :, :3] = np.array(background, dtype=np.uint8)
    rgba[:, :, 3] = erase
    from PIL import Image
    from io import BytesIO
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format="PNG")
    page.insert_image(clip, stream=stream.getvalue(), overlay=True)


def compose_page(source: fitz.Document, result: PageResult, destination: Path, preflight: bool = False) -> list[str]:
    """Preflight text fitting before destructive edits; skipped blocks retain their source."""
    warnings = list(result.warnings)
    result.overflow = []
    out = fitz.open()
    candidates = fitz.open()
    try:
        out.insert_pdf(source, from_page=result.page, to_page=result.page)
        page = out[0]
        native_spans = [span for raw in page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
                        if raw.get("type") == 0 for line in raw["lines"] for span in line["spans"]]
        native_boxes = [fitz.Rect(span["bbox"]) for span in native_spans if span.get("chars")]
        accepted = []
        from .fonts import font_archive
        archive = font_archive("".join(result.translations.values()))
        for block in result.blocks:
            translated = result.translations.get(block.id, "").strip()
            if not translated:
                raise ValueError("本页存在缺失译文，未生成完成页面。")
            if translated == block.text.strip() and not block.inline_math:
                if not block.keep_reason:
                    warnings.append(f"未经过模型保留判断的原文字段：{block.text[:50]}")
                continue
            erase = [fitz.Rect(box) for box in (block.erase_boxes or [block.bbox])]
            collision = block.kind == "ocr" and any(fitz.Rect(block.bbox).intersects(other) for other in native_boxes)
            if block.kind != "ocr":
                # Measure actual foreign glyphs, not a font span's inflated ascent
                # rectangle. Fractions/roots routinely overlap line rectangles.
                foreign = [span for span in native_spans if span.get("chars") and
                    any(box.intersects(fitz.Rect(span["bbox"])) for box in erase) and not any(
                    e.contains((fitz.Rect(span["bbox"]).tl + fitz.Rect(span["bbox"]).br)*.5) for e in erase)]
                collision = any(_glyph_hits(box, character) for box in erase for span in foreign for character in span["chars"])
            if block.placement == "appendix" or collision:
                result.overflow.append({"id": block.id, "source": block.text, "text": translated, "reason": "保留复杂背景或邻接原始内容"})
                continue
            rect = fitz.Rect(block.bbox)
            # Tiny baseline boxes need a little vertical room, never expand into a next line.
            is_label=block.kind in ('ocr','table') or len(block.text)<35
            minimum_height=block.font_size*(1.1 if is_label else 1.36)
            rect.y1=min(page.rect.height,max(rect.y1,rect.y0+minimum_height))
            render_block=block
            if is_label:
                render_block=replace(block,kind='ocr',font_size=min(block.font_size,12))
                # Match the source's line box, not an oversized CJK fallback
                # ascender. Compact table cells need explicit baseline padding.
                if block.kind=='table':
                    render_block=replace(render_block,font_size=min(render_block.font_size,max(3.5,rect.height*.72)))
            if block.kind!='table' and block.rotation==0:
                # Use nearby genuinely blank space, not arbitrary shrink/appendix.
                desired_width=max(rect.width,min(60,block.font_size*max(2,len(translated))*.65)) if is_label else rect.width
                expanded=fitz.Rect(max(0,rect.x0-(desired_width-rect.width)/2),rect.y0,
                                   min(page.rect.width,rect.x1+(desired_width-rect.width)/2),min(page.rect.height,rect.y1+block.font_size*.7))
                foreign_layout=[other for other in native_boxes if not any(e.contains((other.tl+other.br)*.5) for e in erase)]
                if not any(expanded.intersects(other) for other in foreign_layout):
                    rect=expanded
            if is_label and block.rotation==0:
                baseline_room=fitz.Rect(rect.x0,max(0,rect.y0-block.font_size*.25),rect.x1,min(page.rect.height,rect.y1+block.font_size*.35))
                foreign_layout=[other for other in native_boxes if not any(e.contains((other.tl+other.br)*.5) for e in erase)]
                if not any(baseline_room.intersects(other) for other in foreign_layout):
                    rect=baseline_room
            if block.rotation in (90,270):
                widened=fitz.Rect(rect.x0,rect.y0,min(page.rect.width,rect.x0+max(rect.width,block.font_size*1.6)),rect.y1)
                foreign_layout=[other for other in native_boxes if not any(e.contains((other.tl+other.br)*.5) for e in erase)]
                if not any(widened.intersects(other) for other in foreign_layout):
                    rect=widened
            if is_label and block.rotation==0 and len(translated)<16:
                usable_width=rect.width
                target_size=usable_width/max(1,len(translated))*.96
                floor=block.font_size*.65
                render_block=replace(render_block,font_size=max(floor,min(render_block.font_size,target_size)))
            formula_height=max([obj['height'] for obj in render_block.inline_math],default=0)
            if formula_height>render_block.font_size*1.7:
                factor=render_block.font_size*1.5/formula_height
                render_block=replace(render_block,inline_math=[dict(obj,width=obj['width']*factor,height=obj['height']*factor) for obj in render_block.inline_math])
            markup, css = _markup(render_block, translated)
            probe = candidates.new_page(width=page.rect.width, height=page.rect.height)
            spare, scale = probe.insert_htmlbox(rect, markup, css=css, archive=archive, scale_low=0.65, rotate=block.rotation)
            if spare < 0:
                result.overflow.append({"id": block.id, "source": block.text, "text": translated, "reason": "原位置空间不足"})
                continue
            if scale < 0.72:
                warnings.append(f"译文已缩小至 {scale:.0%}，请检查：{block.text[:35]}")
            accepted.append((block, rect, len(candidates)-1))
            if block.kind != "ocr":
                for box in block.erase_boxes or [block.bbox]:
                    page.add_redact_annot(fitz.Rect(box), fill=False, cross_out=False)
        if preflight:
            return warnings
        occupied = [fitz.Rect(s["bbox"]) for b in page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
                    if b.get("type") == 0 for line in b["lines"] for s in line["spans"] if s["text"].strip()]
        marker_boxes = []
        for number, item in enumerate(result.overflow, 1):
            block = next(b for b in result.blocks if b.id == item["id"])
            rect = fitz.Rect(block.bbox)
            marker_candidates = [fitz.Rect(3, y, 33, y + 9) for y in range(max(3, int(rect.y0)-9), int(page.rect.height)-12, 10)]
            marker = next((c for c in marker_candidates if not any(c.intersects(o) for o in occupied + marker_boxes)), None)
            if marker:
                page.insert_htmlbox(marker, f"<b>[T{number}]</b>", css="*{font-size:6pt;color:#0b7367} body{margin:0}", scale_low=0)
                marker_boxes.append(marker)
            # Appendix records exact coordinates even when no collision-free marker can fit.
        if result.overflow:
            warnings.append(f"{len(result.overflow)} 处译文已自动转至文后补充页，以保留原图/完整语义。")
        if page.first_annot:
            # Preserve figures, raster content and table/vector rules. Remove only native glyphs.
            page.apply_redactions(images=0, graphics=0, text=0)
        # Remove only the short fraction/overbar vector strokes belonging to
        # replaced inline objects. They are already present inside the math PNG;
        # leaving them behind produces orphan horizontal marks in translated prose.
        for block, rect, candidate_index in accepted:
            for formula in block.inline_math:
                for vector in formula.get("vector_lines", []):
                    stroke = fitz.Rect(vector) + (-.2,-.45,.2,.45)
                    page.draw_rect(stroke,color=None,fill=block.background,overlay=True)
        for block, rect, candidate_index in accepted:
            if block.kind == "ocr":
                _erase_ocr_ink(page, block)
            # Reuse the fitted PDF object. Never lay out and embed the same
            # paragraph twice after preflight, which doubles local work.
            page.show_pdf_page(rect, candidates, candidate_index, clip=rect, keep_proportion=False)
        note = None
        note_y = 42.0
        for number, item in enumerate(result.overflow, 1):
            # Pack short labels together; long notes continue across appendix pages.
            text = item["text"]
            segments = []
            while text:
                limit = min(1600, len(text))
                if len(text) <= 1600:
                    split = len(text)
                else:
                    split = max(text.rfind("。", 0, limit), text.rfind(" ", 0, limit)) + 1
                    if split < max(1, limit // 2):
                        split = limit
                split = max(1, split)
                segments.append(text[:split])
                text = text[split:]
            for part, segment in enumerate(segments):
                block = next(b for b in result.blocks if b.id == item["id"])
                title = (f"原文第 {result.page + 1} 页 · T{number} · 位置 ({block.bbox[0]:.0f}, {block.bbox[1]:.0f})"
                         + (f"（续 {part+1}）" if part else ""))
                context = ""
                if part == 0 and block.kind == "ocr":
                    clip = fitz.Rect(block.bbox) + (-16, -10, 16, 10)
                    clip &= source[result.page].rect
                    image = source[result.page].get_pixmap(matrix=fitz.Matrix(2, 2), clip=clip, alpha=False)
                    encoded = base64.b64encode(image.tobytes("png")).decode()
                    width = min(220, max(60, clip.width * 1.6))
                    context = f'<p><img style="width:{width:.0f}pt" src="data:image/png;base64,{encoded}"></p>'
                source_markup, _ = _markup(block, block.text)
                translated_markup, _ = _markup(block, segment)
                source_note = ("<p style='font-size:8pt;color:#687a73'>处理原因："+html.escape(item['reason'])+"</p>"+"<div style='color:#687a73;font-size:8pt'>原文：" + source_markup + "</div>") if part == 0 else ""
                content = "<h4>" + html.escape(title) + "</h4>" + context + source_note + translated_markup
                css = "*{font-family:sans-serif;font-size:10pt;color:#243c43} body{margin:0} h4{margin:0 0 6pt 0} p{margin:0;line-height:1.4}"
                if note is None or note_y > 720:
                    note = out.new_page(width=595, height=842)
                    note_y = 42.0
                available = fitz.Rect(42, note_y, 553, 800)
                probe = fitz.open()
                try:
                    test_page = probe.new_page(width=595, height=842)
                    spare, _ = test_page.insert_htmlbox(available, content, css=css, scale_low=1)
                finally:
                    probe.close()
                if spare < 0:
                    note = out.new_page(width=595, height=842)
                    note_y = 42.0
                    available = fitz.Rect(42, note_y, 553, 800)
                spare, _ = note.insert_htmlbox(available, content, css=css, scale_low=0.6)
                if spare < 0:
                    raise RuntimeError("补充译文页面排版失败；已停止导出以避免丢失内容。")
                note_y += available.height - spare + 18
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(suffix=".pdf", dir=destination.parent)
        os.close(fd)
        try:
            # Do not re-subset custom CFF fonts with MuPDF's experimental engine:
            # retaining upstream CIDs requires FontTools' established subsetter.
            out.subset_fonts(fallback=True)
            out.save(name, garbage=4, deflate=True)
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)
    finally:
        candidates.close()
        out.close()
    return list(dict.fromkeys(warnings))


def export_pdf(source_path: str, translated: dict[int, Path], destination: str,
               cancel: threading.Event | None = None) -> None:
    if Path(source_path).resolve() == Path(destination).resolve():
        raise ValueError("不能覆盖原始论文，请选择其他文件名。")
    out = fitz.open()
    try:
        with fitz.open(source_path) as source:
            for i in range(len(source)):
                check_cancel(cancel)
                if i in translated:
                    with fitz.open(translated[i]) as page:
                        out.insert_pdf(page, from_page=0, to_page=0)
                else:
                    out.insert_pdf(source, from_page=i, to_page=i)
            for i in sorted(translated):
                with fitz.open(translated[i]) as page:
                    if len(page) > 1:
                        out.insert_pdf(page, from_page=1)
            # Page-at-a-time copying omits internal GoTo links. Restore them after all
            # original pages exist; appendix pages do not shift their destinations.
            for i in range(len(source)):
                target_page = out[i]
                existing = target_page.get_links()
                for link in source[i].get_links():
                    if link.get("kind") != fitz.LINK_GOTO or not 0 <= link.get("page", -1) < len(source):
                        continue
                    if any(old.get("kind") == fitz.LINK_GOTO and old.get("page") == link["page"]
                           and fitz.Rect(old["from"]) == fitz.Rect(link["from"]) for old in existing):
                        continue
                    restored = {k: v for k, v in link.items() if k not in ("xref", "id")}
                    target_page.insert_link(restored)
            out.set_metadata(source.metadata)
            toc = source.get_toc()
            if toc:
                out.set_toc(toc)
            target = Path(destination)
            fd, temporary = tempfile.mkstemp(dir=target.parent, suffix=".pdf")
            os.close(fd)
            try:
                # Keep custom CFF font CIDs compatible during final de-duplication.
                out.subset_fonts(fallback=True)
                out.save(temporary, garbage=4, deflate=True)
                check_cancel(cancel)
                os.replace(temporary, target)
            finally:
                Path(temporary).unlink(missing_ok=True)
    finally:
        out.close()
