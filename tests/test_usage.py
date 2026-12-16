"""Offline usage/pricing and wire-format regression tests; never call a paid API."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest

from paperloom import pricing, storage, usage
from paperloom.models import Block, Settings
from paperloom.providers import SYSTEM, Translator, TranslationError


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "data_root", lambda: tmp_path)
    return tmp_path


def settings(protocol="openai", model="model-a"):
    return Settings(protocol=protocol, base_url="http://127.0.0.1:12345/v1", model=model)


def priced(protocol="openai", model="model-a", **overrides):
    values = dict(input="2", output="8", cache_read="0.5", cache_creation="3")
    values.update(overrides)
    return pricing.set_price(protocol, settings(protocol).base_url, model, **values)


def test_provider_semantics_and_cache_costs():
    openai = usage.TokenUsage.openai({"prompt_tokens": 100, "completion_tokens": 20,
                                     "prompt_tokens_details": {"cached_tokens": 40}})
    anthropic = usage.TokenUsage.anthropic(SimpleNamespace(
        input_tokens=50, output_tokens=20, cache_read_input_tokens=40, cache_creation_input_tokens=10))
    assert openai.input_tokens == anthropic.input_tokens == 100
    assert openai.uncached_input_tokens == 60
    assert anthropic.uncached_input_tokens == 50
    assert usage.calculate_cost(openai, priced())[0] == Decimal("0.0003")
    assert usage.calculate_cost(anthropic, priced("anthropic"))[0] == Decimal("0.00031")


@pytest.mark.parametrize("raw", [None, {}, {"prompt_tokens": 10},
    {"prompt_tokens": -1, "completion_tokens": 3},
    {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 11}},
    {"prompt_tokens": True, "completion_tokens": 2}])
def test_missing_or_invalid_usage_is_not_free(raw):
    counts = usage.TokenUsage.openai(raw)
    assert counts.missing_usage_count == 1
    assert usage.calculate_cost(counts, priced())[0] is None


def test_unknown_prices_and_optional_cache_rates():
    counts = usage.TokenUsage.openai({"prompt_tokens": 10, "completion_tokens": 5})
    assert usage.calculate_cost(counts, None)[0] is None
    assert usage.calculate_cost(usage.TokenUsage.openai({"prompt_tokens": 0, "completion_tokens": 0}),
                                priced(input=None, output=None))[0] is None
    price = priced(cache_read=None, cache_creation=None)
    assert usage.calculate_cost(counts, price)[0] is not None  # No cache consumed.
    cached = usage.TokenUsage.openai({"prompt_tokens": 10, "completion_tokens": 5,
                                     "prompt_tokens_details": {"cached_tokens": 2}})
    assert usage.calculate_cost(cached, price)[0] is None
    assert usage.calculate_cost(counts, priced(input=0, output=0))[0] == 0
    assert usage.calculate_cost(usage.TokenUsage(), priced(input=0, output=0))[0] is None


def test_price_scope_validation_and_normalization():
    price = pricing.set_price("openai", "HTTPS://API.EXAMPLE.COM:443/a/v1/chat/completions/", "model-a", 2, 8)
    assert pricing.get_price("openai", "https://api.example.com/a/v1", "model-a") == price
    assert pricing.get_price("openai", "https://api.example.com/b/v1", "model-a") is None
    assert pricing.get_price("openai", "https://api.example.com/a/v1", "model-b") is None
    assert pricing.get_price("anthropic", "https://api.example.com/a/v1", "model-a") is None
    assert pricing.endpoint_key("anthropic", "https://api.example.com/gateway/v1/messages", "x")[1] == "https://api.example.com/gateway"
    with pytest.raises(ValueError):
        pricing.set_price("openai", "https://user:key@example.com/v1", "m", 1, 1)
    with pytest.raises(ValueError):
        pricing.set_price("openai", "https://example.com?key=secret", "m", 1, 1)
    for bad in ("NaN", "Infinity", -1, True, "abc"):
        with pytest.raises(ValueError):
            priced(input=bad)
    with pytest.raises(ValueError):
        pricing.set_price("openai", settings().base_url, "m", 1, 1, currency="CNY")


def test_ledger_persistence_snapshots_unknown_totals_and_privacy(isolated_data):
    ledger = usage.get_ledger()
    assert ledger.summary()["requests"] == 0
    counts = usage.TokenUsage.openai({"prompt_tokens": 100, "completion_tokens": 10})
    price = priced()
    ledger.record("openai", settings().base_url, "model-a", counts)
    priced(input=99, output=99)
    ledger.record("openai", settings().base_url, "model-a", counts)
    ledger.record("openai", "https://different.example/v1", "model-a", counts)
    ledger.record("anthropic", "https://api.example/v1", "model-a", None)
    totals = usage.UsageLedger(ledger.path).summary()
    assert totals["requests"] == 4
    assert totals["input_tokens"] == 300
    assert totals["missing_usage_count"] == 1
    assert totals["unknown_cost_count"] == 2
    assert totals["total_cost_usd"] is None
    assert totals["known_cost_usd"] == Decimal("0.00028") + Decimal("0.01089")
    assert len(ledger.grouped_totals()) == 3
    entries = ledger.entries()
    assert json.loads(entries[-1]["price_snapshot"])["input"] == str(price.input)
    assert {"api_key", "prompt", "payload", "text", "headers", "image"}.isdisjoint(entries[0])
    with pytest.raises(ValueError):
        ledger.record("openai", "https://other.example/v1", "model-a", counts, price=price)
    pricing.clear_price("openai", settings().base_url, "model-a")
    assert pricing.get_price("openai", settings().base_url, "model-a") is None
    assert usage.get_ledger().summary() == totals  # No retroactive repricing/reset.


def test_ledger_concurrent_writers_do_not_lose_counts(isolated_data):
    counts = usage.TokenUsage.openai({"prompt_tokens": 13, "completion_tokens": 7})
    priced()
    def add(index):
        # Independent ledger objects mimic workers/process connections.
        usage.get_ledger().record("openai", settings().base_url, "model-a", counts)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(add, range(80)))
    summary = usage.get_ledger().summary()
    assert summary["requests"] == 80
    assert summary["input_tokens"] == 80 * 13
    assert summary["output_tokens"] == 80 * 7
    assert summary["known_cost_usd"] == Decimal("0.000082") * 80


def test_explicit_public_catalog_lookup_exact_match_and_confirmation():
    calls = []
    rows = [{"id": "openai/gpt-example", "pricing": {"prompt": "0.000002", "completion": "0.000008", "input_cache_read": "0.0000005"}},
            {"id": "openai/gpt-example-mini", "pricing": {"prompt": "0", "completion": "0"}}]
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"data": rows})
    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
        price = pricing.query_price("openai", "https://private.example/v1", "gpt-example", client=client)
        assert len(calls) == 1
        assert str(calls[0].url) == pricing.CATALOG_URL
        assert "authorization" not in calls[0].headers and "x-api-key" not in calls[0].headers
        assert "private.example" not in str(calls[0].url)
        assert price.input == 2 and price.output == 8 and price.cache_read == Decimal("0.5")
        assert price.cache_creation is None and price.reference_only and not price.confirmed
        assert price.queried_at and price.catalog_model == "openai/gpt-example"
        assert "OpenRouter" in price.source
        assert pricing.get_price("openai", "https://private.example/v1", "gpt-example") is None
        with pytest.raises(ValueError):
            pricing.apply_price(price)
        applied = pricing.apply_price(price, confirmed=True)
        assert pricing.get_price("openai", "https://private.example/v1", "gpt-example") == applied
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("openai", settings().base_url, "gpt-examp", client=client)
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("openai", settings().base_url, "vendor/gpt-example", client=client)


@pytest.mark.parametrize("data", [
    {"data": [{"id": "m", "pricing": {"prompt": "-1", "completion": "1"}}]},
    {"data": [{"id": "m", "pricing": {"prompt": None, "completion": "1"}}]},
    {"data": [{"id": "m", "pricing": {"prompt": "NaN", "completion": "1"}}]},
    {"data": [{"id": "m"}, {"id": "m"}]}, {"oops": []}])
def test_invalid_catalog_prices_never_become_free(data):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=data))) as client:
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("openai", settings().base_url, "m", client=client)


def test_catalog_no_redirects_no_credentials_and_network_errors():
    def redirect(request):
        return httpx.Response(302, headers={"location": "https://untrusted.example"})
    with httpx.Client(transport=httpx.MockTransport(redirect)) as client:
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("openai", settings().base_url, "m", client=client)
    with httpx.Client(headers={"Authorization": "DO-NOT-SEND"}, transport=httpx.MockTransport(redirect)) as client:
        with pytest.raises(pricing.PriceLookupError, match="凭据"):
            pricing.query_price("openai", settings().base_url, "m", client=client)


def mock_openai(monkeypatch, handler):
    import paperloom.providers as providers
    real_client = httpx.Client
    monkeypatch.setattr(providers.httpx, "Client", lambda **kwargs:
                        real_client(transport=httpx.MockTransport(handler), **kwargs))


def json_response(text="ok", counts=None, finish="stop"):
    data = {"choices": [{"message": {"content": text}, "finish_reason": finish}]}
    if counts is not None:
        data["usage"] = counts
    return httpx.Response(200, json=data)


def test_openai_sse_usage_tail_and_missing_usage(monkeypatch):
    calls = []
    def respond(request):
        calls.append(json.loads(request.content))
        events = [{"choices": [{"delta": {"content": "hello"}, "finish_reason": None}]},
                  {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 40}}}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n")
    mock_openai(monkeypatch, respond)
    priced()
    notifications = []
    assert Translator(settings(), usage_callback=notifications.append)._openai("PRIVATE PAPER") == "hello"
    assert calls[0]["stream_options"] == {"include_usage": True}
    summary = usage.get_ledger().summary()
    assert summary["requests"] == 1 and summary["input_tokens"] == 100
    assert summary["cache_read_tokens"] == 40 and summary["known_cost_usd"] == Decimal("0.0003")
    assert notifications == [{"recorded": True}]
    entry = usage.get_ledger().entries()[0]
    assert "PRIVATE PAPER" not in json.dumps(entry)


def test_openai_json_and_truncation_still_record_usage(monkeypatch):
    counts = {"prompt_tokens": 12, "completion_tokens": 4}
    mock_openai(monkeypatch, lambda request: json_response("x", counts, "length"))
    with pytest.raises(TranslationError, match="截断"):
        Translator(settings())._openai("paper")
    summary = usage.get_ledger().summary()
    assert summary["input_tokens"] == 12 and summary["output_tokens"] == 4
    assert summary["missing_usage_count"] == 0
    assert summary["total_cost_usd"] is None


@pytest.mark.parametrize("error,fallback", [
    ({"message": "Unknown parameter: stream_options"}, True),
    ({"message": "not supported", "param": "stream_options.include_usage"}, True),
    ({"message": "unsupported", "param": "max_tokens"}, False),
    ({"message": "invalid request"}, False),
    ({"message": "stream_options requires a larger max_tokens"}, False)])
def test_openai_stream_options_fallback_only_explicit_400(monkeypatch, error, fallback):
    calls = []
    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(400, json={"error": error})
        return json_response("ok", {"prompt_tokens": 1, "completion_tokens": 1})
    mock_openai(monkeypatch, respond)
    if fallback:
        assert Translator(settings())._openai("paper") == "ok"
        assert len(calls) == 2 and "stream_options" not in calls[1]
        assert usage.get_ledger().summary()["missing_usage_count"] == 1
    else:
        with pytest.raises(TranslationError):
            Translator(settings())._openai("paper")
        assert len(calls) == 1


def test_openai_unsupported_stream_options_replay_is_bounded(monkeypatch):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "Unknown parameter stream_options"}})
    mock_openai(monkeypatch, respond)
    with pytest.raises(TranslationError):
        Translator(settings())._openai("paper")
    assert len(calls) == usage.get_ledger().summary()["requests"] == 2


def test_all_json_repairs_vision_and_progress_are_counted(monkeypatch):
    answers = iter(["not json", '{"translations":[{"id":"a","text":"甲"}]}', '{"status":"ok"}'])
    bodies = []
    def respond(request):
        bodies.append(json.loads(request.content))
        return json_response(next(answers), {"prompt_tokens": 10, "completion_tokens": 2})
    mock_openai(monkeypatch, respond)
    progress = []
    translator = Translator(settings(), progress_callback=lambda done, total: progress.append((done, total)))
    translator.document_context = {"terminology": "context"}
    assert translator.translate([Block("a", 0, (0, 0, 100, 20), "A [[M0]]")]) == {"a": "甲"}
    assert progress == [(0, 1), (1, 1)]
    document = json.loads(bodies[0]["messages"][-1]["content"])
    assert json.dumps(translator.document_context, ensure_ascii=False) in bodies[0]["messages"][0]["content"]
    assert "document_context" not in document  # Full source is a stable prefix, not duplicated in every payload.
    assert document["source_language"] == getattr(translator.settings, "source_language", "自动识别")
    assert "[[M0]]" in SYSTEM
    assert translator.request_json({"test": 1}, "system", image="AA==") == {"status": "ok"}
    assert isinstance(bodies[-1]["messages"][-1]["content"], list)
    assert usage.get_ledger().summary()["requests"] == 3


def test_http_retries_count_each_attempt(monkeypatch):
    calls = []
    class NoWait:
        def wait(self, delay):
            return False
        def is_set(self):
            return False
    def respond(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) < 3 else json_response("ok", {"prompt_tokens": 2, "completion_tokens": 1})
    mock_openai(monkeypatch, respond)
    assert Translator(settings(), cancel=NoWait())._openai("paper") == "ok"
    assert usage.get_ledger().summary()["requests"] == 3
    assert usage.get_ledger().summary()["missing_usage_count"] == 2


def test_request_uses_price_frozen_before_generation(monkeypatch):
    priced(input=1, output=2)
    def respond(request):
        priced(input=100, output=200)
        return json_response("ok", {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000})
    mock_openai(monkeypatch, respond)
    assert Translator(settings())._openai("paper") == "ok"
    assert usage.get_ledger().summary()["total_cost_usd"] == Decimal("3")


def mock_anthropic(monkeypatch, response):
    import anthropic
    calls = []
    class Stream:
        text_stream = iter(["unused streamed text"])
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get_final_message(self):
            return response
    class Client:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.messages = self
            self.beta = SimpleNamespace(messages=self)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def stream(self, **kwargs):
            calls.append(kwargs)
            return Stream()
    monkeypatch.setattr(anthropic, "Anthropic", Client)
    # Do not construct even an idle HTTP client in this local SDK mock.
    monkeypatch.setattr(anthropic, "DefaultHttpxClient", lambda **kwargs: None)
    return calls


def test_anthropic_get_final_message_usage_and_fallback_text(monkeypatch):
    counts = SimpleNamespace(input_tokens=50, output_tokens=20, cache_read_input_tokens=40,
                             cache_creation_input_tokens=10, iterations=None)
    response = SimpleNamespace(usage=counts, model="model-a", stop_reason="end_turn", content=[
        SimpleNamespace(type="text", text="before"), SimpleNamespace(type="fallback"),
        SimpleNamespace(type="text", text="after")])
    calls = mock_anthropic(monkeypatch, response)
    priced("anthropic")
    assert Translator(settings("anthropic"))._anthropic("paper") == "beforeafter"
    assert calls[0]["max_retries"] == 0
    summary = usage.get_ledger().summary()
    assert summary["input_tokens"] == 100 and summary["cache_creation_tokens"] == 10
    assert summary["total_cost_usd"] == Decimal("0.00031")


def test_anthropic_refused_response_still_records_usage(monkeypatch):
    response = SimpleNamespace(model="model-a", stop_reason="refusal", content=[], usage=SimpleNamespace(
        input_tokens=20, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0))
    mock_anthropic(monkeypatch, response)
    with pytest.raises(TranslationError, match="拒绝"):
        Translator(settings("anthropic"))._anthropic("paper")
    assert usage.get_ledger().summary()["input_tokens"] == 20


def test_anthropic_fallback_model_breakdown_not_double_counted(monkeypatch):
    counts = dict(input_tokens=10, output_tokens=1, cache_read_input_tokens=2, cache_creation_input_tokens=0)
    raw = SimpleNamespace(**counts, iterations=[
        SimpleNamespace(**counts, type="message", model="model-a"),
        SimpleNamespace(**counts, type="fallback_message", model="model-b")])
    response = SimpleNamespace(model="model-b", stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")], usage=raw)
    mock_anthropic(monkeypatch, response)
    priced("anthropic", model="model-a", input=1, output=1)
    priced("anthropic", model="model-b", input=2, output=2)
    assert Translator(settings("anthropic"))._anthropic("paper") == "ok"
    summary = usage.get_ledger().summary()
    assert summary["requests"] == 1 and summary["records"] == 2
    assert summary["input_tokens"] == 24 and summary["output_tokens"] == 2
    assert len(usage.get_ledger().grouped_totals()) == 2


def test_anthropic_tiered_cache_writes_not_falsely_priced():
    counts = usage.TokenUsage.anthropic({"input_tokens": 1, "output_tokens": 1,
        "cache_creation_input_tokens": 10, "cache_creation": {"ephemeral_1h_input_tokens": 10}})
    assert counts.missing_usage_count == 0
    assert usage.calculate_cost(counts, priced("anthropic"))[0] is None


def test_anthropic_namespace_alias_is_explicit_not_fuzzy():
    rows = [{"id": "anthropic/claude-sonnet-4.6", "pricing": {"prompt": "0.000003", "completion": "0.000015"}}]
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": rows}))) as client:
        price = pricing.query_price("anthropic", settings("anthropic").base_url, "claude-sonnet-4-6", client=client)
        assert price.catalog_model == "anthropic/claude-sonnet-4.6"
        assert price.input == 3 and price.reference_only
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("anthropic", settings("anthropic").base_url, "claude-sonnet-4-6-latest", client=client)
        with pytest.raises(pricing.PriceLookupError):
            pricing.query_price("anthropic", settings("anthropic").base_url, "claude-sonnet-4-6-20250101", client=client)


def test_sse_truncation_usage_tail_not_dropped(monkeypatch):
    events = [{"choices": [{"delta": {"content": "cut"}, "finish_reason": "length"}]},
              {"choices": [], "usage": {"prompt_tokens": 99, "completion_tokens": 8}}]
    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
            text="".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n")
    mock_openai(monkeypatch, respond)
    with pytest.raises(TranslationError, match="截断"):
        Translator(settings())._openai("paper")
    summary = usage.get_ledger().summary()
    assert summary["input_tokens"] == 99 and summary["output_tokens"] == 8
    assert summary["missing_usage_count"] == 0


def test_anthropic_retry_is_visible_and_bounded(monkeypatch):
    import anthropic
    calls = []
    class NoWait:
        def wait(self, delay):
            return False
        def is_set(self):
            return False
    class Client:
        def __init__(self, **kwargs):
            self.messages = self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def stream(self, **kwargs):
            calls.append(kwargs)
            request = httpx.Request("POST", "http://127.0.0.1/v1/messages")
            raise anthropic.RateLimitError("limited", response=httpx.Response(429, request=request), body=None)
    monkeypatch.setattr(anthropic, "Anthropic", Client)
    monkeypatch.setattr(anthropic, "DefaultHttpxClient", lambda **kwargs: None)
    with pytest.raises(TranslationError, match="限流"):
        Translator(settings("anthropic"), cancel=NoWait())._anthropic("paper")
    assert len(calls) == 3
    summary = usage.get_ledger().summary()
    assert summary["requests"] == summary["missing_usage_count"] == 3


def test_official_anthropic_fallback_options_and_requested_alias_preserved(monkeypatch):
    response = SimpleNamespace(model="model-snapshot", stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=2))
    calls = mock_anthropic(monkeypatch, response)
    config = replace(settings("anthropic"), base_url="https://api.anthropic.com/v1", api_key="USER-KEY-NOT-LOGGED")
    pricing.set_price("anthropic", config.base_url, config.model, 1, 2)
    assert Translator(config)._anthropic("DO-NOT-LOG") == "ok"
    assert calls[1]["fallbacks"] == "default"
    assert calls[1]["betas"] == ["server-side-fallback-2026-07-01"]
    row = usage.get_ledger().entries()[0]
    assert row["model"] == "model-a"
    assert "USER-KEY-NOT-LOGGED" not in json.dumps(row) and "DO-NOT-LOG" not in json.dumps(row)
    assert usage.get_ledger().summary()["total_cost_usd"] == Decimal("0.000005")


def test_connection_probe_records_its_actual_generation(monkeypatch):
    from paperloom.services import test_connection
    mock_openai(monkeypatch, lambda request: json_response('{"status":"ok"}', {"prompt_tokens": 2, "completion_tokens": 3}))
    assert "连接成功" in test_connection(replace(settings(), vision_enabled=False))
    assert usage.get_ledger().summary()["requests"] == 1


def test_compaction_and_advisor_iterations_also_count_once():
    counts = dict(input_tokens=4, output_tokens=2, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    raw = SimpleNamespace(**counts, iterations=[
        SimpleNamespace(**counts, type="message", model="model-a"),
        SimpleNamespace(**counts, type="compaction"),
        SimpleNamespace(**counts, type="advisor_message", model="model-b")])
    entries = usage.anthropic_usage_entries(raw, "model-a")
    assert len(entries) == 3
    assert sum(count.input_tokens for _, count in entries) == 12
    assert entries[1][0] == "model-a" and entries[2][0] == "model-b"


def test_false_cache_counts_not_coerced_to_zero():
    counts = usage.TokenUsage.anthropic({"input_tokens": 1, "output_tokens": 2,
                                       "cache_read_input_tokens": False})
    assert counts.missing_usage_count == 1
    assert usage.calculate_cost(counts, priced("anthropic"))[0] is None
