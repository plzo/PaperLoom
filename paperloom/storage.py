"""Local state, atomic page cache and Windows account-bound secret storage."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from .models import PageResult, Settings


def app_root() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]


def data_root() -> Path:
    root = app_root()
    if (root / "portable.flag").exists():
        path = root / "data"
    elif not getattr(sys, "frozen", False):
        path = root / "local-only" / "user-data"
    else:
        path = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PaperLoom"
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(value: bytes, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("当前平台不支持 Windows DPAPI；密钥仅在本次会话使用。")
    buffer = ctypes.create_string_buffer(value)
    source = _Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = _Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # CRYPTPROTECT_UI_FORBIDDEN; no plaintext fallback, bound to current Windows user.
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel.LocalFree(target.pbData)


def save_settings(settings: Settings, remember: bool = True) -> None:
    data = asdict(settings)
    key = data.pop("api_key")
    if key and remember:
        data["protected_key"] = base64.b64encode(_dpapi(key.encode(), True)).decode()
    data["remember_key"] = remember
    atomic_json(data_root() / "settings.json", data)


def load_settings() -> tuple[Settings, bool, str]:
    path = data_root() / "settings.json"
    if not path.exists():
        return Settings(), True, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        encrypted = data.pop("protected_key", "")
        remember = data.pop("remember_key", True)
        warning = ""
        if encrypted:
            try:
                data["api_key"] = _dpapi(base64.b64decode(encrypted), False).decode()
            except Exception:
                warning = "已保存的密钥无法解密（可能更换了电脑或 Windows 账户），请重新填写。"
        known = Settings.__dataclass_fields__
        return Settings(**{k: v for k, v in data.items() if k in known}), remember, warning
    except (ValueError, OSError, TypeError):
        return Settings(), True, "设置文件损坏，已使用默认设置。"


def file_digest(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class DocumentCache:
    VERSION = "layout-v7-native-math-region-ocr"

    def __init__(self, digest: str, settings: Settings):
        self.path = data_root() / "cache" / digest / (self.VERSION + "-" + settings.fingerprint())
        self.path.mkdir(parents=True, exist_ok=True)

    def page_pdf(self, index: int) -> Path:
        return self.path / f"page-{index + 1:04d}.pdf"

    def save(self, result: PageResult) -> None:
        atomic_json(self.path / f"page-{result.page + 1:04d}.json", result.to_dict())

    def load(self, index: int) -> PageResult | None:
        path = self.path / f"page-{index + 1:04d}.json"
        try:
            result = PageResult.from_dict(json.loads(path.read_text(encoding="utf-8")))
            return result if result.state in ("complete", "warning") and self.page_pdf(index).exists() else None
        except (OSError, ValueError, TypeError, KeyError):
            return None


def parse_pages(value: str, count: int) -> list[int]:
    value = value.strip().replace("，", ",").replace("–", "-")
    if not value:
        return list(range(count))
    pages: set[int] = set()
    try:
        for token in value.split(","):
            ends = token.strip().split("-")
            if len(ends) == 1:
                start = end = int(ends[0])
            elif len(ends) == 2:
                start, end = map(int, ends)
            else:
                raise ValueError
            if not 1 <= start <= end <= count:
                raise ValueError
            pages.update(range(start - 1, end))
    except ValueError:
        raise ValueError(f"页码应为 1–{count}，例如：1-3,5。") from None
    return sorted(pages)
