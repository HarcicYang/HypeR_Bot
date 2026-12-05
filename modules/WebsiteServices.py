import asyncio
import contextlib
import json
import os
import re
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from typing import Any

from hyperot.v2 import Image as ImageSegment
from hyperot.v2 import Message, SceneType
from hyperot.v2.events import *
from hyperot_adapter_onebot.segments import OneBotJson
from PIL import Image
from typing_extensions import override

import ModuleClass
from modules.bili_renderer import (
    aclose_session,
    fetch_resources,
    render,
    render_to_file,
    resolve_b23_bv,
    run_in_render_executor,
    shutdown_renderer,
    video_info,
)
from modules.browserless import screenshot_url
from modules.file_utils import file_url

_BV_RE = re.compile(r"BV[a-zA-Z0-9]{10,12}")
_B23_URL_RE = re.compile(r"https?://b23\.tv/[a-zA-Z0-9\-_]+")
_HTTP_URL_RE = re.compile(r"(http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+\b)")
_EVENT_TEXT_CACHE: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
_EVENT_TEXT_CACHE_LOCK = threading.Lock()


async def get_bv(text: str) -> list[str] | None:
    bv_list = _BV_RE.findall(text)
    if "b23.tv" in text:
        urls = list(dict.fromkeys(_B23_URL_RE.findall(text)))
        resolved = await asyncio.gather(*(resolve_b23_bv(url) for url in urls))
        bv_list.extend(bv for bv in resolved if bv is not None)
    return list(dict.fromkeys(bv_list)) or None


# 频率限制：同一聊天会话内，同一项目（GitHub 仓库 / B站视频）5 分钟内只解析一次。
_RATE_LIMIT_SECONDS = 300
_MAX_RECORDS = 2048
_LAST_PARSED: dict[tuple[int, str], float] = {}
_BILI_CARD_CACHE_TTL = 180.0
_BILI_CARD_CACHE_LIMIT = 64
_BILI_CARD_CACHE: OrderedDict[str, tuple[float, str, str]] = OrderedDict()
_INFLIGHT_BILI: dict[str, asyncio.Task[tuple[str, dict[str, Any], str] | None]] = {}
_INFLIGHT_SESSIONS: set[tuple[int | None, str]] = set()
_BILI_FETCH_CONCURRENCY = 6
_BILI_RENDER_CONCURRENCY = min(4, max(2, os.cpu_count() or 2))
_bili_fetch_semaphore: asyncio.Semaphore | None = None
_bili_render_semaphore: asyncio.Semaphore | None = None
_bili_semaphore_loop: asyncio.AbstractEventLoop | None = None
_BILI_STATE_LOCK = threading.Lock()

# 磁盘临时文件（bili_*.jpg / web_*.png 等）只保留 12 小时。
_TEMP_MAX_AGE_SECONDS = 12 * 3600
_TEMP_CLEANUP_INTERVAL_SECONDS = 300
_temp_cleanup_state_lock = threading.Lock()
_temp_cleanup_running = False
_last_temp_cleanup: float | None = None
_bg_tasks: set[asyncio.Task[Any]] = set()


def _track_bg_task(task: asyncio.Task[Any]) -> asyncio.Task[Any]:
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def _cleanup_stale_temps() -> None:
    """删除 ./temps 下超过 12 小时的 bili_* 和 web_* 临时文件。"""
    global _temp_cleanup_running
    with _temp_cleanup_state_lock:
        if _temp_cleanup_running:
            return
        _temp_cleanup_running = True
    try:
        cutoff = time.time() - _TEMP_MAX_AGE_SECONDS
        temps_dir = "./temps"
        if not os.path.isdir(temps_dir):
            return
        with os.scandir(temps_dir) as entries:
            for entry in entries:
                name = entry.name
                if not (name.startswith(("bili_", "web_")) and name.endswith((".jpg", ".png", ".tmp"))):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.remove(entry.path)
                except OSError:
                    continue
    finally:
        with _temp_cleanup_state_lock:
            _temp_cleanup_running = False


def _claim_temp_cleanup(now: float | None = None) -> bool:
    global _last_temp_cleanup
    now = time.monotonic() if now is None else now
    with _temp_cleanup_state_lock:
        if _temp_cleanup_running:
            return False
        if _last_temp_cleanup is not None and now - _last_temp_cleanup < _TEMP_CLEANUP_INTERVAL_SECONDS:
            return False
        _last_temp_cleanup = now
        return True


def _schedule_cleanup_stale_temps() -> None:
    if not _claim_temp_cleanup():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _track_bg_task(loop.create_task(asyncio.to_thread(_cleanup_stale_temps)))


async def _maybe_cleanup_stale_temps() -> None:
    _schedule_cleanup_stale_temps()


def _compute_event_message_text(event: Any) -> str:
    message = getattr(event, "message", "")
    parts = [str(message)]
    try:
        for segment in message:
            if not isinstance(segment, OneBotJson):
                continue
            payload = segment.payload
            if isinstance(payload, str) and any(marker in payload for marker in ("BV", "b23.tv", "github.com")):
                parts.append(str(json.loads(payload)))
            break
    except (AttributeError, IndexError, TypeError, json.JSONDecodeError):
        pass
    return "\n".join(parts)


def _event_message_text(event: Any) -> str:
    try:
        with _EVENT_TEXT_CACHE_LOCK:
            cached = _EVENT_TEXT_CACHE.get(event)
        if cached is not None:
            return cached
    except TypeError:
        return _compute_event_message_text(event)
    text = _compute_event_message_text(event)
    try:
        with _EVENT_TEXT_CACHE_LOCK:
            _EVENT_TEXT_CACHE[event] = text
    except TypeError:
        pass
    return text


def _is_relevant_message_text(text: str) -> bool:
    return "BV" in text or "b23.tv" in text or "github.com/" in text


def _write_bili_image(jpeg_bytes: bytes, bv: str) -> str:
    os.makedirs("./temps", exist_ok=True)
    path = f"./temps/bili_{bv}_{uuid.uuid4().hex[:8]}.jpg"
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as file:
            file.write(jpeg_bytes)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    return path


def _bili_image_path(bv: str) -> str:
    os.makedirs("./temps", exist_ok=True)
    return f"./temps/bili_{bv}_{uuid.uuid4().hex[:8]}.jpg"


_DEFAULT_RENDER = render
_DEFAULT_FETCH_RESOURCES = fetch_resources


def _render_bili_to_file(data: dict[str, Any], cover: Image.Image, avatar: Image.Image, bv: str) -> str:
    if render is _DEFAULT_RENDER:
        return render_to_file(data, cover, avatar, _bili_image_path(bv))
    return _write_bili_image(render(data, cover, avatar), bv)


def _get_bili_semaphores() -> tuple[asyncio.Semaphore, asyncio.Semaphore]:
    global _bili_fetch_semaphore, _bili_render_semaphore, _bili_semaphore_loop
    loop = asyncio.get_running_loop()
    if _bili_semaphore_loop is not loop or _bili_fetch_semaphore is None or _bili_render_semaphore is None:
        _bili_fetch_semaphore = asyncio.Semaphore(_BILI_FETCH_CONCURRENCY)
        _bili_render_semaphore = asyncio.Semaphore(_BILI_RENDER_CONCURRENCY)
        _bili_semaphore_loop = loop
    return _bili_fetch_semaphore, _bili_render_semaphore


def _bili_card_cached(bv: str) -> tuple[str, str] | None:
    now = time.monotonic()
    with _BILI_STATE_LOCK:
        cached = _BILI_CARD_CACHE.get(bv)
        if cached is None:
            return None
        expires_at, path, title = cached
        if now < expires_at and os.path.isfile(path):
            _BILI_CARD_CACHE.move_to_end(bv)
            return path, title
        _BILI_CARD_CACHE.pop(bv, None)
        return None


def _cache_bili_card(bv: str, path: str, title: str) -> None:
    with _BILI_STATE_LOCK:
        _BILI_CARD_CACHE[bv] = (time.monotonic() + _BILI_CARD_CACHE_TTL, path, title)
        _BILI_CARD_CACHE.move_to_end(bv)
        while len(_BILI_CARD_CACHE) > _BILI_CARD_CACHE_LIMIT:
            _BILI_CARD_CACHE.popitem(last=False)


async def _build_bili_card(bv: str) -> tuple[str, dict[str, Any], str] | None:
    fetch_semaphore, render_semaphore = _get_bili_semaphores()
    cover: Image.Image | None = None
    avatar: Image.Image | None = None
    owns_resources = fetch_resources is _DEFAULT_FETCH_RESOURCES
    try:
        async with fetch_semaphore:
            data, ok = await video_info(bv=bv)
            if not ok:
                ModuleClass.logger.warning(f"解析B站视频 {bv} 失败,跳过: {data.get('title', '')}")
                return None
            cover, avatar = await fetch_resources(data)
        async with render_semaphore:
            path = await run_in_render_executor(_render_bili_to_file, data, cover, avatar, bv)
        path = os.path.abspath(path)
        title = str(data.get("title", ""))
        _cache_bili_card(bv, path, title)
        return bv, data, path
    except Exception as e:
        import traceback as _tb

        ModuleClass.logger.error(f"渲染B站视频 {bv} 失败: {e}\n{_tb.format_exc()}")
        return None
    finally:
        if owns_resources:
            for resource in (cover, avatar):
                if resource is not None:
                    with contextlib.suppress(Exception):
                        resource.close()


def _finish_bili_inflight(
    bv: str,
    task: asyncio.Task[tuple[str, dict[str, Any], str] | None],
) -> None:
    if _INFLIGHT_BILI.get(bv) is task:
        _INFLIGHT_BILI.pop(bv, None)
    if not task.cancelled():
        task.exception()


async def _prepare_bili_card(bv: str) -> tuple[str, dict[str, Any], str] | None:
    cached = _bili_card_cached(bv)
    if cached is not None:
        path, title = cached
        return bv, {"title": title}, path
    task = _INFLIGHT_BILI.get(bv)
    if task is None:
        task = asyncio.create_task(_build_bili_card(bv))
        _INFLIGHT_BILI[bv] = task
        task.add_done_callback(lambda done: _finish_bili_inflight(bv, done))
    return await asyncio.shield(task)


def _rate_limited(session: int | None, project: str) -> bool:
    """返回 True 表示该项目在本会话内处于限频窗口，应跳过本次解析。"""
    if session is None:
        return False
    last = _LAST_PARSED.get((session, project))
    return last is not None and time.monotonic() - last < _RATE_LIMIT_SECONDS


def _mark_parsed(session: int | None, project: str) -> None:
    """记录一次成功的解析；仅记录成功，解析失败不占用限频窗口。"""
    if session is None:
        return
    _LAST_PARSED[(session, project)] = time.monotonic()
    if len(_LAST_PARSED) > _MAX_RECORDS:  # 防膨胀：顺带清理已过期的记录
        for key in [k for k, t in _LAST_PARSED.items() if time.monotonic() - t >= _RATE_LIMIT_SECONDS]:
            del _LAST_PARSED[key]


class GitHubView:
    def __init__(self, author: str | None = None, repo: str | None = None):
        self.author = author
        self.repo = repo

    def parse(self, repo: str) -> "GitHubView":
        url = repo.split("/")
        base_index = None
        for i in url:
            if i == "github.com":
                base_index = url.index(i)
                break
        if base_index is None:
            return self
        self.author = url[base_index + 1] if base_index + 1 < len(url) and url[base_index + 1] else None
        self.repo = url[base_index + 2] if base_index + 2 < len(url) and url[base_index + 2] else None
        return self

    @property
    def full_name(self) -> str:
        """展示名：author/repo，无 repo 时仅为 author。"""
        return f"{self.author}/{self.repo}" if self.repo is not None else str(self.author)

    @property
    def file_name(self) -> str:
        """文件名安全形式（以 _ 代替 /）。"""
        return self.full_name.replace("/", "_")

    async def auto(self, url: str) -> Image.Image:
        self.parse(url)
        url_parts = url.split("/")
        if (code := "issues") in url_parts:
            idx = url_parts.index(code)
            if idx + 1 < len(url_parts) and url_parts[idx + 1].isdigit():
                return await self.iss(url_parts[idx + 1])
        elif (code := "pull") in url_parts:
            idx = url_parts.index(code)
            if idx + 1 < len(url_parts) and url_parts[idx + 1].isdigit():
                if idx + 2 < len(url_parts) and url_parts[idx + 2] == "files":
                    return await self.pull_diff(url_parts[idx + 1])
                return await self.pull(url_parts[idx + 1])
        elif (code := "commit") in url_parts:
            idx = url_parts.index(code)
            if idx + 1 < len(url_parts):
                return await self.commit(url_parts[idx + 1])
        elif (code := "releases") in url_parts:
            idx = url_parts.index(code)
            # 标准 release tag 链接格式: .../releases/tag/<tag>
            if idx + 2 < len(url_parts) and url_parts[idx + 1] == "tag":
                tag = url_parts[idx + 2]
                return await self.release(tag)
            # 如果格式不匹配（如 /releases 列表），则回退到仓库主页
            # return await self.repo_page(url)  # 可选，按需取消注释

        return await self.repo_page(url)

    @staticmethod
    async def _get(url: str) -> str:
        data = await screenshot_url(url)
        path = f"./temps/web_{uuid.uuid4().hex}.png"
        with open(path, "wb") as file:
            file.write(data)
        return path

    def head(self) -> str:
        return f"https://opengraph.githubassets.com/Yenai/{self.author}/{self.repo}"

    @staticmethod
    def head_any(url: str) -> str:
        parts = url.split("/")
        for i, part in enumerate(parts):
            if part != "github.com":
                continue
            if i + 3 > len(parts):
                break
            author = parts[i + 1]
            repo = parts[i + 2]
            base = f"https://opengraph.githubassets.com/Yenai/{author}/{repo}"

            if i + 3 < len(parts):
                sub = parts[i + 3]
                if sub == "issues" and i + 4 < len(parts) and parts[i + 4].isdigit():
                    return f"{base}/issues/{parts[i + 4]}"
                if sub == "pull" and i + 4 < len(parts) and parts[i + 4].isdigit():
                    return f"{base}/pull/{parts[i + 4]}"
                if sub == "commit" and i + 4 < len(parts):
                    return f"{base}/commit/{parts[i + 4]}"
                if sub == "releases" and i + 5 < len(parts) and parts[i + 4] == "tag":
                    return f"{base}/releases/tag/{parts[i + 5]}"
            return base
        return url

    async def iss(self, code: str) -> Image.Image:
        url = f"https://github.com/{self.author}/{self.repo}/issues/{code}"
        return Image.open(await self._get(url))

    async def pull(self, code: str) -> Image.Image:
        url = f"https://github.com/{self.author}/{self.repo}/pull/{code}"
        return Image.open(await self._get(url))

    async def pull_diff(self, code: str) -> Image.Image:
        url = f"https://github.com/{self.author}/{self.repo}/pull/{code}/files"
        return Image.open(await self._get(url))

    async def commit(self, code: str) -> Image.Image:
        url = f"https://github.com/{self.author}/{self.repo}/commit/{code}"
        return Image.open(await self._get(url))

    async def release(self, tag: str) -> Image.Image:
        """获取 release 内容截图。"""
        url = f"https://github.com/{self.author}/{self.repo}/releases/tag/{tag}"
        return Image.open(await self._get(url))

    async def repo_page(self, url: str) -> Image.Image:
        url = f"https://github.com/{self.author}" + (f"/{self.repo}" if self.repo is not None else "")
        return Image.open(await self._get(url))


def _clear_bili_runtime_state() -> None:
    global _bili_fetch_semaphore, _bili_render_semaphore, _bili_semaphore_loop
    for task in _INFLIGHT_BILI.values():
        task.cancel()
    _INFLIGHT_BILI.clear()
    _INFLIGHT_SESSIONS.clear()
    with _BILI_STATE_LOCK:
        _BILI_CARD_CACHE.clear()
    _bili_fetch_semaphore = None
    _bili_render_semaphore = None
    _bili_semaphore_loop = None


async def _shutdown_bili_runtime() -> None:
    await aclose_session()
    shutdown_renderer()


def unload() -> None:
    _clear_bili_runtime_state()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        shutdown_renderer()
        return
    _track_bg_task(loop.create_task(_shutdown_bili_runtime()))


@ModuleClass.ModuleRegister.register(MessageReceivedEvent)
class Module(ModuleClass.Module[MessageReceivedEvent]):
    @override
    @staticmethod
    def info() -> ModuleClass.ModuleInfo:
        return ModuleClass.ModuleInfo(
            is_hidden=False,
            module_name="WebsiteServices",
            desc="自动解析并展示网页链接预览",
            helps="无需显式命令，消息中含有以下内容时自动触发：\n- Bilibili BV号 / b23.tv短链 → 生成视频信息卡片\n- GitHub 仓库/issue/PR/commit 链接 → 生成预览图",
        )

    @override
    @staticmethod
    def filter(event: Any, allowed: list[Any]) -> bool:
        if not any(isinstance(event, item) for item in allowed):
            return False
        return _is_relevant_message_text(_event_message_text(event))

    @override
    async def handle(self):
        search_text = _event_message_text(self.event)
        if not _is_relevant_message_text(search_text):
            return
        _schedule_cleanup_stale_temps()
        session = int(self.event.scene_id) if self.event.scene_type == SceneType.GROUP else int(self.event.user_id or 0)
        bv_id = await get_bv(text=search_text)

        if bv_id:
            owned_session_keys: set[tuple[int | None, str]] = set()

            async def prepare_bili(bv: str) -> tuple[str, dict[str, Any], str] | None:
                project = f"bili:{bv}"
                session_key = (session, project)
                if session_key in _INFLIGHT_SESSIONS or _rate_limited(session, project):
                    return None
                _INFLIGHT_SESSIONS.add(session_key)
                owned_session_keys.add(session_key)
                return await _prepare_bili_card(bv)

            unique_bvs = list(dict.fromkeys(bv_id))
            prepare_tasks = [asyncio.create_task(prepare_bili(bv)) for bv in unique_bvs]
            try:
                for completed in asyncio.as_completed(prepare_tasks):
                    item = await completed
                    if item is None:
                        continue
                    bv, data, path = item
                    try:
                        await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                            Message(ImageSegment(source=file_url(path), alt=data.get("title", "")))
                        )
                        _mark_parsed(session, f"bili:{bv}")
                    except Exception as e:
                        ModuleClass.logger.error(f"发送B站视频 {bv} 失败: {e}")
            finally:
                for session_key in owned_session_keys:
                    _INFLIGHT_SESSIONS.discard(session_key)
                for task in prepare_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*prepare_tasks, return_exceptions=True)

        try:
            urls = _HTTP_URL_RE.findall(search_text) if "github.com/" in search_text else []
            for i in urls:
                if "github.com/" in i:
                    ghv = GitHubView()
                    ghv.parse(i)
                    if ghv.author is None:
                        continue
                    if _rate_limited(session, f"github:{ghv.full_name}"):
                        continue
                    if ghv.repo is not None:
                        await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                            Message(ImageSegment(source=ghv.head_any(i), alt=ghv.full_name))
                        )
                    try:
                        (await ghv.auto(i)).save(f"./temps/github_{ghv.file_name}.png")
                        await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                            Message(
                                ImageSegment(
                                    source=file_url(f"./temps/github_{ghv.file_name}.png"),
                                    alt=ghv.full_name,
                                )
                            )
                        )
                        os.remove(f"./temps/github_{ghv.file_name}.png")
                        _mark_parsed(session, f"github:{ghv.full_name}")
                    except NotImplementedError:
                        pass
                    except Exception as e:
                        ModuleClass.logger.error(f"GitHub 预览失败: {e}")
        except Exception as e:
            import traceback as _tb

            ModuleClass.logger.error(f"GitHub 预览失败: {e}\n{_tb.format_exc()}")
            return
