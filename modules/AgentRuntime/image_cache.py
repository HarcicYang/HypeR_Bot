"""基于 URL hash 的磁盘图片缓存。

把远程图片下载为本地文件,按 sha256(url) 作为键,避免在内存中持有
base64 data URI。下载结果不区分成功/失败地常驻内存才是泄漏;这里失败
不落盘,下次重试。
"""

import asyncio
import base64
import hashlib
import os
from collections import OrderedDict

EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

CACHE_DIR = "./temps/image_cache"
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


def _extension_for_mime(mime: str) -> str:
    suffix = mime.split("/")[-1] if "/" in mime else ""
    if suffix in {"", "svg+xml", "octet-stream"}:
        return ".bin"
    return f".{suffix}"


def _path_for(url: str) -> str:
    return os.path.join(CACHE_DIR, hashlib.sha256(url.encode("utf-8")).hexdigest())


def _data_uri(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    mime = EXT_MIME.get(ext, "application/octet-stream")
    with open(path, "rb") as f:
        raw = f.read()
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise ValueError("cached image empty or too large")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


async def load_or_download(url: str) -> str | None:
    """返回可直接放进 OpenAI image_url 的 data URI;失败返回 None。"""
    cached = _cache_get(url)
    if cached is not None:
        return cached
    path = _path_for(url)
    try:
        data_uri = await asyncio.to_thread(_read_existing, path)
        _cache_put(url, data_uri)
        return data_uri
    except (OSError, ValueError):
        pass
    try:
        from hyperot.network import httpx_get

        resp = await httpx_get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        if resp.status_code != 200:
            return None
        raw = resp.content
        if not raw or len(raw) > 10 * 1024 * 1024:
            return None
        import filetype

        guessed = filetype.guess(raw)
        mime = guessed.mime if guessed is not None else "image/png"
        ext = _extension_for_mime(mime)
        target = path + ext
        await asyncio.to_thread(_atomic_write, target, raw)
        data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        _cache_put(url, data_uri)
        return data_uri
    except Exception:
        return None


def _read_existing(path: str) -> str:
    for ext in _CACHE_EXTENSIONS:
        candidate = path + ext
        try:
            if os.path.isfile(candidate):
                return _data_uri(candidate)
        except (OSError, ValueError):
            continue
    raise FileNotFoundError(path)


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


def _atomic_write(target: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, target)
