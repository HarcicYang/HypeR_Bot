"""Image source normalization and disk-backed download cache."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import os
import time
from collections import OrderedDict
from urllib.parse import unquote

import httpx

EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

CACHE_DIR = "./temps/image_cache"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
_CACHE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".ico",
    ".svg",
    ".svg+xml",
    ".x-icon",
    ".avif",
    ".heic",
    ".bin",
)
_URI_CACHE_LIMIT = 32
_URI_CACHE_MAX_CHARS = 32 * 1024 * 1024
_URI_CACHE: OrderedDict[str, str] = OrderedDict()
_URI_CACHE_CHARS = 0
_INFLIGHT: dict[str, asyncio.Task[str | None]] = {}
_CLIENT: httpx.AsyncClient | None = None


def _extension_for_mime(mime: str) -> str:
    suffix = mime.split("/")[-1] if "/" in mime else ""
    if suffix in {"", "svg+xml", "octet-stream"}:
        return ".bin"
    return f".{suffix}"


def _path_for(url: str) -> str:
    return os.path.join(CACHE_DIR, hashlib.sha256(url.encode("utf-8")).hexdigest())


def _client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            timeout=httpx.Timeout(20),
        )
    return _CLIENT


def _guess_mime(raw: bytes) -> str:
    import filetype

    guessed = filetype.guess(raw)
    return guessed.mime if guessed is not None else "image/png"


def _file_data_uri(path: str) -> str | None:
    try:
        with open(path, "rb") as file:
            raw = file.read()
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            return None
        return f"data:{_guess_mime(raw)};base64,{base64.b64encode(raw).decode('ascii')}"
    except (OSError, ValueError):
        return None


def _data_uri(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    mime = EXT_MIME.get(ext, "application/octet-stream")
    with open(path, "rb") as file:
        raw = file.read()
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("cached image empty or too large")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _read_existing(path: str) -> str:
    for ext in _CACHE_EXTENSIONS:
        candidate = path + ext
        try:
            if os.path.isfile(candidate):
                return _data_uri(candidate)
        except (OSError, ValueError):
            continue
    raise FileNotFoundError(path)


async def _download_stream(url: str) -> bytes | None:
    try:
        async with _client().stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as response:
            if response.status_code != 200:
                return None
            declared = response.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > MAX_IMAGE_BYTES:
                        return None
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    return None
                chunks.append(chunk)
            raw = b"".join(chunks)
            return raw or None
    except (httpx.HTTPError, OSError):
        return None


async def _load_or_download_uncached(url: str) -> str | None:
    try:
        path = _path_for(url)
        try:
            data_uri = await asyncio.to_thread(_read_existing, path)
            _cache_put(url, data_uri)
            return data_uri
        except (OSError, ValueError):
            pass

        raw = await _download_stream(url)
        if raw is None:
            return None
        mime = _guess_mime(raw)
        target = path + _extension_for_mime(mime)
        await asyncio.to_thread(_atomic_write, target, raw)
        data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        _cache_put(url, data_uri)
        return data_uri
    except Exception:
        return None


def _finish_inflight(url: str, task: asyncio.Task[str | None]) -> None:
    if _INFLIGHT.get(url) is task:
        _INFLIGHT.pop(url, None)
    if not task.cancelled():
        task.exception()


async def load_or_download(url: str) -> str | None:
    """Return a data URI, coalescing concurrent downloads for the same URL."""
    cached = _cache_get(url)
    if cached is not None:
        return cached
    task = _INFLIGHT.get(url)
    if task is None:
        task = asyncio.create_task(_load_or_download_uncached(url))
        _INFLIGHT[url] = task
        task.add_done_callback(lambda done: _finish_inflight(url, done))
    return await asyncio.shield(task)


async def resolve_image_data_uri(source: str) -> str | None:
    """Normalize an HTTP URL, base64 payload, file URI, or local path to a data URI."""
    cached = _cache_get(source)
    if cached is not None:
        return cached
    if source.startswith(("http://", "https://")):
        return await load_or_download(source)
    if source.startswith("base64://"):
        raw = source[len("base64://") :]
        try:
            decoded = base64.b64decode(raw, validate=True)
        except (ValueError, TypeError):
            return None
        if not decoded or len(decoded) > MAX_IMAGE_BYTES:
            return None
        data_uri = f"data:{_guess_mime(decoded)};base64,{raw}"
        _cache_put(source, data_uri)
        return data_uri
    path = unquote(source[len("file://") :] if source.startswith("file://") else source)
    if not path or not os.path.isfile(path):
        return None
    data_uri = await asyncio.to_thread(_file_data_uri, path)
    if data_uri is not None:
        _cache_put(source, data_uri)
    return data_uri


def _cache_get(url: str) -> str | None:
    item = _URI_CACHE.get(url)
    if item is not None:
        _URI_CACHE.move_to_end(url)
    return item


def _cache_put(url: str, data_uri: str) -> None:
    global _URI_CACHE_CHARS
    if len(data_uri) > _URI_CACHE_MAX_CHARS:
        return
    previous = _URI_CACHE.pop(url, None)
    if previous is not None:
        _URI_CACHE_CHARS -= len(previous)
    _URI_CACHE[url] = data_uri
    _URI_CACHE_CHARS += len(data_uri)
    while len(_URI_CACHE) > _URI_CACHE_LIMIT or _URI_CACHE_CHARS > _URI_CACHE_MAX_CHARS:
        _, removed = _URI_CACHE.popitem(last=False)
        _URI_CACHE_CHARS -= len(removed)


def clear_cache() -> None:
    global _URI_CACHE_CHARS
    _URI_CACHE.clear()
    _URI_CACHE_CHARS = 0


async def aclose() -> None:
    global _CLIENT
    client = _CLIENT
    _CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _atomic_write(target: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = f"{target}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with open(tmp, "wb") as file:
            file.write(raw)
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
