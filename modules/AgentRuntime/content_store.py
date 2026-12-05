"""Session-scoped storage for complete tool output.

Large tool results are written to disk and represented in model context by a
short preview plus a stable content id. The model can search or page through
the original text with the content tools.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hyperot import configurator

config = configurator.BotConfig.get("hyper-bot")


def _config_int(name: str, default: int) -> int:
    value = config.others.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


ROOT_DIR = Path("./temps/agent_content")
INLINE_CHARS = max(1, _config_int("agent_content_inline_chars", 4000))
PREVIEW_CHARS = max(1, _config_int("agent_content_preview_chars", 1200))
MAX_READ_CHARS = max(1, _config_int("agent_content_read_chars", 12000))
MAX_ITEM_CHARS = max(0, _config_int("agent_content_max_item_chars", 10_000_000))
TTL_HOURS = _config_int("agent_content_ttl_hours", 168)
MAX_ITEMS_PER_SCOPE = _config_int("agent_content_max_items", 300)
MAX_TOTAL_MB = _config_int("agent_content_max_mb", 512)
CLEANUP_INTERVAL_SECONDS = max(1, _config_int("agent_content_cleanup_interval", 600))
SEARCH_SNIPPET_CHARS = max(100, _config_int("agent_content_search_snippet_chars", 1200))
_HOT_TEXT_LIMIT = 4
_HOT_TEXT_MAX_CHARS = 16 * 1024 * 1024

_STORE_LOCK = threading.RLock()
_SCOPE_LOCKS_GUARD = threading.Lock()
_SCOPE_LOCKS: dict[str, threading.RLock] = {}
_scope_last_cleanup: dict[str, float] = {}
_META_INDEX_GUARD = threading.RLock()
_SCOPE_META_INDEX: dict[str, dict[str, dict[str, Any]]] = {}
_META_INDEX_ROOT: Path | None = None
_HOT_TEXT_GUARD = threading.RLock()


@dataclass(frozen=True)
class _HotDocument:
    text: str
    lower_text: str
    offsets: tuple[int, ...]


_HOT_TEXT_CACHE: OrderedDict[tuple[str, str, int], _HotDocument] = OrderedDict()
_HOT_TEXT_CHARS = 0
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _safe_scope(scope: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", scope or "default").strip("._")
    return (cleaned or "default")[:100]


def _scope_lock(scope: str) -> threading.RLock:
    with _SCOPE_LOCKS_GUARD:
        lock = _SCOPE_LOCKS.get(scope)
        if lock is None:
            lock = threading.RLock()
            _SCOPE_LOCKS[scope] = lock
        return lock


def _scope_locks_snapshot() -> list[threading.RLock]:
    with _SCOPE_LOCKS_GUARD:
        names = set(_SCOPE_LOCKS)
        if ROOT_DIR.is_dir():
            names.update(path.name for path in ROOT_DIR.iterdir() if path.is_dir())
    return [_scope_lock(name) for name in sorted(names)]


def _reset_meta_index_for_root() -> None:
    global _META_INDEX_ROOT
    with _META_INDEX_GUARD:
        if _META_INDEX_ROOT != ROOT_DIR:
            _SCOPE_META_INDEX.clear()
            _META_INDEX_ROOT = ROOT_DIR


def _scope_meta_locked(scope: str, directory: Path) -> dict[str, dict[str, Any]]:
    _reset_meta_index_for_root()
    with _META_INDEX_GUARD:
        existing = _SCOPE_META_INDEX.get(scope)
        if existing is not None:
            return existing
        index: dict[str, dict[str, Any]] = {}
        if directory.is_dir():
            for meta_path in directory.glob("*.json"):
                text_path = meta_path.with_suffix(".txt")
                if not text_path.is_file():
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(meta, dict):
                    index[meta_path.stem] = meta
        _SCOPE_META_INDEX[scope] = index
        return index


def _invalidate_meta_index() -> None:
    with _META_INDEX_GUARD:
        _SCOPE_META_INDEX.clear()


def _invalidate_hot_text(scope: str, content_id: str) -> None:
    global _HOT_TEXT_CHARS
    with _HOT_TEXT_GUARD:
        keys = [key for key in _HOT_TEXT_CACHE if key[0] == scope and key[1] == content_id]
        for key in keys:
            document = _HOT_TEXT_CACHE.pop(key)
            _HOT_TEXT_CHARS -= _document_size(document)


def clear_hot_text_cache() -> None:
    global _HOT_TEXT_CHARS
    with _HOT_TEXT_GUARD:
        _HOT_TEXT_CACHE.clear()
        _HOT_TEXT_CHARS = 0


def _document_size(document: _HotDocument) -> int:
    return len(document.text) + len(document.lower_text) + 8 * len(document.offsets)


def _read_hot_document(scope: str, content_id: str, path: Path) -> _HotDocument:
    global _HOT_TEXT_CHARS
    mtime_ns = path.stat().st_mtime_ns
    key = (scope, content_id, mtime_ns)
    with _HOT_TEXT_GUARD:
        cached = _HOT_TEXT_CACHE.get(key)
        if cached is not None:
            _HOT_TEXT_CACHE.move_to_end(key)
            return cached
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    cursor = 0
    for line in lines:
        offsets.append(cursor)
        cursor += len(line)
    if not offsets and text:
        offsets.append(0)
    document = _HotDocument(text=text, lower_text=text.lower(), offsets=tuple(offsets))
    with _HOT_TEXT_GUARD:
        previous = _HOT_TEXT_CACHE.pop(key, None)
        if previous is not None:
            _HOT_TEXT_CHARS -= _document_size(previous)
        _HOT_TEXT_CACHE[key] = document
        _HOT_TEXT_CHARS += _document_size(document)
        while len(_HOT_TEXT_CACHE) > _HOT_TEXT_LIMIT or _HOT_TEXT_CHARS > _HOT_TEXT_MAX_CHARS:
            _, removed = _HOT_TEXT_CACHE.popitem(last=False)
            _HOT_TEXT_CHARS -= _document_size(removed)
    return document


def _atomic_write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


def _query_terms(query: str) -> list[str]:
    query = query.strip().lower()
    if not query:
        return []
    terms = {query}
    terms.update(re.findall(r"[a-z0-9_./:+-]{2,}", query))
    for chunk in re.findall(r"[\u4e00-\u9fff]+", query):
        if len(chunk) <= 8:
            terms.add(chunk)
        for size in (2, 3):
            terms.update(chunk[index : index + size] for index in range(max(0, len(chunk) - size + 1)))
    return sorted((term for term in terms if len(term) >= 2), key=len, reverse=True)[:64]


def _accessed_at(meta: dict[str, Any]) -> float:
    return float(meta.get("accessed_at") or meta.get("created_at") or 0)


def _range_sort_score(item: list[int]) -> int:
    return item[3]


def _entry_accessed(item: tuple[Path, Path, dict[str, Any]]) -> float:
    return _accessed_at(item[2])


class ContentStore:
    """Store and retrieve complete text for one Agent context."""

    def __init__(self, scope: str) -> None:
        self.scope = _safe_scope(scope)
        self.directory = ROOT_DIR / self.scope
        self._lock = _scope_lock(self.scope)

    @staticmethod
    def should_preserve(text: str) -> bool:
        return len(text) > INLINE_CHARS

    @staticmethod
    def preview(text: str) -> str:
        if len(text) <= PREVIEW_CHARS:
            return text
        return text[:PREVIEW_CHARS] + "\n..."

    def _paths(self, content_id: str) -> tuple[Path, Path]:
        if not _ID_RE.fullmatch(content_id):
            raise ValueError("content_id 格式非法")
        return self.directory / f"{content_id}.txt", self.directory / f"{content_id}.json"

    def put(
        self,
        text: str,
        *,
        kind: str,
        source: str = "",
        title: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist text and return its metadata."""
        now = int(time.time())
        content_id = f"c_{now}_{uuid.uuid4().hex[:10]}"
        original_chars = len(text)
        stored = text[:MAX_ITEM_CHARS] if MAX_ITEM_CHARS > 0 else text
        text_path, meta_path = self._paths(content_id)
        meta: dict[str, Any] = {
            "content_id": content_id,
            "scope": self.scope,
            "kind": kind or "content",
            "source": source or "",
            "title": title or "",
            "chars": len(stored),
            "original_chars": original_chars,
            "truncated": len(stored) < original_chars,
            "created_at": now,
            "accessed_at": now,
        }
        if metadata:
            meta["metadata"] = metadata
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            _atomic_write(text_path, stored)
            _atomic_write_json(meta_path, meta)
            _scope_meta_locked(self.scope, self.directory)[content_id] = meta
            self._maybe_cleanup_locked()
        return meta

    def info(self, content_id: str) -> dict[str, Any] | None:
        try:
            text_path, meta_path = self._paths(content_id)
        except ValueError:
            return None
        with self._lock:
            index = _scope_meta_locked(self.scope, self.directory)
            meta = index.get(content_id)
            if meta is None:
                return None
            if not text_path.is_file():
                index.pop(content_id, None)
                with contextlib.suppress(OSError):
                    meta_path.unlink()
                _invalidate_hot_text(self.scope, content_id)
                return None
            self._touch(meta, meta_path)
            return meta

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return recently used content metadata for this scope."""
        limit = max(1, min(limit, 100))
        with self._lock:
            entries = list(_scope_meta_locked(self.scope, self.directory).values())
        entries.sort(
            key=_accessed_at,
            reverse=True,
        )
        keys = (
            "content_id",
            "kind",
            "source",
            "title",
            "chars",
            "original_chars",
            "truncated",
            "created_at",
            "accessed_at",
        )
        return [{key: item.get(key) for key in keys} for item in entries[:limit]]

    def read(self, content_id: str, offset: int = 0, limit: int = 4000) -> dict[str, Any]:
        """Read a character range and return the continuation cursor."""
        with self._lock:
            info = self.info(content_id)
            if info is None:
                return {"error": f"内容 {content_id} 不存在或已清理"}
            text_path, _ = self._paths(content_id)
            try:
                document = _read_hot_document(self.scope, content_id, text_path)
            except OSError:
                return {"error": f"内容 {content_id} 读取失败"}

        text = document.text
        total = len(text)
        if offset < 0:
            offset = max(0, total + offset)
        offset = min(max(0, offset), total)
        limit = max(1, min(limit, MAX_READ_CHARS))
        end = min(total, offset + limit)
        chunk = text[offset:end]
        return {
            "content_id": content_id,
            "offset": offset,
            "end": end,
            "total_chars": total,
            "next_offset": end if end < total else None,
            "item_truncated": bool(info.get("truncated")),
            "text": chunk,
        }

    def search(
        self,
        content_id: str,
        query: str,
        max_results: int = 5,
        context_lines: int = 2,
    ) -> dict[str, Any]:
        """Search lines and return merged snippets with exact character ranges."""
        terms = _query_terms(query)
        if not terms:
            return {"error": "搜索关键词不能为空"}
        with self._lock:
            info = self.info(content_id)
            if info is None:
                return {"error": f"内容 {content_id} 不存在或已清理"}
            text_path, _ = self._paths(content_id)
            try:
                document = _read_hot_document(self.scope, content_id, text_path)
            except OSError:
                return {"error": f"内容 {content_id} 读取失败"}

        text = document.text
        lower_text = document.lower_text if len(document.lower_text) == len(text) else text
        offsets = document.offsets
        query_lower = query.strip().lower()
        hits: dict[int, int] = {}
        for term in terms:
            start = 0
            while (position := lower_text.find(term, start)) >= 0:
                line_index = max(0, bisect.bisect_right(offsets, position) - 1)
                hits[line_index] = hits.get(line_index, 0) + (5 if term == query_lower else 1)
                start = position + max(1, len(term))
        if not hits:
            return {"content_id": content_id, "query": query, "matches": []}

        context_lines = max(0, min(context_lines, 10))
        max_results = max(1, min(max_results, 20))
        ranges: list[list[int]] = []
        for line_index, score in sorted(hits.items()):
            start = max(0, line_index - context_lines)
            end = min(len(offsets) - 1, line_index + context_lines)
            if ranges and start <= ranges[-1][1] + 1:
                ranges[-1][1] = max(ranges[-1][1], end)
                ranges[-1][2] += 1
                ranges[-1][3] = max(ranges[-1][3], score)
            else:
                ranges.append([start, end, 1, score])
        ranges.sort(key=_range_sort_score, reverse=True)
        matches: list[dict[str, Any]] = []
        for start, end, hit_count, _ in ranges[:max_results]:
            start_offset = offsets[start]
            end_offset = offsets[end + 1] if end + 1 < len(offsets) else len(text)
            snippet = text[start_offset:end_offset]
            if len(snippet) > SEARCH_SNIPPET_CHARS:
                snippet = snippet[:SEARCH_SNIPPET_CHARS] + "\n..."
            matches.append(
                {
                    "start_offset": start_offset,
                    "end_offset": end_offset,
                    "start_line": start + 1,
                    "end_line": end + 1,
                    "hit_lines": hit_count,
                    "text": snippet,
                }
            )
        return {
            "content_id": content_id,
            "query": query,
            "total_chars": len(text),
            "matches": matches,
        }

    def _load_meta(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _touch(self, meta: dict[str, Any], path: Path) -> None:
        now = int(time.time())
        if now - int(meta.get("accessed_at") or 0) < 300:
            return
        meta["accessed_at"] = now
        with contextlib.suppress(OSError):
            _atomic_write_json(path, meta)

    def _maybe_cleanup_locked(self) -> None:
        now = time.time()
        scope_count = len(_scope_meta_locked(self.scope, self.directory))
        scope_overflow = MAX_ITEMS_PER_SCOPE > 0 and scope_count > MAX_ITEMS_PER_SCOPE
        with _SCOPE_LOCKS_GUARD:
            last_cleanup = _scope_last_cleanup.get(self.scope, 0.0)
        if not scope_overflow and now - last_cleanup < CLEANUP_INTERVAL_SECONDS:
            return
        try:
            with contextlib.suppress(Exception):
                _cleanup_scope_locked(self.directory, now)
        finally:
            with _SCOPE_LOCKS_GUARD:
                _scope_last_cleanup[self.scope] = now


def _iter_scope_entries(directory: Path) -> list[tuple[Path, Path, dict[str, Any]]]:
    entries: list[tuple[Path, Path, dict[str, Any]]] = []
    if not directory.is_dir():
        return entries
    for meta_path in directory.glob("*.json"):
        text_path = meta_path.with_suffix(".txt")
        if not text_path.is_file():
            with contextlib.suppress(OSError):
                meta_path.unlink()
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            _delete_entry(text_path, meta_path)
            continue
        if isinstance(meta, dict):
            entries.append((text_path, meta_path, meta))
    return entries


def _cleanup_scope_locked(directory: Path, now: float) -> None:
    scope = directory.name
    index = _scope_meta_locked(scope, directory)
    entries = [
        (directory / f"{content_id}.txt", directory / f"{content_id}.json", meta) for content_id, meta in index.items()
    ]
    if TTL_HOURS > 0:
        cutoff = now - TTL_HOURS * 3600
        survivors: list[tuple[Path, Path, dict[str, Any]]] = []
        for entry in entries:
            if _accessed_at(entry[2]) < cutoff:
                _delete_entry(entry[0], entry[1])
            else:
                survivors.append(entry)
        entries = survivors
    if MAX_ITEMS_PER_SCOPE <= 0:
        return
    entries.sort(key=_entry_accessed)
    for text_path, meta_path, _ in entries[: max(0, len(entries) - MAX_ITEMS_PER_SCOPE)]:
        _delete_entry(text_path, meta_path)


def _iter_entries() -> list[tuple[Path, Path, dict[str, Any]]]:
    entries: list[tuple[Path, Path, dict[str, Any]]] = []
    if not ROOT_DIR.is_dir():
        return entries
    for meta_path in ROOT_DIR.glob("*/*.json"):
        text_path = meta_path.with_suffix(".txt")
        if not text_path.is_file():
            with contextlib.suppress(OSError):
                meta_path.unlink()
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            with contextlib.suppress(OSError):
                meta_path.unlink()
            with contextlib.suppress(OSError):
                text_path.unlink()
            continue
        if isinstance(meta, dict):
            entries.append((text_path, meta_path, meta))
    return entries


def _delete_entry(text_path: Path, meta_path: Path) -> None:
    with contextlib.suppress(OSError):
        text_path.unlink()
    with contextlib.suppress(OSError):
        meta_path.unlink()
    scope = text_path.parent.name
    content_id = text_path.stem
    _invalidate_hot_text(scope, content_id)
    with _META_INDEX_GUARD:
        _SCOPE_META_INDEX.get(scope, {}).pop(content_id, None)


def cleanup_all_locked(now: float | None = None) -> dict[str, int]:
    """Delete expired, excess, oversized and orphaned content files."""
    now = now or time.time()
    entries = _iter_entries()
    removed = {"expired": 0, "overflow": 0, "orphan": 0}

    if TTL_HOURS > 0:
        cutoff = now - TTL_HOURS * 3600
        survivors: list[tuple[Path, Path, dict[str, Any]]] = []
        for text_path, meta_path, meta in entries:
            if _accessed_at(meta) < cutoff:
                _delete_entry(text_path, meta_path)
                removed["expired"] += 1
            else:
                survivors.append((text_path, meta_path, meta))
        entries = survivors

    if MAX_ITEMS_PER_SCOPE > 0:
        by_scope: dict[str, list[tuple[Path, Path, dict[str, Any]]]] = {}
        for entry in entries:
            by_scope.setdefault(str(entry[2].get("scope") or entry[0].parent.name), []).append(entry)
        removed_paths: set[Path] = set()
        for scoped in by_scope.values():
            scoped.sort(key=_entry_accessed)
            for text_path, meta_path, _ in scoped[: max(0, len(scoped) - MAX_ITEMS_PER_SCOPE)]:
                _delete_entry(text_path, meta_path)
                removed_paths.add(meta_path)
                removed["overflow"] += 1
        entries = [entry for entry in entries if entry[1] not in removed_paths]

    if MAX_TOTAL_MB > 0:
        total_bytes = 0
        sized: list[tuple[float, int, Path, Path]] = []
        for text_path, meta_path, meta in entries:
            try:
                size = text_path.stat().st_size
            except OSError:
                continue
            total_bytes += size
            accessed = float(meta.get("accessed_at") or meta.get("created_at") or 0)
            sized.append((accessed, size, text_path, meta_path))
        max_bytes = MAX_TOTAL_MB * 1024 * 1024
        for _, size, text_path, meta_path in sorted(sized):
            if total_bytes <= max_bytes:
                break
            _delete_entry(text_path, meta_path)
            total_bytes -= size
            removed["overflow"] += 1

    if ROOT_DIR.is_dir():
        for path in ROOT_DIR.glob("*/*.tmp"):
            with contextlib.suppress(OSError):
                path.unlink()
                removed["orphan"] += 1
        for text_path in ROOT_DIR.glob("*/*.txt"):
            meta_path = text_path.with_suffix(".json")
            if not meta_path.exists():
                with contextlib.suppress(OSError):
                    text_path.unlink()
                    removed["orphan"] += 1
                    _invalidate_hot_text(text_path.parent.name, text_path.stem)
        for scope_dir in ROOT_DIR.iterdir():
            if scope_dir.is_dir() and not any(scope_dir.iterdir()):
                with contextlib.suppress(OSError):
                    scope_dir.rmdir()
    _invalidate_meta_index()
    return removed


def cleanup_all() -> dict[str, int]:
    """Thread-safe cleanup entry point for startup and periodic maintenance."""
    with _STORE_LOCK:
        scope_locks = _scope_locks_snapshot()
        for lock in scope_locks:
            lock.acquire()
        try:
            result = cleanup_all_locked()
            return result
        finally:
            for lock in reversed(scope_locks):
                lock.release()
