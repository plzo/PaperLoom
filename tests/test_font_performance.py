"""Font subset fidelity and bounded, caller-independent byte reuse."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import re
import threading
from unittest.mock import Mock

from fontTools import subset
from fontTools.ttLib import TTFont
import pymupdf as fitz
import pytest

from paperloom import fonts
from paperloom.models import Block
from paperloom.pdf_engine import _markup


@pytest.fixture(autouse=True)
def empty_font_cache():
    with fonts._LOCK:
        fonts._CACHE.clear()
        fonts._CACHE_BYTES = 0
    yield
    with fonts._LOCK:
        fonts._CACHE.clear()
        fonts._CACHE_BYTES = 0


def test_subset_preserves_outlines_gids_cmap_and_skips_second_subset(monkeypatch):
    path = fonts.Path(fonts.__file__).resolve().parents[1] / "assets/fonts" / fonts._FONT_FILENAME
    text = "首字中文更車\U0002000b αβ é ±"
    archive = fonts.font_archive(text)
    data = archive.read_entry(fonts._FONT_FILENAME)
    with TTFont(path, lazy=True) as source, TTFont(BytesIO(data)) as result:
        original = source.getBestCmap()
        actual = result.getBestCmap()
        required = set(map(ord, text)) | set(range(32, 127))
        assert set(actual) == required & set(original)
        for character in required & set(original):
            assert result.getGlyphID(actual[character]) == source.getGlyphID(original[character])
            if not chr(character).isspace():
                charstring = result["CFF "].cff[0].CharStrings[actual[character]]
                charstring.decompile()
                assert charstring.program != ["endchar"]
        # These share glyph IDs with requested ordinary Han characters. Keeping
        # them would let MuPDF pick the wrong Unicode for ToUnicode extraction.
        assert original[0xF901] == original[ord("更")]
        assert original[0xF902] == original[ord("車")]
        for table in result["cmap"].tables:
            if table.isUnicode():
                assert set(table.cmap) <= required
        names = [record.toUnicode() for record in result["name"].names if record.nameID in (1, 3, 4, 6)]
        assert names and len(set(names)) == 1
        assert re.fullmatch(r"[A-Z]{6}\+PaperLoomSerif-[0-9a-f]{12}", names[0])
        assert result["head"].modified == source["head"].modified
        assert result["head"].xMin == source["head"].xMin
        assert result["head"].yMax == source["head"].yMax
        # Compare actual vector outlines, not just nonzero GIDs: retained glyphs
        # must not be accidentally replaced with the empty retain_gids slots.
        from fontTools.pens.recordingPen import DecomposingRecordingPen

        source_glyphs = source.getGlyphSet()
        result_glyphs = result.getGlyphSet()
        for character in (ord("首"), ord("更"), ord("車"), 0x2000B):
            before = DecomposingRecordingPen(source_glyphs)
            after = DecomposingRecordingPen(result_glyphs)
            source_glyphs[original[character]].draw(before)
            result_glyphs[actual[character]].draw(after)
            assert before.value == after.value

    # This MuPDF version already truncates supplementary ToUnicode entries in
    # the baseline. Check supplementary glyph fidelity above, and BMP roundtrip
    # (including the first Han character and compatibility aliases) here.
    rendered_text = text.replace("\U0002000b", "")
    markup, css = _markup(Block("b", 0, (30, 30, 570, 200), "source", 12), rendered_text)
    with fitz.open() as document:
        page = document.new_page(width=600, height=240)
        assert page.insert_htmlbox((30, 30, 570, 200), markup, css=css, archive=archive)[0] >= 0
        assert page.get_text().strip() == rendered_text
        assert all(re.match(r"^[A-Z]{6}\+", item[3]) for item in page.get_fonts())
        unexpected_subset = Mock(side_effect=AssertionError("custom CFF subset twice"))
        monkeypatch.setattr(subset, "main", unexpected_subset)
        assert document.subset_fonts(fallback=True) == 0
        unexpected_subset.assert_not_called()
        assert page.get_text().strip() == rendered_text
        assert page.get_pixmap().samples

    # Compatibility codepoints themselves remain supported when requested.
    compatibility = fonts.font_archive("更車")
    with TTFont(BytesIO(compatibility.read_entry(fonts._FONT_FILENAME))) as result:
        assert {0xF901, 0xF902} <= set(result.getBestCmap())
        assert ord("更") not in result.getBestCmap()
        assert ord("車") not in result.getBestCmap()
    with fitz.open() as document:
        page = document.new_page()
        markup, css = _markup(Block("b", 0, (30, 30, 400, 100), "source", 12), "更車")
        page.insert_htmlbox((30, 30, 400, 100), markup, css=css, archive=compatibility)
        assert page.get_text().strip() == "更車"


def test_charset_reuse_subsets_once_and_returns_independent_archives(monkeypatch):
    real_subset = subset.Subsetter.subset
    calls = []

    def counted_subset(self, font):
        calls.append(None)
        return real_subset(self, font)

    monkeypatch.setattr(subset.Subsetter, "subset", counted_subset)
    first = fonts.font_archive("中文字体 ABC")
    second = fonts.font_archive("体字文中中 CBA")
    third = fonts.font_archive("中文字体 ABC" * 3)
    assert len(calls) == 1
    assert first is not second and second is not third
    data = first.read_entry(fonts._FONT_FILENAME)
    assert second.read_entry(fonts._FONT_FILENAME) == data
    assert third.read_entry(fonts._FONT_FILENAME) == data
    first.add((b"caller-only", "private.txt"))
    assert first.has_entry("private.txt")
    assert not second.has_entry("private.txt")
    assert not third.has_entry("private.txt")
    fonts.font_archive("不同字符")
    assert len(calls) == 2
    assert len(fonts._CACHE) == 2
    assert all(type(value) is bytes for value in fonts._CACHE.values())


def test_ascii_keeps_current_css_font_resource_and_base_charset(monkeypatch):
    real_subset = fonts._subset_font
    calls = Mock(wraps=real_subset)
    monkeypatch.setattr(fonts, "_subset_font", calls)
    first = fonts.font_archive("ASCII only 123")
    second = fonts.font_archive("~! Completely different ASCII")
    assert calls.call_count == 1
    data = first.read_entry(fonts._FONT_FILENAME)
    assert data == second.read_entry(fonts._FONT_FILENAME)
    assert len(data) < 100_000
    with TTFont(BytesIO(data)) as font:
        assert set(range(32, 127)) <= set(font.getBestCmap())
    text = "ASCII only 123"
    markup, css = _markup(Block("b", 0, (20, 20, 480, 100), "source", 12), text)
    with fitz.open() as document:
        page = document.new_page(width=500, height=150)
        page.insert_htmlbox((20, 20, 480, 100), markup, css=css, archive=second)
        assert page.get_text().strip() == text
        assert all("PaperLoomSerif" in item[3] for item in page.get_fonts())


@pytest.mark.parametrize("limit", ["entries", "bytes"])
def test_lru_is_bounded_and_refreshes_hits(monkeypatch, limit):
    # Small artificial buffers exercise the exact eviction logic without
    # performing many expensive real font subsets or retaining 16 MiB in tests.
    # Scale the byte budget down, but use the exact production eviction logic.
    if limit == "bytes":
        monkeypatch.setattr(fonts, "_CACHE_MAX_BYTES", 100)
    size = 4 if limit == "entries" else fonts._CACHE_MAX_BYTES // 3 + 1
    capacity = fonts._CACHE_MAX_ENTRIES if limit == "entries" else 2
    calls = Mock(return_value=b"x" * size)
    monkeypatch.setattr(fonts, "_subset_font", calls)
    monkeypatch.setattr(fonts.fitz, "Archive", lambda entry: entry)
    characters = [chr(0x4E00 + index) for index in range(capacity + 1)]
    for character in characters[:capacity]:
        fonts.font_archive(character)
    fonts.font_archive(characters[0])  # A hit makes the first entry most recent.
    fonts.font_archive(characters[-1])
    assert calls.call_count == capacity + 1
    assert len(fonts._CACHE) == capacity
    assert len(fonts._CACHE) <= 8
    assert fonts._CACHE_BYTES == sum(map(len, fonts._CACHE.values()))
    assert fonts._CACHE_BYTES < 16 * 1024 * 1024
    fonts.font_archive(characters[0])
    assert calls.call_count == capacity + 1
    fonts.font_archive(characters[1])  # The least-recent entry was evicted.
    assert calls.call_count == capacity + 2
    assert fonts._CACHE_BYTES < fonts._CACHE_MAX_BYTES
    monkeypatch.setattr(fonts, "_subset_font", Mock(return_value=b"x" * fonts._CACHE_MAX_BYTES))
    before = list(fonts._CACHE.items())
    fonts.font_archive("超")
    assert list(fonts._CACHE.items()) == before  # Oversized entries are not cached.


def test_concurrent_same_charset_has_one_builder_and_fresh_results(monkeypatch):
    start = threading.Barrier(6)
    entered = threading.Event()
    release = threading.Event()
    calls = Mock()

    def build(path, characters):
        calls(path, characters)
        entered.set()
        assert release.wait(timeout=5)
        return b"immutable subset"

    # Test synchronization independently of MuPDF; even test Archive objects
    # must not be shared between threads, and real archives are checked above.
    monkeypatch.setattr(fonts, "_subset_font", build)
    monkeypatch.setattr(fonts.fitz, "Archive", lambda entry: {"entry": entry})

    def request(index):
        start.wait(timeout=5)
        return fonts.font_archive("中文 ABC" if index % 2 else "文中中 CBA")

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(request, index) for index in range(6)]
        try:
            assert entered.wait(timeout=5)
        finally:
            release.set()
        results = [future.result(timeout=5) for future in futures]
    assert calls.call_count == 1
    assert len({id(value) for value in results}) == 6
    assert all(value["entry"][0] == b"immutable subset" for value in results)
    assert len(fonts._CACHE) == 1
