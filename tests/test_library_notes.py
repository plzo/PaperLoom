"""Local-only persistence and original-PDF annotation export regressions."""
from concurrent.futures import ThreadPoolExecutor
import os
import shutil

import pymupdf as fitz
import pytest

from paperloom import library, notes, storage
from paperloom.notes import NoteStore, export_annotated_pdf


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setattr(storage, "data_root", lambda: root)
    return root


def make_pdf(path, rotation=0):
    with fitz.open() as doc:
        for index in range(2):
            page = doc.new_page(width=500, height=700)
            page.insert_text((40, 100), f"Original page {index + 1}")
        doc[0].set_rotation(rotation)
        doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(30, 30, 80, 50),
                            "page": 1, "to": fitz.Point(0, 0)})
        doc[1].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30, 30, 80, 50),
                            "uri": "https://example.org/paper"})
        doc.set_toc([[1, "First page", 1], [1, "Second page", 2]])
        doc.set_metadata({"title": "Original paper"})
        doc.save(path)


def test_recent_deduplicates_normalized_paths_and_keeps_missing_files(tmp_path, isolated_data):
    source = tmp_path / "paper.pdf"
    make_pdf(source)
    library.record_recent(source, "论文", 1)
    alternate = source.parent / "unused" / ".." / source.name
    library.record_recent(alternate, "更新标题", 0)
    if os.name == "nt":
        library.record_recent(str(source).upper(), "更新标题", 0)
    recent = library.recent_documents()
    assert len(recent) == 1
    assert set(recent[0]) == {"path", "title", "page", "last_opened", "exists"}
    assert recent[0]["path"] == os.path.normcase(str(source.resolve()))
    assert recent[0]["title"] == "更新标题"
    assert recent[0]["page"] == 0 and recent[0]["last_opened"]
    assert recent[0]["exists"] is True
    assert (isolated_data / "recent.json").is_file()
    missing = tmp_path / "missing.pdf"
    library.record_recent(missing)
    assert library.recent_documents()[0]["exists"] is False
    library.remove_recent(source)
    assert source.is_file()
    assert len(library.recent_documents()) == 1
    library.remove_recent(missing)
    library.remove_recent(missing)  # Repeated removal is harmless.
    assert library.recent_documents() == []


def test_recent_limits_twenty_and_moves_updated_entry_first(tmp_path):
    for index in range(25):
        library.record_recent(tmp_path / f"paper-{index}.pdf", page=index)
    recent = library.recent_documents()
    assert len(recent) == 20
    assert [item["page"] for item in recent] == list(range(24, 4, -1))
    library.record_recent(tmp_path / "paper-5.pdf", page=99)
    assert library.recent_documents()[0]["page"] == 99
    assert len(library.recent_documents()) == 20


def test_notes_reopen_update_delete_and_digest_identity(tmp_path, isolated_data):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    original = source.read_bytes()
    digest = storage.file_digest(source)
    store = NoteStore(digest)
    first = store.add(0, (40, 60, 100, 90), "中文笔记：注意公式 α", quote="原文引用")
    assert set(first) == {"id", "page", "bbox", "kind", "text", "quote", "created"}
    second = store.add(1, (30, 50, 90, 75), kind="highlight")
    assert NoteStore(digest).list() == [first, second]
    assert NoteStore(digest).list(page=1) == [second]
    assert store.path == isolated_data / "notes" / f"{digest}.json"
    assert "中文笔记" in store.path.read_text(encoding="utf-8")
    # Renaming / copying content does not orphan its notes.
    moved = tmp_path / "renamed.pdf"
    shutil.copyfile(source, moved)
    assert NoteStore(storage.file_digest(moved)).list() == [first, second]
    # Replacing a file at the same path does not inherit the old document's notes.
    with fitz.open(source) as doc:
        doc.set_metadata({"title": "Different document"})
        replacement = tmp_path / "replacement.pdf"
        doc.save(replacement)
    replacement.replace(source)
    different = NoteStore(storage.file_digest(source))
    assert different.list() == []
    different.add(0, (0, 0, 20, 20), "另一文档")
    assert NoteStore(digest).list() == [first, second]
    source.write_bytes(original)
    updated = NoteStore(digest).update(first["id"], "保存后的中文内容")
    assert updated["created"] == first["created"]
    assert store.list(page=0)[0]["text"] == "保存后的中文内容"
    # Returned records must not expose mutable in-memory store state.
    updated["bbox"][0] = 999
    assert store.list(page=0)[0]["bbox"][0] == 40
    assert store.delete(second["id"]) is True
    assert NoteStore(digest).delete(second["id"]) is False
    with pytest.raises(KeyError):
        store.update("missing", "text")
    assert source.read_bytes() == original


@pytest.mark.parametrize("payload", ["{broken", "[]", '{"documents":[{}]}'])
def test_recent_corruption_is_reported_without_overwriting(isolated_data, tmp_path, payload):
    isolated_data.mkdir(parents=True)
    target = isolated_data / "recent.json"
    target.write_text(payload, encoding="utf-8")
    for operation in (library.recent_documents,
                      lambda: library.record_recent(tmp_path / "paper.pdf"),
                      lambda: library.remove_recent(tmp_path / "paper.pdf")):
        with pytest.raises(ValueError, match="最近文档记录"):
            operation()
        assert target.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize("payload", ["{broken", "[]", '{"digest":"abc","notes":[{}]}'])
def test_note_corruption_is_reported_without_overwriting(isolated_data, payload):
    store = NoteStore("abc")
    store.path.parent.mkdir(parents=True)
    store.path.write_text(payload, encoding="utf-8")
    for operation in (store.list, lambda: store.add(0, (0, 0, 20, 20)),
                      lambda: store.update("missing", "text"), lambda: store.delete("missing")):
        with pytest.raises(ValueError, match="笔记文件"):
            operation()
        assert store.path.read_text(encoding="utf-8") == payload


def test_invalid_note_inputs_are_rejected():
    for digest in ("", "../escape", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            NoteStore(digest)
    store = NoteStore("abc")
    for page, bbox in [(-1, (0, 0, 10, 10)), (True, (0, 0, 10, 10)),
                       (0, (0, 0, float("nan"), 20)), (0, (0, 0, 0, 20)),
                       (0, (0, 0, 20))]:
        with pytest.raises(ValueError):
            store.add(page, bbox)
    with pytest.raises(ValueError):
        store.add(0, (0, 0, 10, 10), kind="redact")


def test_threads_share_note_lock_across_instances_and_recent_updates(tmp_path):
    digest = "threaded"

    def add(index):
        NoteStore(digest).add(index % 2, (0, 0, 20, 20), str(index))
        library.record_recent(tmp_path / f"thread-{index}.pdf")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(add, range(16)))
    records = NoteStore(digest).list()
    assert len(records) == 16
    assert {item["text"] for item in records} == {str(index) for index in range(16)}
    assert len(library.recent_documents()) == 16


def test_failed_atomic_json_write_preserves_notes_and_recent(tmp_path, monkeypatch):
    store = NoteStore("abc")
    store.add(0, (0, 0, 20, 20), "old")
    library.record_recent(tmp_path / "first.pdf")
    note_bytes = store.path.read_bytes()
    recent_path = storage.data_root() / "recent.json"
    recent_bytes = recent_path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError):
        store.add(0, (0, 0, 20, 20), "new")
    with pytest.raises(OSError):
        library.record_recent(tmp_path / "second.pdf")
    assert store.path.read_bytes() == note_bytes
    assert recent_path.read_bytes() == recent_bytes
    assert not list(storage.data_root().rglob("*.tmp"))


def test_export_keeps_original_pages_outlines_links_and_unicode_notes(tmp_path):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    original = source.read_bytes()
    store = NoteStore(storage.file_digest(source))
    store.add(0, (40, 70, 180, 105), "重点高亮", kind="highlight", quote="Original page 1")
    store.add(1, (40, 120, 80, 150), "中文笔记，保留 α 和换行\n第二行", quote="原文引用")
    target = tmp_path / "annotated.pdf"
    target.write_bytes(b"old output")
    export_annotated_pdf(source, target, store.list())
    assert source.read_bytes() == original
    with fitz.open(source) as before, fitz.open(target) as after:
        assert len(after) == len(before) == 2
        assert after.get_toc() == before.get_toc()
        assert after.metadata["title"] == before.metadata["title"]
        for first, second in zip(before, after):
            assert second.get_text() == first.get_text()
            first_links, second_links = first.get_links(), second.get_links()
            assert len(first_links) == len(second_links) == 1
            for key in ("kind", "page", "uri", "to"):
                assert second_links[0].get(key) == first_links[0].get(key)
        first_page, second_page = after[0], after[1]
        highlight = next(first_page.annots())
        text_note = next(second_page.annots())
        assert highlight.type[0] == fitz.PDF_ANNOT_HIGHLIGHT
        assert highlight.info["content"] == "重点高亮"
        assert text_note.type[0] == fitz.PDF_ANNOT_TEXT
        assert text_note.info["content"] == "中文笔记，保留 α 和换行\n第二行"
        assert text_note.info["subject"] == "原文引用"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_export_derotates_highlight_and_note_anchor(tmp_path, rotation):
    source = tmp_path / "rotated.pdf"
    target = tmp_path / "annotated.pdf"
    make_pdf(source, rotation)
    reading_rect = fitz.Rect(100, 150, 200, 180)
    note_rect = fitz.Rect(200, 220, 240, 250)
    export_annotated_pdf(source, target, [
        {"page": 0, "bbox": list(reading_rect), "kind": "highlight"},
        {"page": 0, "bbox": list(note_rect), "text": "旋转笔记"},
    ])
    with fitz.open(target) as doc:
        page = doc[0]
        assert page.rotation == rotation
        highlight, text_note = list(page.annots())
        # Highlight rect includes appearance padding; its quad is the exact selection.
        vertices = [fitz.Point(point) * page.rotation_matrix for point in highlight.vertices]
        displayed = fitz.Rect(min(p.x for p in vertices), min(p.y for p in vertices),
                              max(p.x for p in vertices), max(p.y for p in vertices))
        assert tuple(displayed) == pytest.approx(tuple(reading_rect), abs=0.01)
        # The fixed-size, no-rotate icon has a one-point inset. Check its
        # displayed anchor, not its unrotated top-left (which changes by 18pt).
        displayed_icon = text_note.rect * page.rotation_matrix
        assert tuple(displayed_icon.top_left) == pytest.approx(tuple(note_rect.top_left), abs=1.01)
        assert text_note.info["content"] == "旋转笔记"


def test_export_refuses_source_and_hardlink_alias(tmp_path):
    source = tmp_path / "source.pdf"
    make_pdf(source)
    original = source.read_bytes()
    with pytest.raises(ValueError, match="不能覆盖原始 PDF"):
        export_annotated_pdf(source, source, [])
    alias = tmp_path / "alias.pdf"
    try:
        os.link(source, alias)
    except OSError:
        pytest.skip("Hard links unavailable")
    with pytest.raises(ValueError, match="不能覆盖原始 PDF"):
        export_annotated_pdf(source, alias, [])
    assert source.read_bytes() == alias.read_bytes() == original


def test_failed_export_leaves_existing_output_and_original_untouched(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    target = tmp_path / "existing.pdf"
    make_pdf(source)
    original = source.read_bytes()
    target.write_bytes(b"keep existing output")
    with pytest.raises(ValueError, match="超出 PDF 范围"):
        export_annotated_pdf(source, target, [
            {"page": 0, "bbox": (0, 0, 20, 20)},
            {"page": 99, "bbox": (0, 0, 20, 20)},
        ])
    assert target.read_bytes() == b"keep existing output"

    def fail(*args, **kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(notes.os, "replace", fail)
    with pytest.raises(OSError):
        export_annotated_pdf(source, target, [])
    assert target.read_bytes() == b"keep existing output"
    assert source.read_bytes() == original
    assert {path.name for path in tmp_path.glob("*.pdf")} == {"source.pdf", "existing.pdf"}
