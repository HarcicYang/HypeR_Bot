"""DeepSeek 官方 Search / Fetch API 客户端。

文档:
- https://api-docs.deepseek.com/guides/search
- https://api-docs.deepseek.com/api/search
- https://api-docs.deepseek.com/api/fetch
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import math
import os
from typing import Any
from urllib.parse import urlparse

import httpx
from hyperot import configurator, hyperogger

from modules.AgentTools.registry import ToolContext

config = configurator.BotConfig.get("hyper-bot")
_logger = hyperogger.Logger()
_logger.set_level(config.log_level)

DEEPSEEK_API_BASE = "https://api.deepseek.com"
DEEPSEEK_SEARCH_PATH = "/v1/tools/search"
DEEPSEEK_FETCH_PATH = "/v1/tools/fetch"
DEEPSEEK_SEARCH_TIMEOUT = 20.0
DEEPSEEK_IMAGE_SEARCH_TIMEOUT = 60.0
DEEPSEEK_FETCH_TIMEOUT = 40.0
DEEPSEEK_MAX_ATTEMPTS = 2
DEEPSEEK_RETRY_DELAY = 0.5
DEEPSEEK_MAX_RETRY_DELAY = 2.0
_RETRYABLE_STATUS = {408, 429}
_SEARCH_TYPES = {"text", "text_to_image", "image_to_image"}
_MAX_QUERY_CHARS = 10_000
_MAX_RESULTS = 50
_MAX_IMAGE_URL_CHARS = 8192
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_REGION_DEFAULTS = {"x_min": 0.0, "y_min": 0.0, "x_max": 1.0, "y_max": 1.0}
_CLIENT: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _CLIENT


async def aclose() -> None:
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


class DeepSeekWebUnavailable(RuntimeError):
    """DeepSeek Web API 当前无法提供可用结果。"""


class DeepSeekNotConfigured(DeepSeekWebUnavailable):
    """未配置可用的 DeepSeek API key。"""


class DeepSeekRequestFailed(DeepSeekWebUnavailable):
    """DeepSeek API 返回非成功状态。"""

    def __init__(self, message: str, status_code: int, trace_id: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.trace_id = trace_id


class DeepSeekFetchTargetUnavailable(DeepSeekRequestFailed):
    """目标页面无法被 DeepSeek Fetch 提取。"""


def _clean_api_key(value: Any) -> str:
    key = str(value or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


def _active_profile_api_key(ctx: ToolContext) -> str:
    runtime = getattr(ctx, "runtime", None)
    manager = getattr(runtime, "api_manager", None)
    if manager is None:
        return ""
    try:
        profile = manager.get_profile(manager.active_profile)
    except Exception:
        return ""
    parsed = urlparse(profile.base_url)
    if parsed.hostname != "api.deepseek.com":
        return ""
    return _clean_api_key(profile.api_key)


def _resolve_api_key(ctx: ToolContext) -> str:
    """按显式配置、环境变量、当前 DeepSeek profile 的顺序解析 API key。"""
    configured = _clean_api_key(config.others.get("deepseek_api_key"))
    if configured:
        return configured
    environment = _clean_api_key(os.environ.get("DEEPSEEK_API_KEY"))
    if environment:
        return environment
    return _active_profile_api_key(ctx)


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    message = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
    if not message:
        message = (response.text or "").strip()
    message = " ".join(message.split())
    return message[:300]


def _trace_id(response: httpx.Response) -> str:
    return (response.headers.get("x-ds-trace-id") or "").strip()


def _failure_message(response: httpx.Response) -> tuple[str, str]:
    trace_id = _trace_id(response)
    detail = _error_message(response)
    message = f"HTTP {response.status_code}" + (f": {detail}" if detail else "")
    if trace_id:
        message += f" (trace_id={trace_id})"
    return message, trace_id


def _safe_target(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    path = parsed.path or "/"
    return f"{parsed.scheme}://{host}{path}"


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    if response is not None:
        raw = response.headers.get("retry-after", "").strip()
        try:
            requested = float(raw)
        except ValueError:
            requested = 0.0
        if requested > 0:
            return min(requested, DEEPSEEK_MAX_RETRY_DELAY)
    return min(DEEPSEEK_RETRY_DELAY * (2**attempt), DEEPSEEK_MAX_RETRY_DELAY)


def _is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS or 500 <= status_code < 600


def _validate_query(value: str, *, name: str, required: bool) -> str:
    query = value.strip()
    if not query:
        if required:
            raise ValueError(f"{name} 不能为空")
        return ""
    if len(query) > _MAX_QUERY_CHARS:
        raise ValueError(f"{name} 不能超过 {_MAX_QUERY_CHARS} 个字符")
    return query


def _validate_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= _MAX_RESULTS:
        raise ValueError(f"count 必须是 1 到 {_MAX_RESULTS} 的整数")
    return count


def _normalize_image_url(url: str) -> str:
    value = url.strip()
    if not value:
        raise ValueError("image_url 不能为空")
    if len(value) > _MAX_IMAGE_URL_CHARS:
        raise ValueError(f"image_url 不能超过 {_MAX_IMAGE_URL_CHARS} 个字符")
    if any(char.isspace() for char in value):
        raise ValueError("image_url 不能包含空白字符")
    parsed = urlparse(value)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("image_url 端口无效") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("image_url 必须是带主机的 HTTP(S) 链接")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("image_url 不能包含用户名或密码")
    return value


def _normalize_image_base64(value: str) -> str:
    encoded = value.strip()
    if encoded.startswith("base64://"):
        encoded = encoded[len("base64://") :]
    elif encoded.startswith("data:"):
        header, separator, payload = encoded.partition(",")
        if not separator or ";base64" not in header.lower():
            raise ValueError("image_base64 的 data URL 必须是 Base64 编码")
        encoded = payload
    encoded = "".join(encoded.split())
    if not encoded:
        raise ValueError("image_base64 不能为空")
    max_encoded_chars = ((_MAX_IMAGE_BYTES + 2) // 3) * 4
    if len(encoded) > max_encoded_chars:
        raise ValueError("图片解码后不能超过 32 MiB")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image_base64 不是有效的标准 Base64") from exc
    if not decoded:
        raise ValueError("image_base64 解码后为空")
    if len(decoded) > _MAX_IMAGE_BYTES:
        raise ValueError("图片解码后不能超过 32 MiB")
    return encoded


def _normalize_image_region(region: dict[str, float] | None) -> dict[str, float] | None:
    if region is None:
        return None
    if not isinstance(region, dict):
        raise ValueError("image_region 必须是对象")
    unknown = sorted(set(region) - set(_REGION_DEFAULTS))
    if unknown:
        raise ValueError(f"image_region 含未知字段: {', '.join(unknown)}")
    normalized: dict[str, float] = {}
    for key, default in _REGION_DEFAULTS.items():
        raw = region.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"image_region.{key} 必须是数字")
        value = float(raw)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError(f"image_region.{key} 必须在 0 到 1 之间")
        normalized[key] = value
    if normalized["x_max"] <= normalized["x_min"] or normalized["y_max"] <= normalized["y_min"]:
        raise ValueError("image_region 必须满足 x_max > x_min 且 y_max > y_min")
    return normalized


def _build_search_payload(
    query: str,
    count: int,
    *,
    search_type: str,
    original_question: str,
    include_content: bool,
    image_url: str,
    image_base64: str,
    image_region: dict[str, float] | None,
) -> tuple[str, dict[str, Any]]:
    normalized_type = str(search_type or "text").strip().lower()
    if normalized_type not in _SEARCH_TYPES:
        raise ValueError("search_type 必须是 text、text_to_image 或 image_to_image")

    normalized_url = image_url.strip()
    normalized_base64 = image_base64.strip()
    region = _normalize_image_region(image_region)
    if normalized_type in {"text", "text_to_image"}:
        if normalized_url or normalized_base64 or region is not None:
            raise ValueError(f"{normalized_type} 搜索不接受 image_url、image_base64 或 image_region")
        payload: dict[str, Any] = {"query": _validate_query(query, name="query", required=True)}
    elif normalized_url and normalized_base64:
        raise ValueError("image_url 与 image_base64 必须且只能提供一个")
    elif normalized_url:
        payload = {"type": normalized_type, "image": {"url": _normalize_image_url(normalized_url)}}
    elif normalized_base64:
        payload = {"type": normalized_type, "image": {"base64": _normalize_image_base64(normalized_base64)}}
    else:
        raise ValueError("image_to_image 需要 image_url 或 image_base64")

    if normalized_type == "image_to_image":
        image_payload = payload["image"]
        if region is not None:
            image_payload["region"] = region
        auxiliary_query = _validate_query(query, name="query", required=False)
        if auxiliary_query:
            payload["query"] = auxiliary_query
    elif normalized_type == "text_to_image":
        payload["type"] = normalized_type

    payload["count"] = _validate_count(count)
    payload["need_content"] = bool(include_content)
    question = _validate_query(original_question, name="original_question", required=False)
    if question:
        payload["ori_question"] = question
    return normalized_type, payload


async def _post(ctx: ToolContext, path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    api_key = _resolve_api_key(ctx)
    if not api_key:
        raise DeepSeekNotConfigured(
            "未配置 DeepSeek API key（config.others.deepseek_api_key / DEEPSEEK_API_KEY / DeepSeek profile）"
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "HypeR-Bot-Agent/1.0",
    }
    endpoint = DEEPSEEK_API_BASE + path
    last_error = ""
    for attempt in range(DEEPSEEK_MAX_ATTEMPTS):
        response: httpx.Response | None = None
        try:
            response = await _client().post(endpoint, headers=headers, json=payload, timeout=timeout)
            if 200 <= response.status_code < 300:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise DeepSeekWebUnavailable("DeepSeek 返回了无效 JSON") from exc
                if not isinstance(data, dict):
                    raise DeepSeekWebUnavailable("DeepSeek 返回了非对象 JSON")
                return data

            last_error, trace_id = _failure_message(response)
            if not _is_retryable_status(response.status_code) or attempt + 1 >= DEEPSEEK_MAX_ATTEMPTS:
                raise DeepSeekRequestFailed(last_error, response.status_code, trace_id)
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt + 1 >= DEEPSEEK_MAX_ATTEMPTS:
                raise DeepSeekWebUnavailable(last_error) from exc
        await asyncio.sleep(_retry_delay(response, attempt))

    raise DeepSeekWebUnavailable(last_error or "未知错误")


async def search(
    ctx: ToolContext,
    query: str,
    count: int,
    *,
    search_type: str = "text",
    original_question: str = "",
    include_content: bool = False,
    image_url: str = "",
    image_base64: str = "",
    image_region: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """调用 DeepSeek Search API，支持文本、以文搜图和以图搜图。"""
    normalized_type, payload = _build_search_payload(
        query,
        count,
        search_type=search_type,
        original_question=original_question,
        include_content=include_content,
        image_url=image_url,
        image_base64=image_base64,
        image_region=image_region,
    )
    timeout = DEEPSEEK_SEARCH_TIMEOUT if normalized_type == "text" else DEEPSEEK_IMAGE_SEARCH_TIMEOUT
    data = await _post(
        ctx,
        DEEPSEEK_SEARCH_PATH,
        payload,
        timeout,
    )
    results = data.get("results")
    if not isinstance(results, list):
        raise DeepSeekWebUnavailable("DeepSeek Search 响应缺少 results 数组")
    if not results:
        return []

    normalized: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title and not url:
            continue
        normalized.append(item)
    if not normalized:
        raise DeepSeekWebUnavailable("DeepSeek Search 响应中没有有效结果")
    return normalized


async def fetch(ctx: ToolContext, url: str) -> tuple[str, str]:
    """调用 DeepSeek Fetch API，返回 (标题, Markdown 正文)。"""
    try:
        data = await _post(ctx, DEEPSEEK_FETCH_PATH, {"url": url}, DEEPSEEK_FETCH_TIMEOUT)
    except DeepSeekRequestFailed as exc:
        if exc.status_code != 404:
            raise
        raise DeepSeekFetchTargetUnavailable(
            f"DeepSeek Fetch 无法读取 {_safe_target(url)}: {exc}",
            exc.status_code,
            exc.trace_id,
        ) from exc
    raw_title = data.get("title")
    raw_content = data.get("content")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    content = raw_content.strip() if isinstance(raw_content, str) else ""
    if not content:
        raise DeepSeekWebUnavailable("DeepSeek Fetch 未返回页面正文")
    return title, content


def log_unavailable(tool: str, exc: Exception, *, fallback: bool = True) -> None:
    """记录默认链路不可用；缺少配置属于预期降级。"""
    action = "执行后备链路" if fallback else "不执行后备链路"
    message = f"{tool} 的 DeepSeek 默认链路不可用，{action}: {exc}"
    if isinstance(exc, DeepSeekNotConfigured):
        _logger.debug(message)
    else:
        _logger.warning(message)
