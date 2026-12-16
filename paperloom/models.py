"""Shared, UI-independent data contracts."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json


@dataclass
class Block:
    id: str
    page: int
    bbox: tuple[float, float, float, float]
    text: str
    font_size: float = 10.0
    kind: str = "text"  # text, table, ocr
    color: tuple[float, float, float] = (0, 0, 0)
    background: tuple[float, float, float] = (1, 1, 1)
    rotation: int = 0
    erase_boxes: list[tuple[float, float, float, float]] = field(default_factory=list)
    placement: str = "overlay"
    inline_math: list[dict] = field(default_factory=list)
    keep_reason: str = ""
    align: str = "left"
    bold: bool = False


@dataclass
class PageResult:
    page: int
    blocks: list[Block] = field(default_factory=list)
    translations: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    formulas: list[dict] = field(default_factory=list)
    overflow: list[dict] = field(default_factory=list)
    state: str = "pending"  # pending, complete, warning, failed
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "PageResult":
        value = dict(value)
        value["blocks"] = [Block(**b) for b in value.get("blocks", [])]
        return cls(**value)


@dataclass
class Settings:
    protocol: str = "openai"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key: str = field(default="", repr=False)
    target_language: str = "简体中文"
    source_language: str = "自动识别"
    eye_mode: bool = False
    ocr_enabled: bool = True
    vision_enabled: bool = True
    timeout: int = 120
    glossary: str = ""
    parallel_pages: int = 2

    def validate(self) -> None:
        from urllib.parse import urlparse
        url = urlparse(self.base_url)
        if url.scheme not in ("https", "http") or not url.hostname:
            raise ValueError("请输入完整的 HTTP(S) 服务地址。")
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("服务地址不能含用户名、密码、查询参数或片段。")
        if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("非本机服务必须使用 HTTPS，以保护 API Key 和论文内容。")
        if self.protocol not in ("openai", "anthropic"):
            raise ValueError("不支持的接口协议。")
        if not self.model.strip():
            raise ValueError("请填写服务支持的模型名称。")
        if not self.api_key.strip() and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("请填写 API Key。")
        if not 1 <= self.parallel_pages <= 4:
            raise ValueError("同时处理页数应在 1–4 页之间。")
        if not 10 <= self.timeout <= 600:
            raise ValueError("超时时间应在 10–600 秒之间。")

    def fingerprint(self) -> str:
        # Credentials never enter a document/cache identifier.
        data = {k: v for k, v in asdict(self).items() if k not in ("api_key", "timeout", "eye_mode", "parallel_pages")}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:20]
