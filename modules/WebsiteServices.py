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
from html.parser import HTMLParser
from io import BytesIO
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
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
_RELEVANT_TEXT_MARKERS = ("BV", "b23.tv", "github.com/", "huggingface.co/", "hf.co/")
_EVENT_JSON_MARKERS = ("BV", "b23.tv", "github.com", "huggingface.co", "hf.co")
_EVENT_TEXT_CACHE: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
_EVENT_TEXT_CACHE_LOCK = threading.Lock()


async def get_bv(text: str) -> list[str] | None:
    bv_list = _BV_RE.findall(text)
    if "b23.tv" in text:
        urls = list(dict.fromkeys(_B23_URL_RE.findall(text)))
        resolved = await asyncio.gather(*(resolve_b23_bv(url) for url in urls))
        bv_list.extend(bv for bv in resolved if bv is not None)
    return list(dict.fromkeys(bv_list)) or None


# 频率限制：同一聊天会话内，同一项目（GitHub / Hugging Face / B站视频）5 分钟内只解析一次。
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
            if isinstance(payload, str) and any(marker in payload for marker in _EVENT_JSON_MARKERS):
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
    return any(marker in text for marker in _RELEVANT_TEXT_MARKERS)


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


_PREVIEW_USER_AGENT = "Mozilla/5.0 (compatible; HypeRBot/1.0; +https://github.com/HarcicYang/HypeR_Bot)"
_preview_http_client: httpx.AsyncClient | None = None
_preview_http_client_loop: asyncio.AbstractEventLoop | None = None


async def _get_preview_http_client() -> httpx.AsyncClient:
    global _preview_http_client, _preview_http_client_loop
    loop = asyncio.get_running_loop()
    if _preview_http_client is not None and (
        _preview_http_client.is_closed
        or (_preview_http_client_loop is not None and _preview_http_client_loop is not loop)
    ):
        old_client = _preview_http_client
        _preview_http_client = None
        _preview_http_client_loop = None
        if not old_client.is_closed:
            await old_client.aclose()
    if _preview_http_client is None or _preview_http_client.is_closed:
        _preview_http_client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=10.0,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
        _preview_http_client_loop = loop
    return _preview_http_client


async def _aclose_preview_http_client() -> None:
    global _preview_http_client, _preview_http_client_loop
    client = _preview_http_client
    _preview_http_client = None
    _preview_http_client_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _write_bytes_file(path: str, raw: bytes) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "wb") as file:
        file.write(raw)


class _OgImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.image: str | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.image is not None or tag.lower() != "meta":
            return
        values = {name.lower(): (value or "") for name, value in attrs}
        if values.get("property", "").lower() == "og:image" or values.get("name", "").lower() == "twitter:image":
            content = values.get("content", "").strip()
            if content:
                self.image = content


async def _fetch_page_og_image(page_url: str) -> str | None:
    parser = _OgImageParser()
    resolved_page = page_url
    try:
        client = await _get_preview_http_client()
        async with client.stream("GET", page_url, headers={"User-Agent": _PREVIEW_USER_AGENT}) as response:
            if response.status_code != 200:
                return None
            resolved_page = str(response.url)
            received = 0
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                parser.feed(chunk.decode("utf-8", errors="ignore"))
                if parser.image is not None or received >= 512 * 1024:
                    break
    except (httpx.HTTPError, ValueError):
        return None
    if parser.image is None:
        return None
    return urljoin(resolved_page, parser.image)


_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_OG_HOSTS = frozenset({"opengraph.githubassets.com", "repository-images.githubusercontent.com"})


def _github_page_url(segments: list[str]) -> str:
    return "https://github.com/" + "/".join(segments)


def _github_og_url(segments: list[str]) -> str:
    return "https://opengraph.githubassets.com/Yenai/" + "/".join(segments)


def _is_full_git_sha(value: str) -> bool:
    return len(value) in {40, 64} and all(char in "0123456789abcdefABCDEF" for char in value)


async def _resolve_github_redirect(url: str) -> str:
    try:
        client = await _get_preview_http_client()
        response = await client.head(url, headers={"User-Agent": _PREVIEW_USER_AGENT})
        if response.status_code < 400:
            return str(response.url)
    except httpx.HTTPError:
        pass
    return url


async def _fetch_github_og_image(page_url: str) -> str | None:
    image_url = await _fetch_page_og_image(page_url)
    if image_url is None:
        return None
    parsed = urlsplit(image_url)
    if parsed.scheme != "https":
        return None
    if (parsed.hostname or "").lower() not in _GITHUB_OG_HOSTS:
        return None
    return image_url


class GitHubView:
    def __init__(self, url: str | None = None):
        self.author: str | None = None
        self.repo: str | None = None
        self.org: str | None = None
        self.kind: str | None = None
        self.number: str | None = None
        self.ref: str | None = None
        self.page_url: str | None = None
        if url is not None:
            self.parse(url)

    def parse(self, url: str) -> "GitHubView":
        self.author = None
        self.repo = None
        self.org = None
        self.kind = None
        self.number = None
        self.ref = None
        self.page_url = None

        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() not in _GITHUB_HOSTS:
            return self
        parts = [part for part in parsed.path.split("/") if part]
        if not parts or any(part in {".", ".."} for part in parts):
            return self

        if parts[0] == "orgs":
            if len(parts) < 2:
                return self
            self.org = parts[1]
            if len(parts) >= 4 and parts[2] == "discussions" and parts[3].isdigit():
                self.kind = "org_discussion"
                self.number = parts[3]
                self.page_url = _github_page_url(["orgs", self.org, "discussions", parts[3]])
            else:
                self.kind = "org"
                self.page_url = _github_page_url(parts)
            return self

        self.author = parts[0]
        if len(parts) == 1:
            self.kind = "user"
            self.page_url = _github_page_url([self.author])
            return self

        self.repo = parts[1]
        self.kind = "repo"
        self.page_url = _github_page_url([self.author, self.repo])
        sub = parts[2:]
        if len(sub) >= 2 and sub[0] == "issues" and sub[1].isdigit():
            self.kind = "issue"
            self.number = sub[1]
            self.page_url = _github_page_url([self.author, self.repo, "issues", self.number])
        elif len(sub) >= 2 and sub[0] == "pull" and sub[1].isdigit():
            self.number = sub[1]
            if len(sub) >= 3 and sub[2] == "files":
                self.kind = "pull_files"
                self.page_url = _github_page_url([self.author, self.repo, "pull", self.number, "files"])
            else:
                self.kind = "pull"
                self.page_url = _github_page_url([self.author, self.repo, "pull", self.number])
        elif len(sub) >= 2 and sub[0] == "commit":
            self.kind = "commit"
            self.ref = sub[1]
            self.page_url = _github_page_url([self.author, self.repo, "commit", self.ref])
        elif len(sub) >= 3 and sub[0] == "releases" and sub[1] == "tag":
            self.kind = "release"
            self.ref = sub[2]
            self.page_url = _github_page_url([self.author, self.repo, "releases", "tag", self.ref])
        elif len(sub) >= 2 and sub[0] == "releases" and sub[1] == "latest":
            self.kind = "release_latest"
            self.page_url = _github_page_url([self.author, self.repo, "releases", "latest"])
        elif len(sub) >= 2 and sub[0] == "discussions" and sub[1].isdigit():
            self.kind = "discussion"
            self.number = sub[1]
            self.page_url = _github_page_url([self.author, self.repo, "discussions", self.number])
        return self

    @property
    def full_name(self) -> str:
        if self.org is not None:
            return f"orgs/{self.org}"
        if self.repo is not None:
            return f"{self.author}/{self.repo}"
        return str(self.author or "")

    @property
    def file_name(self) -> str:
        return self.full_name.replace("/", "_")

    def _repo_og_url(self) -> str | None:
        if self.author is None or self.repo is None:
            return None
        return _github_og_url([self.author, self.repo])

    def _object_og_url(self) -> str | None:
        if self.kind == "issue" and self.author and self.repo and self.number:
            return _github_og_url([self.author, self.repo, "issues", self.number])
        if self.kind in {"pull", "pull_files"} and self.author and self.repo and self.number:
            return _github_og_url([self.author, self.repo, "pull", self.number])
        if self.kind == "commit" and self.author and self.repo and self.ref:
            return _github_og_url([self.author, self.repo, "commit", self.ref])
        if self.kind == "release" and self.author and self.repo and self.ref:
            return _github_og_url([self.author, self.repo, "releases", "tag", self.ref])
        if self.kind == "discussion" and self.author and self.repo and self.number:
            return _github_og_url([self.author, self.repo, "discussions", self.number])
        if self.kind == "org_discussion" and self.org and self.number:
            return _github_og_url(["orgs", self.org, "discussions", self.number])
        return None

    async def _resolve_redirect_target(self) -> "GitHubView | None":
        if self.page_url is None:
            return None
        target = GitHubView(await _resolve_github_redirect(self.page_url))
        if target.kind in {"issue", "pull", "pull_files", "discussion", "org_discussion"}:
            return target
        return None

    async def _page_og_or_repo_fallback(self) -> str | None:
        if self.page_url is not None:
            og_url = await _fetch_github_og_image(self.page_url)
            if og_url is not None:
                return og_url
        return self._repo_og_url()

    async def head_any(self, url: str | None = None) -> str | None:
        if url is not None:
            self.parse(url)
        if self.kind in {None, "user", "org"}:
            return None
        if self.kind in {"issue", "pull", "pull_files"}:
            target = await self._resolve_redirect_target()
            if target is not None:
                resolved = target._object_og_url()
                if resolved is not None:
                    return resolved
            return self._object_og_url()
        if self.kind in {"discussion", "org_discussion"}:
            return self._object_og_url()
        if self.kind == "commit":
            if self.ref is not None and _is_full_git_sha(self.ref):
                return self._object_og_url()
            return await self._page_og_or_repo_fallback()
        if self.kind in {"release", "release_latest"}:
            return await self._page_og_or_repo_fallback()
        if self.kind == "repo":
            return await self._page_og_or_repo_fallback()
        return None

    @staticmethod
    async def _get(url: str) -> Image.Image:
        data = await screenshot_url(url)
        return Image.open(BytesIO(data))

    async def auto(self, url: str | None = None) -> Image.Image:
        if url is not None:
            self.parse(url)
        if self.page_url is None:
            raise NotImplementedError
        return await self._get(self.page_url)


_HF_HOSTS = frozenset({"huggingface.co", "www.huggingface.co", "hf.co", "www.hf.co"})
_HF_SOCIAL_BASE = "https://cdn-thumbnails.huggingface.co/social-thumbnails"
_HF_RESERVED_PATHS = frozenset(
    {
        "api",
        "blog",
        "brand",
        "changelog",
        "collections",
        "datasets",
        "docs",
        "enterprise",
        "front",
        "inference",
        "inference-endpoints",
        "join",
        "jobs",
        "kernels",
        "learn",
        "login",
        "logout",
        "models",
        "new",
        "notifications",
        "organizations",
        "papers",
        "posts",
        "pricing",
        "privacy",
        "pro",
        "search",
        "settings",
        "spaces",
        "static",
        "storage",
        "support",
        "tasks",
        "terms-of-service",
    }
)


def _hf_page_url(segments: list[str]) -> str:
    return "https://huggingface.co/" + "/".join(quote(segment, safe="") for segment in segments)


def _hf_social_url(*segments: str) -> str:
    return _HF_SOCIAL_BASE + "/" + "/".join(quote(segment, safe="") for segment in segments)


async def _fetch_hf_og_image(page_url: str) -> str | None:
    image_url = await _fetch_page_og_image(page_url)
    if image_url is None:
        return None
    parsed = urlsplit(image_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return None
    if host not in _HF_HOSTS and not host.endswith(".huggingface.co"):
        return None
    if host == "huggingface.co" and parsed.path.startswith("/front/thumbnails/"):
        return None
    return image_url


class HuggingFaceView:
    def __init__(self, url: str | None = None):
        self.kind: str | None = None
        self.name: str | None = None
        self.page_url: str | None = None
        self._og_url: str | None = None
        self._use_page_og = False
        if url is not None:
            self.parse(url)

    def parse(self, url: str) -> "HuggingFaceView":
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() not in _HF_HOSTS:
            return self
        parts: list[str] = []
        for raw in parsed.path.split("/"):
            if not raw:
                continue
            part = unquote(raw)
            if part in {"", ".", ".."} or "/" in part:
                return self
            parts.append(part)
        if not parts:
            return self

        first = parts[0]
        if first == "datasets":
            if len(parts) >= 3:
                return self._parse_repo("datasets", parts[1], parts[2], parts[3:], ["datasets"])
            return self
        if first == "spaces":
            if len(parts) >= 3:
                return self._parse_repo("spaces", parts[1], parts[2], parts[3:], ["spaces"])
            return self
        if first == "papers":
            if len(parts) >= 2:
                paper = parts[1]
                return self._set(
                    "papers",
                    paper,
                    _hf_page_url(["papers", paper]),
                    _hf_social_url("papers", paper, "gradient.png"),
                )
            return self
        if first == "collections":
            if len(parts) >= 3:
                owner, slug = parts[1], parts[2]
                return self._set(
                    "collections",
                    f"{owner}/{slug}",
                    _hf_page_url(["collections", owner, slug]),
                    use_page_og=True,
                )
            return self
        if first == "docs":
            if len(parts) >= 2:
                return self._set("docs", "/".join(parts[1:]), _hf_page_url(parts), use_page_og=True)
            return self
        if first == "blog":
            if len(parts) == 2:
                slug = parts[1]
                return self._set("blog", slug, _hf_page_url(["blog", slug]), use_page_og=True)
            return self
        if first == "learn":
            return self._parse_learn(parts[1:])
        if first == "organizations":
            if len(parts) >= 2:
                name = parts[1]
                return self._set("users", name, _hf_page_url(parts), _hf_social_url(f"{name}.png"))
            return self
        if first in _HF_RESERVED_PATHS:
            return self
        if len(parts) >= 2:
            return self._parse_repo("models", parts[0], parts[1], parts[2:], [])
        name = parts[0]
        return self._set("users", name, _hf_page_url([name]), _hf_social_url(f"{name}.png"))

    def _set(
        self,
        kind: str,
        name: str,
        page_url: str,
        og_url: str | None = None,
        *,
        use_page_og: bool = False,
    ) -> "HuggingFaceView":
        self.kind = kind
        self.name = name
        self.page_url = page_url
        self._og_url = og_url
        self._use_page_og = use_page_og
        return self

    def _parse_repo(
        self,
        kind: str,
        owner: str,
        repo: str,
        sub: list[str],
        prefix: list[str],
    ) -> "HuggingFaceView":
        base = [*prefix, owner, repo]
        if len(sub) >= 2 and sub[0] == "discussions" and sub[1].isdigit():
            og_url = _hf_social_url(kind, owner, repo, "discussions", f"{sub[1]}.png")
            page_url = _hf_page_url([*base, *sub])
        else:
            og_url = _hf_social_url(kind, owner, repo + ".png")
            page_url = _hf_page_url(base if sub and sub[0] in {"resolve", "raw", "embed"} else [*base, *sub])
        return self._set(kind, f"{owner}/{repo}", page_url, og_url)

    def _parse_learn(self, parts: list[str]) -> "HuggingFaceView":
        if not parts:
            return self
        course = parts[0]
        rest = parts[1:]
        if len(rest) == 2:
            og_url: str | None = _hf_social_url("learn", course, rest[0], f"{rest[1]}.png")
            use_page_og = False
        else:
            og_url = None
            use_page_og = True
        page_url = _hf_page_url(["learn", course, *rest]) if rest else _hf_page_url(["learn", course])
        name = f"{course}/{'/'.join(rest)}" if rest else course
        return self._set("learn", name, page_url, og_url, use_page_og=use_page_og)

    @property
    def full_name(self) -> str:
        return self.name or ""

    @property
    def file_name(self) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", self.full_name).strip("._")
        return safe[:120] or "preview"

    @property
    def rate_key(self) -> str:
        return f"huggingface:{self.kind}:{self.full_name.casefold()}"

    async def head(self) -> str | None:
        if self._og_url is not None:
            return self._og_url
        if self._use_page_og and self.page_url is not None:
            return await _fetch_hf_og_image(self.page_url)
        return None

    async def auto(self) -> Image.Image:
        if self.page_url is None:
            raise ValueError("Unsupported Hugging Face URL")
        data = await screenshot_url(self.page_url)
        return Image.open(BytesIO(data))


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
    await _aclose_preview_http_client()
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
            helps="无需显式命令，消息中含有以下内容时自动触发：\n- Bilibili BV号 / b23.tv短链 → 生成视频信息卡片\n- GitHub 仓库/issue/PR/commit/release/讨论链接 → 生成预览图\n- Hugging Face 模型/数据集/Space/论文/合集/文档/博客/课程/用户链接 → 生成预览图",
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

            async def send_bili(bv: str, data: dict[str, Any], path: str) -> None:
                try:
                    await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                        Message(ImageSegment(source=file_url(path), alt=data.get("title", "")))
                    )
                    _mark_parsed(session, f"bili:{bv}")
                except Exception as e:
                    ModuleClass.logger.error(f"发送B站视频 {bv} 失败: {e}")

            unique_bvs = list(dict.fromkeys(bv_id))
            prepare_tasks = [asyncio.create_task(prepare_bili(bv)) for bv in unique_bvs]
            send_tasks: list[asyncio.Task[None]] = []
            try:
                for completed in asyncio.as_completed(prepare_tasks):
                    item = await completed
                    if item is None:
                        continue
                    bv, data, path = item
                    send_tasks.append(asyncio.create_task(send_bili(bv, data, path)))
                if send_tasks:
                    await asyncio.gather(*send_tasks, return_exceptions=True)
            finally:
                for session_key in owned_session_keys:
                    _INFLIGHT_SESSIONS.discard(session_key)
                for task in prepare_tasks:
                    if not task.done():
                        task.cancel()
                for send_task in send_tasks:
                    if not send_task.done():
                        send_task.cancel()
                await asyncio.gather(*prepare_tasks, *send_tasks, return_exceptions=True)

        try:
            urls = _HTTP_URL_RE.findall(search_text) if "github.com/" in search_text else []
            for i in urls:
                if "github.com/" in i:
                    ghv = GitHubView(i)
                    if ghv.kind is None:
                        continue
                    rate_key = f"github:{ghv.full_name}"
                    if _rate_limited(session, rate_key):
                        continue
                    try:
                        og_url = await ghv.head_any()
                        if og_url is not None:
                            await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                                Message(ImageSegment(source=og_url, alt=ghv.full_name))
                            )
                    except Exception as e:
                        ModuleClass.logger.error(f"GitHub OG 预览失败: {e}")

                    path = f"./temps/github_{ghv.file_name}_{uuid.uuid4().hex[:8]}.png"
                    try:
                        if ghv.page_url is None:
                            raise NotImplementedError
                        raw_png = await screenshot_url(ghv.page_url)
                        await asyncio.to_thread(_write_bytes_file, path, raw_png)
                        await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                            Message(ImageSegment(source=file_url(path), alt=ghv.full_name))
                        )
                        _mark_parsed(session, rate_key)
                    except NotImplementedError:
                        pass
                    except Exception as e:
                        ModuleClass.logger.error(f"GitHub 预览失败: {e}")
                    finally:
                        with contextlib.suppress(OSError):
                            os.remove(path)
        except Exception as e:
            import traceback as _tb

            ModuleClass.logger.error(f"GitHub 预览失败: {e}\n{_tb.format_exc()}")

        await self._handle_huggingface_previews(search_text, session)

    async def _handle_huggingface_previews(self, search_text: str, session: int) -> None:
        if not any(marker in search_text for marker in ("huggingface.co/", "hf.co/")):
            return
        for url in _HTTP_URL_RE.findall(search_text):
            view = HuggingFaceView(url)
            if view.kind is None or view.page_url is None:
                continue
            if _rate_limited(session, view.rate_key):
                continue
            await self._send_huggingface_preview(view, session)

    async def _send_huggingface_preview(self, view: HuggingFaceView, session: int) -> None:
        try:
            og_url = await view.head()
            if og_url is not None:
                await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                    Message(ImageSegment(source=og_url, alt=view.full_name))
                )
        except Exception as e:
            ModuleClass.logger.error(f"Hugging Face OG 预览失败: {e}")

        path = f"./temps/huggingface_{view.file_name}_{uuid.uuid4().hex[:8]}.png"
        try:
            if view.page_url is None:
                raise ValueError("Unsupported Hugging Face URL")
            raw_png = await screenshot_url(view.page_url)
            await asyncio.to_thread(_write_bytes_file, path, raw_png)
            await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                Message(ImageSegment(source=file_url(path), alt=view.full_name))
            )
            _mark_parsed(session, view.rate_key)
        except Exception as e:
            ModuleClass.logger.error(f"Hugging Face 预览失败: {e}")
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)
