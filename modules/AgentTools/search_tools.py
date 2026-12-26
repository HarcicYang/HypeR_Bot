import asyncio
from typing import Any

from modules.AgentTools import deepseek_web
from modules.AgentTools.registry import AgentToolBase, ToolContext, tool

MAX_RESULTS = 50


def _do_search(
    query: str,
    region: str,
    safesearch: str,
    timelimit: str,
    max_results: int,
    backend: str,
) -> list[dict[str, Any]]:
    from ddgs import DDGS

    with DDGS() as ddgs:
        return ddgs.text(
            query,
            region=region,
            safesearch=safesearch,
            timelimit=timelimit or None,
            max_results=max_results,
            backend=backend,
        )


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _metadata_line(result: dict[str, Any]) -> str:
    parts: list[str] = []
    site = _text(result.get("site_name"))
    date = _text(result.get("date"))
    authority = result.get("authority")
    score = result.get("rerank_score")
    if site:
        parts.append(f"站点: {site}")
    if date:
        parts.append(f"日期: {date}")
    if isinstance(authority, int) and not isinstance(authority, bool) and authority >= 0:
        parts.append(f"权威度: {authority}/4")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        parts.append(f"相关度: {score:.2f}")
    return " | ".join(parts)


def _content_lines(content: Any) -> list[str]:
    if isinstance(content, str):
        text = content.strip()
        return [f"   正文: {text}"] if text else []
    if not isinstance(content, list):
        return []
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            text = _text(item.get("text"))
            if text:
                parts.append(text)
        elif kind == "image":
            alt = _text(item.get("img_alt")) or "图片"
            url = _text(item.get("img_url"))
            parts.append(f"[图片: {alt} | {url}]" if url else f"[图片: {alt}]")
    if not parts:
        return []
    if len(parts) == 1:
        return [f"   正文: {parts[0]}"]
    return ["   正文:", *(f"     {part}" for part in parts)]


def _format_text_results(results: list[dict[str, Any]], include_content: bool) -> str:
    lines: list[str] = []
    for index, result in enumerate(results, 1):
        title = _text(result.get("title"))
        url = _text(result.get("url"))
        summary = _text(result.get("summary")) or _text(result.get("snippet"))
        lines.append(f"{index}. {title or '(无标题)'}")
        if url:
            lines.append(f"   {url}")
        if summary:
            lines.append(f"   {summary}")
        if meta := _metadata_line(result):
            lines.append(f"   {meta}")
        if include_content:
            lines.extend(_content_lines(result.get("content")))
    return "\n".join(lines)


def _format_image_results(results: list[dict[str, Any]], include_content: bool) -> str:
    lines: list[str] = []
    for index, result in enumerate(results, 1):
        title = _text(result.get("title"))
        page_url = _text(result.get("url"))
        summary = _text(result.get("summary")) or _text(result.get("snippet"))
        raw_image = result.get("image")
        image: dict[str, Any] = raw_image if isinstance(raw_image, dict) else {}
        image_url = _text(image.get("url")) or _text(image.get("thumbnail_url"))
        origin_url = _text(image.get("originurl"))
        alt = _text(image.get("image_alt"))
        lines.append(f"{index}. {title or '(无标题)'}")
        if image_url:
            lines.append(f"   图片: {image_url}")
        elif origin_url:
            lines.append(f"   原始图片(可能不可访问): {origin_url}")
        else:
            lines.append("   图片链接不可用")
        if page_url:
            lines.append(f"   来源页: {page_url}")
        if alt:
            lines.append(f"   图片说明: {alt}")
        if summary:
            lines.append(f"   摘要: {summary}")
        if meta := _metadata_line(result):
            lines.append(f"   {meta}")
        if include_content:
            lines.extend(_content_lines(result.get("content")))
    return "\n".join(lines)


def _format_fallback_results(results: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for index, result in enumerate(results, 1):
        title = _text(result.get("title"))
        href = _text(result.get("href") or result.get("url"))
        body = _text(result.get("body") or result.get("description"))
        lines.append(f"{index}. {title}\n   {href}\n   {body}")
    return "\n".join(lines)


class SearchTools(AgentToolBase):
    @tool(scenes=("group", "private", "system"), group="search")
    async def web_search(
        self,
        ctx: ToolContext,
        query: str = "",
        max_results: int = 5,
        region: str = "cn-zh",
        timelimit: str = "",
        backend: str = "auto",
        search_type: str = "text",
        original_question: str = "",
        include_content: bool = False,
        image_url: str = "",
        image_base64: str = "",
        image_region: dict[str, float] | None = None,
    ) -> Any:
        """联网搜索：支持网页文本、以文搜图和以图搜图，默认使用 DeepSeek 官方 Search API。

        - query: 搜索词；text 和 text_to_image 必填，image_to_image 可作辅助描述
        - search_type: text（默认）、text_to_image（以文搜图）或 image_to_image（以图搜图）
        - image_url: 图搜图的 HTTP(S) 图片链接，与 image_base64 二选一
        - image_base64: 图搜图的 Base64 图片（兼容 data URL / base64:// 前缀），与 image_url 二选一
        - image_region: 可选裁剪区域对象，字段为 x_min/y_min/x_max/y_max，范围 0 到 1
        - original_question: 触发搜索的完整用户问题，可帮助 DeepSeek 理解搜索意图
        - include_content: 是否返回网页正文，默认 false
        - max_results: 返回条数（默认 5，范围 1 到 50）
        - region / timelimit / backend: 仅文本搜索回退到多引擎时使用

        文本搜索的 query 支持 DeepSeek 搜索语法：site:、-site:、"精确短语"、lang:、after:、before:。
        图片搜索返回的临时图片链接可直接用于 image 消息段的 file 字段，有效期 7 天。
        """
        max_results = max(1, min(max_results, MAX_RESULTS))
        normalized_type = str(search_type or "text").strip().lower()
        try:
            results = await deepseek_web.search(
                ctx,
                query,
                max_results,
                search_type=normalized_type,
                original_question=original_question,
                include_content=include_content,
                image_url=image_url,
                image_base64=image_base64,
                image_region=image_region,
            )
        except ValueError as exc:
            return f"调用不合法：{exc}"
        except deepseek_web.DeepSeekWebUnavailable as exc:
            if normalized_type != "text":
                deepseek_web.log_unavailable("web_search", exc, fallback=False)
                return f"搜索失败: DeepSeek Search 不可用（{type(exc).__name__}: {exc}）"
            deepseek_web.log_unavailable("web_search", exc)
            deepseek_failure = f"{type(exc).__name__}: {exc}"
        else:
            if not results:
                if normalized_type == "image_to_image" and not query.strip():
                    return "没有找到相关图片"
                return f"没有找到与「{query}」相关的结果"
            if normalized_type in {"text_to_image", "image_to_image"}:
                return _format_image_results(results, include_content)
            return _format_text_results(results, include_content)

        try:
            results = await asyncio.to_thread(_do_search, query, region, "moderate", timelimit, max_results, backend)
        except Exception as exc:
            return f"搜索失败: DeepSeek Search 不可用（{deepseek_failure}）；回退搜索失败: {type(exc).__name__}: {exc}"

        if not results:
            return f"没有找到与「{query}」相关的结果"

        return _format_fallback_results(results)
