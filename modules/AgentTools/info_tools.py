"""信息类工具:查群/查人、时间、读图片(Gemini 视觉)。网页阅读见 webpage_tools.py。"""

import asyncio
from io import BytesIO
from typing import Any, cast

from hyperot import configurator
from PIL import Image, UnidentifiedImageError

from modules.AgentRuntime.genai_client import get_genai_client
from modules.AgentTools.registry import AgentToolBase, ToolContext, tool

config = configurator.BotConfig.get("hyper-bot")

# 图片识别使用的 Gemini 模型(config.others.gemini_model 可覆盖,默认最新的 Flash Lite)
GEMINI_MODEL = cast(str, config.others.get("gemini_model") or "gemini-3.5-flash-lite")
MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _normalized_image_mime(value: str | None) -> str | None:
    mime = (value or "").split(";", 1)[0].strip().lower()
    aliases = {
        "image/jpg": "image/jpeg",
        "image/pjpeg": "image/jpeg",
        "image/x-png": "image/png",
    }
    mime = aliases.get(mime, mime)
    return mime if mime.startswith("image/") else None


def _validate_image_content(content: bytes, content_type: str) -> str:
    if not content:
        raise ValueError("图片下载结果为空")
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片超过读取上限 ({MAX_IMAGE_BYTES // 1024 // 1024} MB)")

    import filetype

    guessed = filetype.guess(content)
    guessed_mime = _normalized_image_mime(guessed.mime if guessed is not None else None)
    if guessed_mime is not None:
        return guessed_mime

    try:
        with Image.open(BytesIO(content)) as image:
            image.verify()
            detected = _normalized_image_mime(Image.MIME.get(image.format or ""))
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        declared = content_type or "未知"
        raise ValueError(f"链接返回的内容不是有效图片（Content-Type: {declared}）") from exc
    if detected is None:
        raise ValueError("图片格式不受支持")
    return detected


async def _load_image(url: str) -> tuple[bytes, str]:
    from hyperot.network import httpx_get

    response = await httpx_get(url)
    if not 200 <= response.status_code < 300:
        raise ValueError(f"图片下载失败: HTTP {response.status_code}")
    content = response.content
    content_type = response.headers.get("content-type", "")
    mime = await asyncio.to_thread(_validate_image_content, content, content_type)
    return content, mime


def _decode_qr(content: bytes) -> str | None:
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    detector = cv2.QRCodeDetector()
    data, _, _ = detector.detectAndDecode(img)
    return data or None


class InfoTools(AgentToolBase):
    @tool(group="info")
    async def get_group_info(self, ctx: ToolContext, group_id: int) -> Any:
        """获取群信息（群名、人数、群主等）。

        - group_id: 目标群号
        """
        return (await ctx.actions.group(str(group_id)).profile()).model_dump(mode="json")

    @tool(group="info")
    async def get_stranger_info(self, ctx: ToolContext, user_id: int) -> Any:
        """获取用户信息（昵称、性别、年龄等）。

        - user_id: 目标用户 QQ 号
        """
        return (await ctx.actions.user(str(user_id)).profile()).model_dump(mode="json")

    @tool(group="info")
    async def get_group_member_info(self, ctx: ToolContext, group_id: int, user_id: int) -> Any:
        """获取指定用户的群成员信息（昵称、群名片、角色、等级、入群时间等）。

        - group_id: 目标群号
        - user_id: 目标用户 QQ 号
        """
        return (await ctx.actions.group(str(group_id)).member(str(user_id)).profile()).model_dump(mode="json")

    @tool(group="info", preserve=True)
    async def get_group_member_list(self, ctx: ToolContext, group_id: int) -> Any:
        """获取指定群的全部成员信息。

        - group_id: 目标群号
        """
        return [member.model_dump(mode="json") for member in await ctx.actions.group(str(group_id)).members()]

    @tool(group="info", preserve=True)
    async def get_group_list(self, ctx: ToolContext) -> Any:
        """获取 Bot 加入的群列表。"""
        return (await ctx.actions.raw("get_group_list")).data

    @tool(group="info", preserve=True)
    async def get_friend_list(self, ctx: ToolContext) -> Any:
        """获取 Bot 的好友列表。"""
        return (await ctx.actions.raw("get_friend_list")).data

    @tool(group="info")
    async def time(self, ctx: ToolContext) -> str:
        """获取当前日期和时间（YYYY-MM-DD HH:MM:SS）"""
        import datetime

        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @tool(group="info")
    async def scan_qrcode(self, ctx: ToolContext, url: str) -> str:
        """扫描图片中的二维码并返回其内容。

        - url: 图片的下载链接（消息上报中的图片 url）
        - 本地 OpenCV 解码优先（快速、免费）；失败时自动改用视觉模型识别
        """
        try:
            content, mime = await _load_image(url)
            # 1) 本地 OpenCV 解码
            data = await asyncio.to_thread(_decode_qr, content)
            if data:
                return f"二维码内容: {data}"
            # 2) 视觉模型兜底
            vision = await _vision_qr(url, content=content, mime=mime)
            if vision:
                return "二维码内容（视觉识别）: " + vision
            return "（未能识别图片中的二维码）"
        except Exception as e:
            return f"（二维码扫描失败: {e}）"

    @tool(group="info", preserve=True)
    async def read_image(self, ctx: ToolContext, url: str, goal: str = "描述图片内容") -> str:
        """阅读图片并返回文字结果。

        - url: 图片的下载链接（消息上报中的图片 url）
        - goal: 阅读图片的目的，如「描述图片内容」「识别图中的文字」「提取图片中的信息」「这张图在玩什么梗」等，
          模型将按你的目的处理图片并返回对应结果
        """
        try:
            key = config.others.get("gemini_key")
            if not key:
                return "（未配置图片识别：config.others.gemini_key 为空）"
            from google.genai import types as genai_types

            content, mime = await _load_image(url)
            cli = get_genai_client(str(key))
            request = cast(
                Any,
                [
                    genai_types.Part.from_bytes(data=content, mime_type=mime),
                    genai_types.Part.from_text(
                        text=f"请尽可能详细地描述这张图片的全部细节，精确到每一处方位。用简体中文回答，不要寒暄。在全部信息描述完成后，根据我们“{goal}”的目标做详细总结"
                    ),
                ],
            )
            res = await asyncio.to_thread(
                cli.models.generate_content,
                model=GEMINI_MODEL,
                contents=request,
            )
            return res.text or "（模型未返回内容）"
        except Exception as e:
            return f"（图片读取失败: {e}）"


async def _vision_qr(url: str, *, content: bytes | None = None, mime: str | None = None) -> str | None:
    """视觉模型识别二维码内容(本地解码失败的兜底)。失败返回 None。"""
    try:
        key = config.others.get("gemini_key")
        if not key:
            return None
        from typing import Any, cast

        from google.genai import types as genai_types

        if content is None or mime is None:
            content, mime = await _load_image(url)
        cli = get_genai_client(str(key))
        res = await asyncio.to_thread(
            cli.models.generate_content,
            model=GEMINI_MODEL,
            contents=cast(
                Any,
                [
                    genai_types.Part.from_bytes(data=content, mime_type=mime),
                    genai_types.Part.from_text(
                        text="识别图片中的二维码并输出其全部内容。如果图片中没有二维码，只输出「（图中没有二维码）」，不要猜测或推断。"
                    ),
                ],
            ),
        )
        return res.text or None
    except Exception:
        return None
