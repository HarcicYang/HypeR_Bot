"""Read uploaded or downloaded documents with local Python parsers."""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime
import json
import os
import re
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlparse

import httpx
from hyperot import configurator

from modules.AgentRuntime.document_reader import (
    MAX_DOCUMENT_BYTES,
    DocumentReadError,
    parse_document,
    render_pdf_pages,
)
from modules.AgentRuntime.genai_client import get_genai_client
from modules.AgentTools.info_tools import GEMINI_MODEL
from modules.AgentTools.registry import AgentToolBase, ToolContext, tool

config = configurator.BotConfig.get("hyper-bot")
_CLIENT: httpx.AsyncClient | None = None

IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            timeout=httpx.Timeout(60),
            follow_redirects=True,
        )
    return _CLIENT


async def aclose() -> None:
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _extract_data(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    data = result.get("data")
    return data if isinstance(data, dict) else result


def _decode_data_uri(value: str) -> bytes | None:
    match = re.fullmatch(r"data:[^;,]+;base64,(.+)", value, flags=re.DOTALL)
    if match is None:
        return None
    return base64.b64decode(match.group(1))


async def _download_url(url: str) -> bytes:
    async with _client().stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as response:
        if response.status_code != 200:
            raise DocumentReadError(f"下载失败: HTTP {response.status_code}")
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_DOCUMENT_BYTES:
                    raise DocumentReadError(f"文件超过读取上限 ({MAX_DOCUMENT_BYTES // 1024 // 1024} MB)")
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > MAX_DOCUMENT_BYTES:
                raise DocumentReadError(f"文件超过读取上限 ({MAX_DOCUMENT_BYTES // 1024 // 1024} MB)")
            chunks.append(chunk)
        return b"".join(chunks)


def _read_local_document(path: str) -> bytes:
    with open(path, "rb") as file:
        data = file.read()
    if len(data) > MAX_DOCUMENT_BYTES:
        raise DocumentReadError(f"文件超过读取上限 ({MAX_DOCUMENT_BYTES // 1024 // 1024} MB)")
    return data


async def _payload_bytes(payload: dict[str, Any]) -> bytes:
    encoded = payload.get("base64")
    if isinstance(encoded, str) and encoded:
        raw = encoded.removeprefix("base64://")
        try:
            return base64.b64decode(raw, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise DocumentReadError("QQ 文件 base64 内容无效") from exc

    for key in ("url", "file", "path"):
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            continue
        if value.startswith(("http://", "https://")):
            return await _download_url(value)
        data_uri = _decode_data_uri(value)
        if data_uri is not None:
            return data_uri
        path = value[7:] if value.startswith("file://") else value
        if os.path.isfile(path):
            return await asyncio.to_thread(_read_local_document, path)
    raise DocumentReadError("QQ 文件没有可用的下载地址或内容")


async def _get_uploaded_payload(
    ctx: ToolContext,
    file_id: str,
    file_name: str,
    group_id: int,
    busid: int,
) -> tuple[dict[str, Any], bytes, str]:
    params: dict[str, Any] = {}
    if file_id:
        params["file_id"] = file_id
    if file_name:
        params["file"] = file_name
    if group_id:
        params["group_id"] = group_id
    if busid:
        params["busid"] = busid
    if not params:
        raise DocumentReadError("必须提供 file_id 或 file_name")

    attempts = [dict(params)]
    if file_id:
        attempts.append({"file_id": file_id})
        if file_name:
            attempts.append({"file": file_name})

    payload: dict[str, Any] = {}
    last_error: Exception | None = None
    for attempt in attempts:
        try:
            result = await ctx.actions.raw("get_file", attempt)
            payload = _extract_data(getattr(result, "data", None))
            if payload:
                break
        except Exception as exc:
            last_error = exc
    if not payload:
        raise DocumentReadError(f"获取 QQ 文件失败: {last_error!r}")

    data = await _payload_bytes(payload)
    resolved_name = str(payload.get("file_name") or payload.get("name") or file_name or file_id or "uploaded_file")
    return payload, data, resolved_name


# 缓冲条目是 pydantic repr；文件信息按确定性字段顺序提取。
_REPR_SCENE_RE = re.compile(r"scene_type=<SceneType\.(\w+): '[^']+'>.*?scene_id='(\d+)'", re.DOTALL)
_REPR_USER_RE = re.compile(r"user_id='(\d+)'")
_REPR_TS_RE = re.compile(r"timestamp=datetime\.datetime\((\d+), (\d+), (\d+), (\d+), (\d+), (\d+)")
_REPR_TZ_OFFSET_RE = re.compile(r"tzinfo=datetime\.timezone\(datetime\.timedelta\(([^)]*)\)")
_REPR_UPLOAD_RE = re.compile(r"FileInfo\(file_id='([^']*)', name='([^']*)', size=(\d+)")
_REPR_FILE_SEG_RE = re.compile(r"(?:OneBot)?File\(source='[^']*', name='([^']*)', size=(\d+), file_id='([^']*)'")


def _repr_timestamp(text: str, match: re.Match[str]) -> int:
    """Parse an event repr timestamp, preserving UTC and local-offset representations."""
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    value = datetime.datetime(year, month, day, hour, minute, second)
    suffix = text[match.end() : match.end() + 180]
    if "tzinfo=datetime.timezone.utc" in suffix:
        value = value.replace(tzinfo=datetime.UTC)
    elif (offset_match := _REPR_TZ_OFFSET_RE.search(suffix)) is not None:
        parts = {
            key: int(number)
            for key, number in re.findall(r"(days|seconds|microseconds)=(-?\d+)", offset_match.group(1))
        }
        value = value.replace(tzinfo=datetime.timezone(datetime.timedelta(**parts)))
    # Naive legacy reprs are interpreted in the process local timezone.
    return int(value.timestamp())


def _uploads_from_repr(text: str) -> list[dict[str, Any]]:
    """从单条 pydantic repr 中提取文件上传 / 文件段信息。"""
    scene = _REPR_SCENE_RE.search(text)
    group_id = int(scene.group(2)) if scene is not None and scene.group(1) == "GROUP" else 0
    user_match = _REPR_USER_RE.search(text)
    user_id = int(user_match.group(1)) if user_match else 0
    ts_match = _REPR_TS_RE.search(text)
    upload_time = _repr_timestamp(text, ts_match) if ts_match is not None else 0
    found: list[dict[str, Any]] = []
    for file_id, name, size in _REPR_UPLOAD_RE.findall(text):
        found.append(
            {
                "file_id": file_id,
                "file_name": name,
                "size": int(size),
                "busid": 0,
                "group_id": group_id,
                "user_id": user_id,
                "time": upload_time,
                "notice_type": "group_upload" if group_id else "friend_upload",
            }
        )
    for name, size, file_id in _REPR_FILE_SEG_RE.findall(text):
        found.append(
            {
                "file_id": file_id,
                "file_name": name,
                "size": int(size),
                "busid": 0,
                "group_id": group_id,
                "user_id": user_id,
                "time": upload_time,
                "notice_type": "message_file",
            }
        )
    return found


def _walk_uploads(value: Any, depth: int = 0) -> list[dict[str, Any]]:
    if depth > 10:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 2_000_000:
            return []
        if text.startswith(("{", "[")):
            try:
                return _walk_uploads(json.loads(text), depth + 1)
            except json.JSONDecodeError:
                return []
        return _uploads_from_repr(text)
    if isinstance(value, list):
        result: list[dict[str, Any]] = []
        for item in value:
            result.extend(_walk_uploads(item, depth + 1))
        return result
    if not isinstance(value, dict):
        return []
    # 历史压缩摘要 dict：摘要正文里含较早事件的 repr 片段，继续递归提取
    result = []
    for item in value.values():
        result.extend(_walk_uploads(item, depth + 1))
    return result


def _upload_sort_key(item: dict[str, Any]) -> int:
    return int(item.get("time") or 0)


async def _vision_document(filename: str, images: list[bytes], mime_types: list[str] | None = None) -> str | None:
    key = config.others.get("gemini_key")
    if not key or not images:
        return None
    from google.genai import types as genai_types

    client = get_genai_client(str(key))
    parts: list[Any] = [
        genai_types.Part.from_text(
            text=(
                f"请转录文档「{filename}」的全部可见内容。保留标题、段落、表格、公式和关键排版，"
                "按页码顺序输出。只输出文档内容，不要寒暄或解释。"
            )
        )
    ]
    mime_types = mime_types or ["image/png"] * len(images)
    parts.extend(
        genai_types.Part.from_bytes(data=image, mime_type=mime_types[index] if index < len(mime_types) else "image/png")
        for index, image in enumerate(images)
    )
    result = await asyncio.to_thread(
        client.models.generate_content,
        model=GEMINI_MODEL,
        contents=cast(Any, parts),
    )
    return (result.text or "").strip() or None


async def _parse_and_format(data: bytes, filename: str, member: str = "") -> str:
    parsed = await asyncio.to_thread(parse_document, data, filename, member)
    vision_text: str | None = None
    if parsed.kind == "IMAGE":
        import filetype

        guessed = filetype.guess(data)
        mime = guessed.mime if guessed is not None else IMAGE_MIME.get(Path(filename).suffix.lower(), "image/png")
        vision_text = await _vision_document(filename, [data], [mime])
    elif parsed.kind == "PDF" and parsed.metadata.get("scanned"):
        images = await asyncio.to_thread(render_pdf_pages, data)
        vision_text = await _vision_document(filename, images)

    text = vision_text or parsed.text
    header = [
        f"文件: {filename}",
        f"类型: {parsed.kind}",
        f"提取字符: {len(text)}",
    ]
    if parsed.metadata:
        header.append("元数据: " + json.dumps(parsed.metadata, ensure_ascii=False))
    if vision_text:
        header.append("说明: 文本层不足，已使用视觉模型转录" + ("（仅前若干页）" if parsed.kind == "PDF" else ""))
    elif parsed.kind == "PDF" and parsed.metadata.get("scanned"):
        header.append("说明: 看起来是扫描版 PDF，且当前未配置视觉兜底或视觉识别失败")
    if not text and parsed.kind != "ZIP":
        text = "（未提取到可读文本）"
    return "\n".join(header) + "\n---\n" + text


class DocumentTools(AgentToolBase):
    @tool(group="document")
    async def list_uploaded_files(self, ctx: ToolContext, limit: int = 20) -> str:
        """列出当前会话历史中最近上传的 QQ 文件，返回 file_id、文件名、大小和来源。"""
        history = getattr(ctx.runtime, "history", [])
        found: list[dict[str, Any]] = []
        for message in history:
            content = message.get("content") if isinstance(message, dict) else message
            found.extend(_walk_uploads(content))

        unique: dict[tuple[Any, ...], dict[str, Any]] = {}
        for item in found:
            key = (
                item.get("notice_type"),
                item.get("group_id"),
                item.get("user_id"),
                item.get("file_id"),
                item.get("file_name"),
            )
            unique[key] = item
        items = sorted(unique.values(), key=_upload_sort_key, reverse=True)
        limit = max(1, min(limit, 50))
        return json.dumps({"files": items[:limit]}, ensure_ascii=False)

    @tool(group="document", preserve=True)
    async def read_uploaded_file(
        self,
        ctx: ToolContext,
        file_id: str = "",
        file_name: str = "",
        group_id: int = 0,
        busid: int = 0,
        member: str = "",
    ) -> str:
        """读取 QQ 上传文件。

        - file_id / file_name: 来自 group_upload 或 friend_upload 事件，至少提供一个
        - group_id / busid: 部分 OneBot 实现需要，可留空
        - member: ZIP 内文件路径；不填时列出压缩包目录
        """
        try:
            _, data, resolved_name = await _get_uploaded_payload(ctx, file_id, file_name, group_id, busid)
            return await _parse_and_format(data, resolved_name, member)
        except DocumentReadError as exc:
            return f"（QQ 文件读取失败: {exc}）"
        except Exception as exc:
            return f"（QQ 文件解析失败: {exc!r}）"

    @tool(group="document", preserve=True)
    async def read_document(self, ctx: ToolContext, url: str, file_name: str = "", member: str = "") -> str:
        """下载并读取 HTTP(S) 文档，支持 PDF、DOCX、XLSX、PPTX、文本、JSON、CSV、HTML 和 ZIP。

        - url: 文档下载链接
        - file_name: 可选文件名；留空时从 URL 推断
        - member: ZIP 内文件路径；不填时列出压缩包目录
        """
        parsed_url = urlparse(url)
        if parsed_url.scheme not in ("http", "https"):
            return "（文档读取失败: 只允许 HTTP(S) URL；QQ 文件请使用 read_uploaded_file）"
        name = file_name or Path(unquote(parsed_url.path)).name or "document"
        try:
            data = await _download_url(url)
            return await _parse_and_format(data, name, member)
        except DocumentReadError as exc:
            return f"（文档读取失败: {exc}）"
        except Exception as exc:
            return f"（文档解析失败: {exc!r}）"
