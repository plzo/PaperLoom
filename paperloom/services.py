"""Explicit model discovery and small, user-triggered connection probes."""
from __future__ import annotations

import base64
from dataclasses import replace
from io import BytesIO
import time

import httpx

from .models import Settings
from .providers import Translator, TranslationError


def anthropic_root(address: str) -> str:
    address = address.rstrip("/")
    for suffix in ("/v1/messages", "/v1/models", "/v1"):
        if address.endswith(suffix):
            return address[:-len(suffix)]
    return address


def compatible_root(address: str) -> str:
    address = address.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if address.endswith(suffix):
            return address[:-len(suffix)]
    return address


def discover_models(settings: Settings) -> list[str]:
    # A model is not required to discover models; all endpoint/key rules still apply.
    replace(settings, model=settings.model or "discovery").validate()
    timeout = min(30, settings.timeout)
    if settings.protocol == "anthropic":
        import anthropic
        try:
            with anthropic.Anthropic(api_key=settings.api_key or "local", base_url=anthropic_root(settings.base_url),
                                     http_client=anthropic.DefaultHttpxClient(follow_redirects=False),
                                     timeout=float(timeout), max_retries=0) as client:
                models = []
                for model in client.models.list(limit=100):
                    models.append(model.id)
                    if len(models) >= 2000:
                        raise TranslationError("模型数量超过 2000，列表未完整读取；请手动填写模型 ID。")
        except anthropic.AuthenticationError:
            raise TranslationError("模型列表认证失败，请检查 API Key。") from None
        except anthropic.NotFoundError:
            raise TranslationError("服务没有模型列表接口，请手动填写模型 ID，然后测试连接。") from None
        except anthropic.RateLimitError:
            raise TranslationError("模型列表请求被限流，请稍后刷新。") from None
        except anthropic.APIStatusError as error:
            raise TranslationError(Translator._status_message(error.status_code)) from None
        except anthropic.APIConnectionError:
            raise TranslationError("无法获取模型列表，请检查地址、网络与证书。") from None
    else:
        headers = {"Authorization": "Bearer " + settings.api_key} if settings.api_key else {}
        try:
            with httpx.Client(timeout=timeout, follow_redirects=False) as client:
                response = client.get(compatible_root(settings.base_url) + "/models", headers=headers)
                if response.status_code in (404, 405):
                    raise TranslationError("服务没有模型列表接口，请手动填写模型 ID，然后测试连接。")
                if response.status_code != 200:
                    raise TranslationError(Translator._status_message(response.status_code))
                if len(response.content) > 4_000_000:
                    raise TranslationError("模型列表过大，请手动填写模型 ID。")
                entries = response.json()["data"]
                if not isinstance(entries, list) or len(entries) > 2000:
                    raise ValueError
                models = [entry["id"] for entry in entries]
        except httpx.TimeoutException:
            raise TranslationError("获取模型列表超时，请检查服务或稍后重试。") from None
        except httpx.RequestError:
            raise TranslationError("无法获取模型列表，请检查地址、网络与证书。") from None
        except (ValueError, TypeError, KeyError):
            raise TranslationError("服务返回的模型列表不兼容；可手动填写模型 ID 并测试连接。") from None
    if not all(isinstance(model, str) and model.strip() and len(model) < 500 for model in models):
        raise TranslationError("服务返回无效模型名称，请手动填写模型 ID。")
    if not models:
        raise TranslationError("服务未返回可选模型；请检查 Key 权限，或手动填写模型 ID。")
    return sorted(set(models), key=str.casefold)


def test_connection(settings: Settings) -> str:
    settings.validate()
    translator = Translator(replace(settings, timeout=min(45, settings.timeout)))
    image = ""
    if settings.vision_enabled:
        # Local synthetic image only. Never send a paper during connection testing.
        from PIL import Image, ImageDraw
        sample = Image.new("RGB", (128, 128), "white")
        draw = ImageDraw.Draw(sample)
        draw.text((45, 30), "7", fill="black", font_size=60)
        data = BytesIO()
        sample.save(data, format="PNG")
        image = base64.b64encode(data.getvalue()).decode()
    start = time.perf_counter()
    system = 'This is an API connection test. Reply ONLY with JSON {"status":"ok"}.'
    if image:
        system = 'Read the single digit in the image. Reply ONLY with JSON {"status":"ok","digit":"the visible digit"}.'
    response = translator.request_json({"request": "Verify the model can respond with the requested JSON."}, system, image, max_tokens=1024)
    if response.get("status") != "ok":
        raise TranslationError("模型已响应，但未通过结构化输出测试；可能不适合自动翻译。")
    if image and str(response.get("digit", "")) != "7":
        raise TranslationError("模型已响应，但未通过图片识别测试；请改用视觉模型或关闭视觉分析。")
    elapsed = time.perf_counter() - start
    return f"连接成功 · {settings.model} · {'文本/JSON 与图片识别' if image else '文本/JSON'}测试通过 · {elapsed:.1f} 秒。"
