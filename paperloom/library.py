"""Thread-safe recent documents; removing an entry never removes its PDF."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading

from . import storage


_LOCK = threading.RLock()
_LIMIT = 20


def _normal_path(path: str | Path) -> str:
    if not str(path).strip():
        raise ValueError("文档路径不能为空。")
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _load(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"最近文档记录文件损坏：{path}。请保留文件并检查或恢复备份。") from exc
    try:
        records = data["documents"]
        if not isinstance(records, list):
            raise ValueError
        for item in records:
            if (not isinstance(item, dict)
                    or not isinstance(item.get("path"), str) or not item["path"]
                    or not Path(item["path"]).is_absolute()
                    or not isinstance(item.get("title"), str)
                    or type(item.get("page")) is not int or item["page"] < 0
                    or not isinstance(item.get("last_opened"), str)
                    or not item["last_opened"]):
                raise ValueError
        return records
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"最近文档记录格式无效：{path}。未覆盖已有记录。") from exc


def record_recent(path: str | Path, title: str = "", page: int = 0) -> None:
    """Move an absolute, normalized path to the front; page is zero-based."""
    normalized = _normal_path(path)
    if not isinstance(title, str):
        raise ValueError("文档标题必须是文本。")
    if type(page) is not int or page < 0:
        raise ValueError("最近阅读页码必须是从 0 开始的非负整数。")
    with _LOCK:
        target = storage.data_root() / "recent.json"
        records = _load(target)
        records = [item for item in records if _normal_path(item["path"]) != normalized]
        records.insert(0, {"path": normalized, "title": title, "page": page,
                           "last_opened": datetime.now(timezone.utc).isoformat()})
        storage.atomic_json(target, {"documents": records[:_LIMIT]})


def recent_documents() -> list[dict]:
    """Return newest first, including missing files with exists=False."""
    with _LOCK:
        records = _load(storage.data_root() / "recent.json")
        return [{"path": item["path"], "title": item["title"], "page": item["page"],
                 "last_opened": item["last_opened"], "exists": Path(item["path"]).is_file()}
                for item in records[:_LIMIT]]


def remove_recent(path: str | Path) -> None:
    """Remove only the recent-list entry, not the user-owned file."""
    normalized = _normal_path(path)
    with _LOCK:
        target = storage.data_root() / "recent.json"
        records = _load(target)
        remaining = [item for item in records if _normal_path(item["path"]) != normalized]
        if len(remaining) != len(records):
            storage.atomic_json(target, {"documents": remaining})
