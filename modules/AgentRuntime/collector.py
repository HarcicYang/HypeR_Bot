"""Buffered QQ message and notice collection for Agent contexts."""

import asyncio
import inspect
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal, Protocol, TypeGuard

from hyperot import configurator, hyperogger

from modules.AgentRuntime.models import EvType, PermGroup, TurnMetrics

config = configurator.BotConfig.get("hyper-bot")
logger = hyperogger.Logger()
logger.set_level(config.log_level)

# 缓冲达到 MAX_BUFFER 条时,把最旧的事件折叠成一条压缩摘要(仅用时间线拼接,不再调用 LLM)。
# 折叠后保留最近 KEEP_AFTER_COMPRESS 条原始事件,摘要文本自身受 MAX_SUMMARY_CHARS 限制。
DEFAULT_MAX_BUFFER = 80
DEFAULT_KEEP_AFTER_COMPRESS = 60
DEFAULT_MAX_SUMMARY_CHARS = 8000
TRUNCATED_MARK = "（更早的压缩内容已按字符上限淘汰）"


def _is_digest(item: Any) -> TypeGuard[dict[str, Any]]:
    """buffer 是混存的:压缩摘要是 dict,原始事件是 repr(event) 字符串。"""
    return isinstance(item, dict) and bool(item.get("compressed"))


def _config_int(key: str, default: int) -> int:
    """读取 config.others 中的正整数配置,非法值回退默认。"""
    try:
        value = int(config.others.get(key) or default)
    except (TypeError, ValueError):
        logger.warning(f"配置 {key} 非法,使用默认值 {default}")
        return default
    return value if value > 0 else default


def event_repr(event: Any) -> str:
    """Serialize an event for Agent history with its timestamp shown in local time."""
    timestamp = getattr(event, "timestamp", None)
    model_copy = getattr(event, "model_copy", None)
    if (
        isinstance(timestamp, datetime)
        and timestamp.tzinfo is not None
        and timestamp.utcoffset() != timestamp.astimezone().utcoffset()
        and callable(model_copy)
    ):
        event = model_copy(update={"timestamp": timestamp.astimezone()})
    return repr(event)


class EventHandlerCore(Protocol):
    async def event_handler(
        self,
        event: Any,
        ev_type: EvType,
        scene_id: int,
        perm_group: PermGroup = "member",
        principal_id: int | None = None,
        self_id: int | None = None,
        tool_choice: str = "auto",
        metrics: TurnMetrics | None = None,
    ) -> None: ...


class Collector:
    MAX_BUFFER = DEFAULT_MAX_BUFFER

    def __init__(
        self,
        sid: int,
        stype: Literal["grp", "usr"],
        resolve_core: Callable[[], EventHandlerCore | Awaitable[EventHandlerCore | None] | None],
        on_immediate_done: Callable[[], None] | None = None,
    ) -> None:
        """resolve_core: 使用当前会话的 AgentCore(惰性解析)。

        不直接持有 core:空闲回收可能删除并重建核心,collector 只保留
        缓冲区与收集窗口,发起处理时经回调现取(为空会保留 buffer 重试)。
        """
        self.sid = sid
        self.stype = stype
        self._resolve_core = resolve_core
        self.max_buffer = _config_int("agent_collector_max_buffer", DEFAULT_MAX_BUFFER)
        self.keep_after_compress = _config_int("agent_collector_keep_after_compress", DEFAULT_KEEP_AFTER_COMPRESS)
        self.max_summary_chars = _config_int("agent_collector_max_summary_chars", DEFAULT_MAX_SUMMARY_CHARS)
        if self.keep_after_compress >= self.max_buffer:
            # 保留量不小于触发线会让折叠永不发生(缓冲将无上限增长),直接回退整套默认值。
            logger.warning(
                f"agent_collector_keep_after_compress({self.keep_after_compress}) 不小于 "
                f"agent_collector_max_buffer({self.max_buffer}),回退为默认 "
                f"{DEFAULT_MAX_BUFFER}/{DEFAULT_KEEP_AFTER_COMPRESS}"
            )
            self.max_buffer = DEFAULT_MAX_BUFFER
            self.keep_after_compress = DEFAULT_KEEP_AFTER_COMPRESS
        self.buffer: list[Any] = []
        self._on_immediate_done = on_immediate_done
        self.doing_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._pending: TurnMetrics | None = None
        self._deadline = 0.0
        self._trigger: tuple[int | None, PermGroup, int | None] = (None, "member", None)

    @property
    def active(self) -> bool:
        return self.doing_task is not None and not self.doing_task.done()

    def shutdown(self) -> None:
        self._pending = None
        self.buffer.clear()
        if self.doing_task is not None:
            self.doing_task.cancel()

    def _timeline(self, events: list[Any]) -> str:
        """把事件渲染为时间线文本;已折叠的摘要条目直接取其摘要正文。"""
        lines: list[str] = []
        for event in events:
            if _is_digest(event):
                summary = event.get("summary")
                if isinstance(summary, str) and summary.strip():
                    lines.append(summary.strip())
                continue
            lines.append(event if isinstance(event, str) else event_repr(event))
        return "\n".join(lines)

    def _compress(self) -> int:
        """把最旧的事件折叠进缓冲头部的一条压缩摘要。

        字符上限只约束压缩摘要本身(超限时从最旧处截断),原始事件不做截断。
        返回本次折叠的事件条数,未触发折叠时为 0。
        """
        overflow = len(self.buffer) - self.keep_after_compress
        if overflow <= 0:
            return 0
        folded = self.buffer[:overflow]
        self.buffer = self.buffer[overflow:]
        text = self._timeline(folded)
        old_digest = next((item for item in folded if _is_digest(item)), None)
        count = (int(old_digest.get("count") or 0) if old_digest else 0) + sum(
            1 for item in folded if not _is_digest(item)
        )
        if len(text) > self.max_summary_chars:
            start = len(text) - self.max_summary_chars + len(TRUNCATED_MARK) + 1
            boundary = text.find("\n", start - 1)
            tail = text[boundary + 1 :] if boundary >= 0 else text[start:]
            text = f"{TRUNCATED_MARK}\n{tail}"[: self.max_summary_chars]
        self.buffer.insert(
            0,
            {
                "compressed": True,
                "count": count,
                "note": f"以下为较早 {count} 条消息的压缩摘要(按时间顺序,发送者+时间+文本):",
                "summary": text,
            },
        )
        return overflow

    def _maybe_compress(self) -> None:
        if len(self.buffer) < self.max_buffer:
            return
        before = len(self.buffer)
        folded = self._compress()
        logger.info(f"{self.stype} {self.sid}: 缓存达 {before} 条,已把最早的 {folded} 条折叠为压缩摘要")

    def append_passive(self, event: Any) -> None:
        self.buffer.append(event)
        self._maybe_compress()

    def trigger(
        self,
        event: Any,
        principal_id: int | None,
        perm_group: PermGroup,
        self_id: int | None,
        *,
        immediate: bool,
    ) -> None:
        now = time.monotonic()
        self.append_passive(event)
        self._trigger = principal_id, perm_group, self_id
        if self._pending is None:
            self._pending = TurnMetrics(started=now, trigger="normal")
            self._deadline = now + 3
        if immediate:
            self._pending.trigger = "immediate"
            self._deadline = min(self._deadline, now)
        elif now < self._deadline:
            self._deadline = min(now + 3, self._pending.started + 8)
        if not self.active:
            self.doing_task = asyncio.create_task(self._run())
        elif immediate:
            self._wake.set()

    async def _run(self) -> None:
        while self._pending is not None:
            remaining = self._deadline - time.monotonic()
            if remaining > 0:
                self._wake.clear()
                try:
                    async with asyncio.timeout(remaining):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            try:
                core = self._resolve_core()
                if inspect.isawaitable(core):
                    core = await core
            except Exception:
                logger.error(traceback.format_exc())
                core = None
            if core is None:
                await asyncio.sleep(3)
                continue

            metrics, self._pending = self._pending, None
            metrics.collect_ms = (self._deadline - metrics.started) * 1000
            principal_id, perm_group, self_id = self._trigger
            batch = self.buffer
            self.buffer = []
            try:
                await core.event_handler(
                    event=[item if isinstance(item, (str, dict)) else event_repr(item) for item in batch],
                    ev_type="group" if self.stype == "grp" else "private",
                    scene_id=self.sid,
                    perm_group=perm_group,
                    principal_id=principal_id,
                    self_id=self_id,
                    metrics=metrics,
                )
                if metrics.trigger == "immediate" and self._on_immediate_done is not None:
                    self._on_immediate_done()
            except Exception:
                logger.error(traceback.format_exc())
