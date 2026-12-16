"""Lossless splitting, exact source geometry and real-paper regressions."""
from copy import deepcopy
from pathlib import Path

import pymupdf as fitz
import pytest

from paperloom.math_spans import split_mixed_spans


def _span(text, font="CMMI10"):
    x = 40.0
    chars = []
    for char in text:
        width = 2.0 if char in "il " else 7.0
        chars.append({"c": char, "origin": (x, 80.), "bbox": (x, 71., x+width, 82.)})
        x += width
    return {"text": text, "font": font, "size": 10, "flags": 4,
            "bbox": (40., 71., x, 82.), "origin": (40., 80.), "chars": chars}


def _math_text(parts):
    return "".join(part["text"] for part in parts if part["is_math"])


def test_mixed_words_are_lossless_with_original_metadata():
    original = _span("x as y and softmax(z) where size cube")
    before = deepcopy(original)
    parts = split_mixed_spans([original])
    assert "".join(part["text"] for part in parts) == original["text"]
    assert _math_text(parts) == "xysoftmax(z)"
    assert original == before
    for part in parts:
        for key in ("font", "size", "flags"):
            assert part[key] == original[key]
        assert part["origin"] == part["chars"][0]["origin"]
        assert part["text"] == "".join(char["c"] for char in part["chars"])
        assert part["bbox"][0] == min(char["bbox"][0] for char in part["chars"])
        assert part["bbox"][2] == max(char["bbox"][2] for char in part["chars"])
    assert split_mixed_spans(parts) == parts


@pytest.mark.parametrize("text", ["softmax", "LayerNorm", "Sublayer", "Attention", "arg log",
                                   "x", "a", "mIoU", "LGA", "dk", "dv", "ci", "xy",
                                   "α∑β² + 123 = ∞", "argmax(x)"])
def test_functions_variables_indices_and_unicode_stay_math(text):
    original = _span(text)
    parts = split_mixed_spans([original])
    assert len(parts) == 1
    assert parts[0]["is_math"] is True
    assert parts[0]["bbox"] == original["bbox"]
    assert parts[0]["origin"] == original["origin"]


@pytest.mark.parametrize("text", ["as", "and", "where", "for", "size cube", "deﬁned in"])
def test_whole_prose_in_math_font_needs_no_char_geometry(text):
    original = _span(text)
    original.pop("chars")
    parts = split_mixed_spans([original])
    assert len(parts) == 1
    assert parts[0]["text"] == text
    assert parts[0]["is_math"] is False
    assert "math_diagnostic" not in parts[0]


def test_regular_font_stays_whole_and_translatable():
    original = _span("cloud segmentation and can be formalized as", "NimbusRomNo9L-Regu")
    assert split_mixed_spans([original]) == [dict(original, is_math=False)]


def test_roman_prose_delimiters_and_hat():
    parts = split_mixed_spans([_span("(x) and softmax(y), where z", "CMR10")])
    assert _math_text(parts) == "(x)softmax(y)z"
    parts = split_mixed_spans([_span(" as ˆ", "CMR10")])
    assert [(p["text"], p["is_math"]) for p in parts] == [(" as ", False), ("ˆ", True)]


def test_missing_chars_does_not_invent_split_geometry():
    original = _span("x where y")
    original.pop("chars")
    parts = split_mixed_spans([original])
    assert len(parts) == 1
    for key in ("text", "bbox", "origin", "font"):
        assert parts[0][key] == original[key]
    assert parts[0]["is_math"] is True
    assert parts[0]["math_diagnostic"] == "mixed_span_requires_rawdict_chars"
    assert parts[0]["prose_ranges"] == [(1, 8)]


@pytest.mark.parametrize("failure", ["text", "bbox", "origin"])
def test_invalid_chars_are_diagnostic(failure):
    original = _span("x as y")
    if failure == "text":
        original["chars"][0]["c"] = "z"
    else:
        original["chars"][0].pop(failure)
    parts = split_mixed_spans([original])
    assert len(parts) == 1
    assert parts[0]["bbox"] == original["bbox"]
    assert "math_diagnostic" in parts[0]


def test_rawdict_and_superscript_geometry_are_preserved():
    original = _span("x2 as y")
    original.pop("text")
    original["chars"][1]["origin"] = (47., 76.)
    original["chars"][1]["bbox"] = (47., 69., 51., 77.)
    parts = split_mixed_spans([original])
    assert parts[0]["text"] == "x2"
    assert parts[0]["bbox"] == (40., 69., 51., 82.)
    assert parts[0]["chars"][1] == original["chars"][1]
    assert "".join(part["text"] for part in parts) == "x2 as y"
    assert split_mixed_spans([]) == []


def _real_spans(filename, page_index):
    path = Path(__file__).resolve().parents[1] / "paper" / filename
    if not path.exists():
        pytest.skip("Local reproduction PDF is not installed")
    with fitz.open(path) as doc:
        return [dict(span, text="".join(char["c"] for char in span["chars"]))
                for block in doc[page_index].get_text("rawdict")["blocks"]
                for line in block.get("lines", []) for span in line["spans"]]


def test_real_af5_prose_is_not_in_a_math_font():
    spans = _real_spans("Voxel-2021-CVPR-AF2S3Net.skit.no1.pdf", 4)
    prose = next(s for s in spans if s["text"] == "cloud segmentation and can be formalized as")
    assert prose["font"] == "NimbusRomNo9L-Regu"
    assert prose["bbox"] == pytest.approx((308.862, 667.579, 499.845, 677.542), abs=.002)
    assert split_mixed_spans([prose]) == [dict(prose, is_math=False)]
    cube = next(s for s in spans if s["text"] == "size cube). Parameter")
    assert cube["font"] == "NimbusRomNo9L-Regu"
    assert cube["bbox"] == pytest.approx((308.862, 341.701, 396.384, 351.664), abs=.002)
    for span in spans:
        if span["text"].strip() in ("LGA", "mIoU"):
            assert split_mixed_spans([span])[0]["is_math"] is True


def test_real_detr5_as_hat_uses_original_char_box():
    spans = _real_spans("End-to-End Object Detection with Transformers.pdf", 4)
    mixed = next(span for span in spans if span["text"] == " as ˆ")
    assert mixed["font"] == "CMR10"
    assert mixed["bbox"] == pytest.approx((304.065, 375.500, 329.642, 386.958), abs=.002)
    parts = split_mixed_spans([mixed])
    assert [(p["text"], p["is_math"]) for p in parts] == [(" as ", False), ("ˆ", True)]
    hat = next(char for char in mixed["chars"] if char["c"] == "ˆ")
    assert parts[1]["bbox"] == hat["bbox"]
    assert parts[1]["origin"] == hat["origin"]
    assert parts[1]["font"] == mixed["font"]


def test_real_attention4_and_is_already_separate_prose():
    spans = _real_spans("Attention Is All You Need.pdf", 3)
    prose = next(s for s in spans if s["text"] == " and" and 420 < s["bbox"][0] < 421)
    variable = next(s for s in spans if s["text"] == " V" and 437 < s["bbox"][0] < 439)
    assert prose["font"] == "NimbusRomNo9L-Regu"
    assert prose["bbox"] == pytest.approx((420.295, 429.791, 437.927, 439.769), abs=.002)
    assert split_mixed_spans([prose, variable]) == [dict(prose, is_math=False), dict(variable, is_math=True)]
