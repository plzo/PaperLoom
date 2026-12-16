"""Split prose out of math spans using exact, upstream-injected rawdict chars.

No page API calls or proportional bbox estimates. This does not fix a separate
problem: a multi-line formula's union rectangle can capture intervening prose.
"""
from __future__ import annotations

import math
import re
import unicodedata

_MATH_FONT = re.compile(r"^(?:CMMI|CMSY|CMEX|MS[AB]M|STIX.*Math|.*MathJax|Symbol)")
_TEX_ROMAN = re.compile(r"^CM(?:R|BX|SS|TT)")
_WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)
_FUNCTIONS = frozenset("""
softmax logsoftmax layernorm sublayer attention multihead relu gelu sigmoid tanh
arg argmin argmax min max log ln lg exp sin cos tan cot sec csc arcsin arccos
arctan sinh cosh lim sup inf det dim ker gcd mod bmod pmod diag tr trace rank
norm clip concat linear embedding dropout mean std var cov sum prod sqrt erf
pr prob ceil floor sign sgn abs loss
""".split())
# Explicit two-letter words: dk, dv, ci, xy, ij, etc. remain variables.
_SHORT_PROSE = frozenset("""
as an at be by do go if in is it no of on or so to up us we am he me my
""".split())
_PROSE = frozenset("""
after also although and are around before between both but can class classes
cloud could cube defined dimension each english equation example for formalized
from given has have here into its local normalized ordinary our parameter
parameters point prediction probability queries query segmentation semantic
size some than that the their them then there these they this those through
using value values variance was were where which while will with without would
you your
""".split())
_WEAK = frozenset(".,;:!?()[]{}\"'’")


def _prose(word: str) -> bool:
    normalized = unicodedata.normalize("NFKC", word)
    lower = normalized.lower()
    if lower in _FUNCTIONS:
        return False
    if lower in _SHORT_PROSE or lower in _PROSE:
        return True
    # Keep Greek variables, uppercase indices and camel-case identifiers.
    if not normalized.isascii() or not normalized.replace("-", "").replace("'", "").isalpha():
        return False
    return len(normalized) >= 3 and (normalized.islower() or normalized.istitle())


def _classes(text: str) -> list[bool]:
    states = [True] * len(text)
    for match in _WORD.finditer(text):
        if _prose(match.group()):
            states[match.start():match.end()] = [False] * len(match.group())
    weak = [char.isspace() or char in _WEAK for char in text]
    left, last = [], None
    for index in range(len(text)):
        left.append(last)
        if not weak[index]:
            last = states[index]
    right = [None] * len(text)
    last = None
    for index in range(len(text)-1, -1, -1):
        right[index] = last
        if not weak[index]:
            last = states[index]
    for index, char in enumerate(text):
        if not weak[index]:
            continue
        if char in ")]}":
            adjacent = left[index] if left[index] is not None else right[index]
            states[index] = adjacent is not False
        elif char in "([{":
            adjacent = right[index] if right[index] is not None else left[index]
            states[index] = adjacent is not False
        else:
            states[index] = not (left[index] is False or right[index] is False)
    return states


def _diagnostic(span: dict, text: str, states: list[bool], reason: str) -> dict:
    result = dict(span, text=text, is_math=True, math_diagnostic=reason)
    # Character offsets are diagnostic only, not approximate glyph geometry.
    ranges = []
    start = None
    for index, is_math in enumerate(states + [True]):
        if not is_math and start is None:
            start = index
        elif is_math and start is not None:
            ranges.append((start, index))
            start = None
    result["prose_ranges"] = ranges
    return result


def split_mixed_spans(spans: list[dict]) -> list[dict]:
    """Copy spans with explicit is_math flags; split mixed text only with chars.

    Ordinary non-math fonts remain whole, is_math=False. TeX roman is inspected
    too: DETR's CMR10 ' as ˆ' splits before its hat. Named math functions,
    single-letter variables, digits, Unicode glyphs, uppercase indices and
    camel-case identifiers stay mathematical. This is a lexical heuristic, not
    a general math parser; ambiguous unknown identifiers cannot be guaranteed.

    Inject matching original rawdict chars upstream, once per page. A split
    part's bbox is its char-bbox union and origin is its first original char's
    origin; font, size, flags and other metadata remain unchanged. Text and chars
    are lossless; inputs are not mutated and source char dictionaries are reused
    read-only. There are no page API calls, font changes or estimated positions.

    Missing/invalid chars leave mixed spans UNSPLIT with original geometry,
    is_math=True, math_diagnostic, and prose_ranges (text offsets only). Surface
    the diagnostic; never claim that fallback bbox is prose-free. Give explicit
    is_math=False precedence over font and neighbouring-subscript heuristics.
    """
    result = []
    for original in spans:
        chars = original.get("chars")
        text = original.get("text")
        if text is None:
            text = "".join(char.get("c", "") for char in (chars or []))
        span = dict(original, text=text)
        font = span.get("font", "")
        if not (_MATH_FONT.match(font) or _TEX_ROMAN.match(font)):
            result.append(dict(span, is_math=False))
            continue
        states = _classes(text)
        if not states or all(states) or not any(states):
            result.append(dict(span, is_math=bool(states and states[0])))
            continue
        if not chars:
            result.append(_diagnostic(span, text, states, "mixed_span_requires_rawdict_chars"))
            continue
        if "".join(char.get("c", "") for char in chars) != text:
            result.append(_diagnostic(span, text, states, "chars_text_mismatch"))
            continue
        glyph_states = []
        offset = 0
        error = None
        for char in chars:
            glyph_text = char.get("c", "")
            chunk = states[offset:offset+len(glyph_text)]
            offset += len(glyph_text)
            if not chunk or any(state != chunk[0] for state in chunk):
                error = "classification_splits_source_glyph"
                break
            bbox, origin = char.get("bbox"), char.get("origin")
            try:
                valid = (len(bbox) == 4 and len(origin) == 2
                         and all(math.isfinite(x) for x in (*bbox, *origin))
                         and bbox[0] <= bbox[2] and bbox[1] <= bbox[3])
            except (TypeError, ValueError):
                valid = False
            if not valid:
                error = "incomplete_or_invalid_char_geometry"
                break
            glyph_states.append(chunk[0])
        if error:
            result.append(_diagnostic(span, text, states, error))
            continue
        start = 0
        for stop in range(1, len(chars)+1):
            if stop < len(chars) and glyph_states[stop] == glyph_states[start]:
                continue
            group = chars[start:stop]
            boxes = [char["bbox"] for char in group]
            bbox = (min(box[0] for box in boxes), min(box[1] for box in boxes),
                    max(box[2] for box in boxes), max(box[3] for box in boxes))
            result.append(dict(span, text="".join(char["c"] for char in group),
                               chars=list(group), bbox=bbox,
                               origin=tuple(group[0]["origin"]),
                               is_math=glyph_states[start],math_split=True))
            start = stop
    return result
