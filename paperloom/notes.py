"""Content-digest-bound notes and lossless original-PDF annotation export.

Pages are zero-based; bbox values are PDF points in the rotated reading view
(not screen pixels). Pass storage.file_digest(source_path) to NoteStore.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from uuid import uuid4

import pymupdf as fitz

from . import storage


# Shared across instances: each mutation reloads under the same process-wide lock.
_LOCK = threading.RLock()
_EXPORT_LOCK = threading.RLock()


def _fields(page: int, bbox, text: str, kind: str, quote: str) -> dict:
    if type(page) is not int or page < 0:
        raise ValueError("笔记页码必须是从 0 开始的非负整数。")
    try:
        if len(bbox) != 4 or any(isinstance(value, (str, bytes, bool)) for value in bbox):
            raise ValueError
        rect = [float(value) for value in bbox]
        if (not all(math.isfinite(value) for value in rect)
                or rect[0] >= rect[2] or rect[1] >= rect[3]):
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("笔记区域应为四个有限坐标，且宽度、高度均大于 0。") from exc
    if kind not in ("note", "highlight"):
        raise ValueError("标记类型仅支持 note（笔记）或 highlight（高亮）。")
    if not isinstance(text, str) or not isinstance(quote, str):
        raise ValueError("笔记正文和引用必须是文本。")
    return {"page": page, "bbox": rect, "kind": kind, "text": text, "quote": quote}


class NoteStore:
    """Persist notes by content digest, independent of a PDF's name or location.

    Locks coordinate threads in this process, including separate NoteStore
    instances. Damaged JSON raises ValueError rather than replacing user notes.
    """

    def __init__(self, digest: str):
        if not isinstance(digest, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", digest):
            raise ValueError("文档摘要无效，请使用 storage.file_digest() 的结果。")
        self.digest = digest
        self.path = storage.data_root() / "notes" / f"{digest}.json"

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"笔记文件损坏：{self.path}。请保留文件并检查或恢复备份。") from exc
        try:
            if data["digest"] != self.digest or not isinstance(data["notes"], list):
                raise ValueError
            records = data["notes"]
            ids = set()
            for item in records:
                if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                        or not item["id"] or item["id"] in ids
                        or not isinstance(item.get("created"), str) or not item["created"]):
                    raise ValueError
                _fields(item["page"], item["bbox"], item["text"], item["kind"], item["quote"])
                ids.add(item["id"])
            return records
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"笔记文件格式无效：{self.path}。未覆盖已有笔记。") from exc

    def _save(self, records: list[dict]) -> None:
        storage.atomic_json(self.path, {"digest": self.digest, "notes": records})

    def add(self, page: int, bbox, text: str = "", kind: str = "note", quote: str = "") -> dict:
        """Save a note and return id/page/bbox/kind/text/quote/created."""
        record = {"id": uuid4().hex, **_fields(page, bbox, text, kind, quote),
                  "created": datetime.now(timezone.utc).isoformat()}
        with _LOCK:
            records = self._load()
            records.append(record)
            self._save(records)
        return record

    def list(self, page: int | None = None) -> list[dict]:
        """Return independent records, in creation order, optionally on one page."""
        if page is not None and (type(page) is not int or page < 0):
            raise ValueError("笔记页码必须是从 0 开始的非负整数。")
        with _LOCK:
            return [item for item in self._load() if page is None or item["page"] == page]

    def update(self, id: str, text: str) -> dict:
        """Update only the text; return the saved note, or raise KeyError."""
        if not isinstance(text, str):
            raise ValueError("笔记正文必须是文本。")
        with _LOCK:
            records = self._load()
            for item in records:
                if item["id"] == id:
                    item["text"] = text
                    self._save(records)
                    return item
            raise KeyError(f"未找到笔记：{id}")

    def delete(self, id: str) -> bool:
        """Return whether a note was removed; never alter the source PDF."""
        with _LOCK:
            records = self._load()
            remaining = [item for item in records if item["id"] != id]
            if len(remaining) == len(records):
                return False
            self._save(remaining)
            return True


def _protect_source(source: Path, target: Path) -> None:
    if source == target or (target.exists() and os.path.samefile(source, target)):
        raise ValueError("不能覆盖原始 PDF，请选择其他文件名。")


def export_annotated_pdf(source_path: str | Path, destination: str | Path,
                         notes: list[dict]) -> None:
    """Annotate the original document, never translated pages, then replace atomically.

    Preserve pages, outlines and links by opening and saving the source document
    directly. An unsuccessful export leaves an existing destination untouched.
    """
    source = Path(source_path).expanduser().resolve()
    target = Path(destination).expanduser().resolve()
    with _EXPORT_LOCK:
        _protect_source(source, target)
        temporary = None
        try:
            with fitz.open(source) as doc:
                if not doc.is_pdf:
                    raise ValueError("标记导出仅支持 PDF 文档。")
                if doc.needs_pass:
                    raise ValueError("PDF 已加密，需先解密后再导出标记。")
                for item in notes:
                    if not isinstance(item, dict):
                        raise ValueError("导出笔记必须是包含页码和区域的记录。")
                    try:
                        record = _fields(item["page"], item["bbox"], item.get("text", ""),
                                         item.get("kind", "note"), item.get("quote", ""))
                    except KeyError as exc:
                        raise ValueError("导出笔记缺少页码或区域。") from exc
                    if record["page"] >= len(doc):
                        raise ValueError(f"笔记页码超出 PDF 范围：{record['page'] + 1}。")
                    page = doc[record["page"]]
                    rect = fitz.Rect(record["bbox"])
                    if record["kind"] == "highlight":
                        annot = page.add_highlight_annot(rect * page.derotation_matrix)
                    else:
                        point = rect.top_left * page.derotation_matrix
                        annot = page.add_text_annot(point, record["text"])
                    # Pass Python Unicode, not encoded bytes: PDF /Contents is Unicode.
                    annot.set_info(content=record["text"], subject=record["quote"])
                    annot.update()
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(dir=target.parent, suffix=".pdf")
                os.close(fd)
                doc.save(temporary, garbage=4, deflate=True)
            # Close all MuPDF handles before replacing the output on Windows.
            _protect_source(source, target)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
