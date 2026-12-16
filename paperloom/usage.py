"""Thread-safe durable request ledger containing counts and price snapshots only.

No prompt, response text, image, API key, or request headers are stored. Input
counts are normalized to *include* both cache categories; the uncached count is
also retained so OpenAI and Anthropic costs cannot accidentally double-count.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from . import storage
from .pricing import Price, endpoint_key, get_price, utc_now


def _field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None  # Total input, including both cache categories.
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    uncached_input_tokens: int | None = None
    missing_usage_count: int = 1
    cost_reason: str = ""

    @classmethod
    def openai(cls, value) -> "TokenUsage":
        if value is None:
            return cls()
        total = _count(_field(value, "prompt_tokens"))
        output = _count(_field(value, "completion_tokens"))
        details = _field(value, "prompt_tokens_details")
        cached = _count(_field(details, "cached_tokens", 0))
        # Cache writes are not a standard Chat Completions token field.
        valid = total is not None and output is not None and cached is not None and cached <= total
        uncached = total - cached if total is not None and cached is not None and cached <= total else None
        return cls(total, output, cached, 0, uncached, int(not valid))

    @classmethod
    def anthropic(cls, value) -> "TokenUsage":
        if value is None:
            return cls()
        uncached = _count(_field(value, "input_tokens"))
        output = _count(_field(value, "output_tokens"))
        raw_read = _field(value, "cache_read_input_tokens", 0)
        raw_write = _field(value, "cache_creation_input_tokens", 0)
        read = _count(0 if raw_read is None else raw_read)
        write = _count(0 if raw_write is None else raw_write)
        valid = all(count is not None for count in (uncached, output, read, write))
        total = uncached + read + write if all(count is not None for count in (uncached, read, write)) else None
        reason = ""
        creation = _field(value, "cache_creation")
        # A single write rate cannot truthfully price mixed 5m/1h cache writes.
        if _field(creation, "ephemeral_1h_input_tokens", 0):
            reason = "包含 1 小时缓存写入，需分档费率；当前费用未知"
        if _field(value, "speed") == "fast" or _field(value, "service_tier") in ("priority", "batch"):
            reason = "使用非标准计费档位，当前费用未知"
        if _field(value, "server_tool_use"):
            tools = _field(value, "server_tool_use")
            if any(_field(tools, name, 0) for name in ("web_search_requests", "web_fetch_requests")):
                reason = "包含额外工具计费，当前费用未知"
        return cls(total, output, read, write, uncached, int(not valid), reason)


def anthropic_usage_entries(value, requested_model: str, response_model: str = "") -> list[tuple[str, TokenUsage]]:
    """Use model-labelled fallback iterations once, not again as top-level totals."""
    iterations = _field(value, "iterations") or []
    if iterations:
        result = []
        for item in iterations:
            if _field(item, "type") in ("message", "fallback_message", "compaction", "advisor_message"):
                model = _field(item, "model") or (
                    response_model if _field(item, "type") == "fallback_message" else requested_model) or requested_model
                counts = TokenUsage.anthropic(item)
                # Non-token charges / credit repricing cannot be inferred from a
                # generic endpoint/model price. Still keep every reported token.
                if (_field(value, "fallback_credit") or _field(value, "speed") == "fast"
                        or _field(value, "service_tier") in ("priority", "batch")):
                    counts = replace(counts, cost_reason="包含回退重计价或非标准档位，费用未知")
                result.append((model, counts))
            else:
                # An unknown future iteration must not disappear into a free total.
                result.append((requested_model, TokenUsage(cost_reason="未知计费迭代类型")))
        if result:
            tools = _field(value, "server_tool_use")
            if any(_field(tools, name, 0) for name in ("web_search_requests", "web_fetch_requests")):
                result = [(model, replace(counts, cost_reason="包含额外工具计费，当前费用未知"))
                          for model, counts in result]
            return result
    counts = TokenUsage.anthropic(value)
    if _field(value, "fallback_credit"):
        counts = replace(counts, cost_reason="包含回退重计价，费用未知")
    # Without a provider-labelled iteration breakdown the only verified tariff
    # selection is the exact requested model, including a user-selected alias.
    # Never silently apply another model's saved price based on a response label.
    return [(requested_model, counts)]


def calculate_cost(usage: TokenUsage, price: Price | None) -> tuple[Decimal | None, str]:
    if usage.missing_usage_count:
        return None, "服务未提供完整用量"
    if usage.cost_reason:
        return None, usage.cost_reason
    if (price is None or not price.confirmed or price.currency != "USD"
            or price.input is None or price.output is None):
        return None, "未定价"
    total = Decimal(0)
    for count, rate in ((usage.uncached_input_tokens, price.input), (usage.output_tokens, price.output),
                        (usage.cache_read_tokens, price.cache_read), (usage.cache_creation_tokens, price.cache_creation)):
        if count is None:
            return None, "服务未提供完整用量"
        if count and rate is None:
            return None, "所需费率未知（包括缓存费率）"
        if count:
            total += Decimal(count) * rate / Decimal(1_000_000)
    return total, ""


_AUTO = object()


class UsageLedger:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else storage.data_root() / "usage.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        connection = self._connect()
        try:
            connection.execute("""CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
                protocol TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                cache_creation_tokens INTEGER, uncached_input_tokens INTEGER,
                missing_usage_count INTEGER NOT NULL, cost_usd TEXT, cost_reason TEXT NOT NULL,
                price_snapshot TEXT, status TEXT NOT NULL)""")
            connection.execute("CREATE INDEX IF NOT EXISTS usage_model ON usage(protocol,base_url,model)")
            connection.commit()
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def record(self, protocol: str, base_url: str, model: str, usage: TokenUsage | None = None,
               *, price=_AUTO, status: str = "complete", request_id: str | None = None) -> int:
        protocol, base_url, model = endpoint_key(protocol, base_url, model)
        if status not in ("complete", "failed", "http_error", "cancelled"):
            raise ValueError("无效的用量状态。")
        usage = usage if usage is not None else TokenUsage()
        if price is _AUTO:
            price = get_price(protocol, base_url, model)
        if price is not None and (price.protocol, price.base_url, price.model) != (protocol, base_url, model):
            raise ValueError("费率与请求服务或模型不匹配。")
        cost, reason = calculate_cost(usage, price)
        with self._lock:
            connection = self._connect()
            try:
                with connection:
                    cursor = connection.execute("""INSERT INTO usage (
                        request_id,created_at,protocol,base_url,model,input_tokens,output_tokens,
                        cache_read_tokens,cache_creation_tokens,uncached_input_tokens,missing_usage_count,
                        cost_usd,cost_reason,price_snapshot,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (request_id or uuid.uuid4().hex, utc_now(), protocol, base_url, model,
                         usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                         usage.cache_creation_tokens, usage.uncached_input_tokens, usage.missing_usage_count,
                         str(cost) if cost is not None else None, reason,
                         json.dumps(price.to_dict(), ensure_ascii=False) if price is not None else None, status))
                    return cursor.lastrowid
            finally:
                connection.close()

    def entries(self, *, limit: int = 100) -> list[dict]:
        """Most recent metadata-only records; not needed for UI aggregate polling."""
        if not 1 <= limit <= 10000:
            raise ValueError("读取数量应为 1–10000。")
        connection = self._connect()
        try:
            return [dict(row) for row in connection.execute("SELECT * FROM usage ORDER BY id DESC LIMIT ?", (limit,))]
        finally:
            connection.close()

    def _totals(self, grouped: bool) -> list[dict]:
        # Aggregate token counts in SQLite; sum money as Decimal, never SQL REAL.
        connection = self._connect()
        try:
            groups = "protocol,base_url,model" if grouped else ""
            prefix = groups + "," if grouped else ""
            query = f"""SELECT {prefix} COUNT(DISTINCT request_id) AS requests, COUNT(*) AS records,
                COALESCE(SUM(input_tokens),0) AS input_tokens,
                COALESCE(SUM(output_tokens),0) AS output_tokens,
                COALESCE(SUM(cache_read_tokens),0) AS cache_read_tokens,
                COALESCE(SUM(cache_creation_tokens),0) AS cache_creation_tokens,
                COALESCE(SUM(uncached_input_tokens),0) AS uncached_input_tokens,
                COALESCE(SUM(missing_usage_count),0) AS missing_usage_count,
                COALESCE(SUM(cost_usd IS NULL),0) AS unknown_cost_count FROM usage"""
            if grouped:
                query += " GROUP BY " + groups + " ORDER BY " + groups
            # Same read snapshot for counts and prices under concurrent writers.
            connection.execute("BEGIN")
            result = [dict(row) for row in connection.execute(query)]
            sums = {}
            for row in connection.execute("SELECT protocol,base_url,model,cost_usd FROM usage WHERE cost_usd IS NOT NULL"):
                key = (row["protocol"], row["base_url"], row["model"]) if grouped else ()
                sums[key] = sums.get(key, Decimal(0)) + Decimal(row["cost_usd"])
            for row in result:
                key = (row["protocol"], row["base_url"], row["model"]) if grouped else ()
                row["known_cost_usd"] = sums.get(key, Decimal(0))
                row["total_cost_usd"] = None if row["unknown_cost_count"] else row["known_cost_usd"]
                row["currency"] = "USD"
                row["tokens_complete"] = row["missing_usage_count"] == 0
            return result
        finally:
            connection.close()

    def summary(self) -> dict:
        return self._totals(False)[0]

    def grouped_totals(self) -> list[dict]:
        return self._totals(True)


def get_ledger() -> UsageLedger:
    # Resolve storage.data_root each time: portable mode and tests can relocate
    # storage without a stale process-global path or a cross-thread connection.
    return UsageLedger()
