"""Explicit public price lookup and endpoint-scoped, user-approved price snapshots.

Rates are USD per million tokens. Public catalog prices are references, not a
third-party gateway's bill. Importing this module and reading saved prices never
uses the network. No API credential is accepted by any pricing API.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import storage

CATALOG_URL = "https://openrouter.ai/api/v1/models"
OFFICIAL_PRICE_URLS = {
    "openai": "https://openai.com/api/pricing/",
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing",
}


class PriceLookupError(ValueError):
    """Public catalog unavailable, invalid, or no unambiguous model match."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def endpoint_key(protocol: str, base_url: str, model: str) -> tuple[str, str, str]:
    """Match actual adapter roots, never retaining URL credentials or query data."""
    protocol = protocol.strip().lower()
    if protocol not in ("openai", "anthropic"):
        raise ValueError("不支持的接口协议。")
    url = urlsplit(base_url.strip())
    if (url.scheme not in ("http", "https") or not url.hostname or url.username
            or url.password or url.query or url.fragment):
        raise ValueError("服务地址必须是无密钥、无查询参数的 HTTP(S) 地址。")
    host = url.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    port = url.port
    if port is not None and (url.scheme, port) not in (("https", 443), ("http", 80)):
        host += ":" + str(port)
    path = url.path.rstrip("/")
    suffixes = ("/chat/completions",) if protocol == "openai" else ("/v1/messages", "/v1")
    for suffix in suffixes:
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    normalized = urlunsplit((url.scheme.lower(), host, path, "", ""))
    model = model.strip()
    if not model or len(model) > 512 or any(ord(c) < 32 for c in model):
        raise ValueError("请填写有效的模型名称。")
    return protocol, normalized, model


def _rate(value) -> Decimal | None:
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise ValueError
        result = Decimal(str(value))
        if not result.is_finite() or result < 0:
            raise ValueError
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("费率必须是非负有限数字；未知费率请留空。") from None


@dataclass(frozen=True)
class Price:
    protocol: str
    base_url: str
    model: str
    input: Decimal | None
    output: Decimal | None
    cache_read: Decimal | None = None
    cache_creation: Decimal | None = None
    currency: str = "USD"
    source: str = "手动设置"
    source_url: str = ""
    queried_at: str = ""
    reference_only: bool = False
    confirmed: bool = False
    catalog_model: str = ""

    def __post_init__(self):
        protocol, base_url, model = endpoint_key(self.protocol, self.base_url, self.model)
        object.__setattr__(self, "protocol", protocol)
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "model", model)
        for name in ("input", "output", "cache_read", "cache_creation"):
            object.__setattr__(self, name, _rate(getattr(self, name)))
        if self.currency.upper() != "USD":
            raise ValueError("当前仅支持 USD 费率，不能把其他币种当作美元累计。")
        object.__setattr__(self, "currency", "USD")

    def to_dict(self) -> dict:
        data = asdict(self)
        for name in ("input", "output", "cache_read", "cache_creation"):
            data[name] = str(data[name]) if data[name] is not None else None
        return data


def _connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path) if path is not None else storage.data_root() / "pricing.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.execute("""CREATE TABLE IF NOT EXISTS prices (
        protocol TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
        snapshot TEXT NOT NULL, PRIMARY KEY(protocol, base_url, model))""")
    return connection


def get_price(protocol: str, base_url: str, model: str, *, path: Path | None = None) -> Price | None:
    key = endpoint_key(protocol, base_url, model)
    connection = _connect(path)
    try:
        row = connection.execute("SELECT snapshot FROM prices WHERE protocol=? AND base_url=? AND model=?", key).fetchone()
        return Price(**json.loads(row[0])) if row else None
    finally:
        connection.close()


def get_endpoint_prices(protocol: str, base_url: str, *, path: Path | None = None) -> dict[str, Price]:
    """Freeze all endpoint rates before a request (including server-side fallbacks)."""
    protocol, base_url, _ = endpoint_key(protocol, base_url, "_")
    connection = _connect(path)
    try:
        rows = connection.execute("SELECT snapshot FROM prices WHERE protocol=? AND base_url=?", (protocol, base_url))
        prices = [Price(**json.loads(row[0])) for row in rows]
        return {price.model: price for price in prices}
    finally:
        connection.close()


def apply_price(price: Price, *, confirmed: bool = False, path: Path | None = None) -> Price:
    """Save a candidate only after the user accepts its endpoint-specific estimate."""
    if price.reference_only and not confirmed:
        raise ValueError("公开目录仅为参考，请先确认将此费率用于当前服务的估算。")
    price = replace(price, confirmed=True)
    connection = _connect(path)
    try:
        with connection:
            connection.execute("INSERT OR REPLACE INTO prices VALUES(?,?,?,?)",
                               (price.protocol, price.base_url, price.model,
                                json.dumps(price.to_dict(), ensure_ascii=False)))
    finally:
        connection.close()
    return price


def set_price(protocol: str, base_url: str, model: str, input, output,
              cache_read=None, cache_creation=None, currency: str = "USD",
              source: str = "手动设置", *, path: Path | None = None) -> Price:
    """User-entered rates, USD/million; None is unknown, explicit 0 means free."""
    return apply_price(Price(protocol, base_url, model, input, output, cache_read,
                             cache_creation, currency, source, queried_at=utc_now()), path=path)


def clear_price(protocol: str, base_url: str, model: str, *, path: Path | None = None) -> None:
    connection = _connect(path)
    try:
        with connection:
            connection.execute("DELETE FROM prices WHERE protocol=? AND base_url=? AND model=?",
                               endpoint_key(protocol, base_url, model))
    finally:
        connection.close()


def _catalog_ids(model: str) -> set[str]:
    # Namespace aliases only; never guess date suffixes or 'latest'. The
    # Anthropic X-Y versus X.Y version spelling is an explicit provider alias.
    candidates = {model}
    if "/" not in model:
        if model.startswith(("gpt-", "chatgpt-", "o1", "o3", "o4")):
            candidates.add("openai/" + model)
        elif model.startswith("claude-"):
            candidates.add("anthropic/" + model)
            version = re.fullmatch(r"(claude-(?:sonnet|opus|haiku))-(\d+)-(\d+)", model)
            if version:
                candidates.add(f"anthropic/{version[1]}-{version[2]}.{version[3]}")
        elif model.startswith("gemini-"):
            candidates.add("google/" + model)
    return candidates


def query_price(protocol: str, base_url: str, model: str, *, timeout: float = 20,
                client: httpx.Client | None = None) -> Price:
    """Button-triggered synchronous public lookup; returns an unsaved reference.

    Only the fixed public URL is requested, with no key, no endpoint, no model
    query and no redirects. A caller-supplied client is for local test transport;
    it must not contain authentication headers. Run this function off the UI
    thread. Official pages are linked for human verification, not scraped into
    guessed rates. No currently verified official price table is bundled.
    """
    protocol, base_url, model = endpoint_key(protocol, base_url, model)
    owned = client is None
    if owned:
        client = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
    try:
        if client.auth or client.cookies or any(name.lower() in ("authorization", "x-api-key", "api-key", "cookie")
                                                for name in client.headers):
            raise PriceLookupError("公开价格查询不能使用带凭据的客户端。")
        with client.stream("GET", CATALOG_URL, headers={"Accept": "application/json"},
                           follow_redirects=False, timeout=timeout) as response:
            if response.status_code != 200:
                raise PriceLookupError(f"公开价格目录返回 HTTP {response.status_code}，未更改已保存费率。")
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > 12_000_000:
                    raise PriceLookupError("公开价格目录过大，未读取。")
        rows = json.loads(data).get("data")
        if not isinstance(rows, list):
            raise PriceLookupError("公开价格目录格式不兼容。")
        exact = [row for row in rows if isinstance(row, dict) and row.get("id") == model]
        matches = exact or [row for row in rows if isinstance(row, dict) and row.get("id") in _catalog_ids(model)]
        if len(matches) != 1:
            raise PriceLookupError("未找到唯一的精确模型费率；请填写公开目录完整模型 ID，或手动设置费率。")
        row = matches[0]
        rates = row.get("pricing")
        if not isinstance(rates, dict):
            raise PriceLookupError("该模型没有可读取的费率。")
        def per_million(name):
            try:
                rate = _rate(rates.get(name))
            except ValueError:
                return None  # Negative/dynamic catalog prices are not zero/free.
            return rate * 1_000_000 if rate is not None else None
        result = Price(protocol, base_url, model, per_million("prompt"), per_million("completion"),
                       per_million("input_cache_read"), per_million("input_cache_write"),
                       source="OpenRouter 参考价（不代表当前服务实际费用）", source_url=CATALOG_URL,
                       queried_at=utc_now(), reference_only=True, catalog_model=row["id"])
        if result.input is None or result.output is None:
            raise PriceLookupError("该模型基础费率未知或动态变化，请手动设置。")
        return result
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as error:
        if isinstance(error, PriceLookupError):
            raise
        raise PriceLookupError("无法读取公开价格目录，请稍后重试或手动设置费率。") from None
    finally:
        if owned:
            client.close()
