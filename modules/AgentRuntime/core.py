"""Agent core runtime implementation."""

import asyncio
import contextlib
import copy
import inspect
import json
import os
import re
import time
import traceback
from collections import OrderedDict
from typing import Any, Literal, cast
from urllib.parse import urlparse

import openai
from hyperot import configurator, hyperogger
from hyperot.protocol.builder import OneBotEventBuilder, OneBotJsonMessageBuilder
from hyperot.v2 import ClientAPI

import ModuleClass
from modules.AgentRuntime.api_profiles import ApiProfileManager, ApiRuntime
from modules.AgentRuntime.capture import CaptureActions as _CaptureActions
from modules.AgentRuntime.capture import decode_message_event as _decode_event
from modules.AgentRuntime.config_io import set_config_other
from modules.AgentRuntime.dsml import parse_embedded_tool_calls as _parse_embedded_tool_calls
from modules.AgentRuntime.models import (
    HISTORY_PATH,
    REPORT_TIMEOUT,
    TASKS_PATH,
    AgentEvent,
    EvType,
    PermGroup,
    SessionKey,
)
from modules.AgentRuntime.profiles import AgentProfile as _AgentProfile
from modules.AgentRuntime.profiles import current_profile_name as _current_profile_name
from modules.AgentRuntime.profiles import history_needs_profile_summary as _history_needs_profile_summary
from modules.AgentRuntime.profiles import load_profiles as _runtime_load_profiles
from modules.AgentRuntime.prompts import (
    CONTENT_RULE,
    OUTPUT_RULE,
    PROFILE_SUMMARY_MARKER,
    PROFILE_SUMMARY_MERGE_SYSTEM,
    PROFILE_SUMMARY_SYSTEM,
    ROLE_PROMPT,
    SUBAGENT_RULE,
    SYSTEM_CONTEXT_PROMPT,
)
from modules.AgentRuntime.prompts import (
    build_system_prompt as _build_system_prompt,
)
from modules.AgentRuntime.prompts import (
    web_search_note as _web_search_note,
)
from modules.AgentRuntime.tool_text import build_tools_section as _build_tools_section
from modules.AgentTools.registry import ToolContext, ToolRegistry

config = configurator.BotConfig.get("hyper-bot")
logger = hyperogger.Logger()
logger.set_level(config.log_level)

# 缓冲条目是 pydantic repr（如 OneBotImage(source='...', ...)），多模态通道按此提取图片来源。
_REPR_IMAGE_RE = re.compile(r"(?:OneBot)?Image\(source='([^']+)'")
_REPR_TEXT_RE = re.compile(r"(?:OneBot)?Text\(text=(?:'((?:\\.|[^'])*)'|\"((?:\\.|[^\"])*)\")\)")

_semaphore: asyncio.Semaphore | None = None
_semaphore_limit = 0

# Google 官方文档给出的占位签名,用于历史消息兜底
# https://ai.google.dev/gemini-api/docs/thought-signatures
GEMINI_DUMMY_SIGNATURE = "context_engineering_is_the_way_to_go"

# 命中即视为 Google 的 OpenAI 兼容端点
_GOOGLE_HOST_MARKERS = (
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "googleapis.com",
    "gemini.googleapis.com",
)

_RAG_QUERY_LIMIT = 4000
_USER_PARTS_CACHE_LIMIT = 256


def clear_image_uri_cache() -> None:
    from modules.AgentRuntime.image_cache import clear_cache

    clear_cache()


def _atomic_write_text(path: str, text: str) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _sanitize_loaded_history(data: list[Any]) -> list[Any]:
    for message in data:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        raw = message.get("content")
        if isinstance(raw, str) and "<" in raw:
            cleaned, _, _ = _parse_embedded_tool_calls(raw)
            if cleaned != raw:
                logger.warning("已从历史 assistant 消息中清除 DSML/XML 伪工具调用文本")
                message["content"] = cleaned
    while (
        data
        and isinstance(data[0], dict)
        and data[0].get("role") != "system"
        and str(data[0].get("content", "")).startswith("# 角色")
    ):
        data.pop(0)
    return data


def read_history_file(path: str) -> list[Any] | None:
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (FileNotFoundError, IndexError, KeyError, json.JSONDecodeError):
        return None
    return _sanitize_loaded_history(data) if isinstance(data, list) else None


def read_tasks_file(path: str) -> list[str] | None:
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (FileNotFoundError, IndexError, KeyError, json.JSONDecodeError):
        return None
    return data if isinstance(data, list) else None


def _history_turn_count(history: list[Any]) -> int:
    count = 0
    in_turn = False
    for message in history:
        if not isinstance(message, dict) or message.get("role") == "system":
            continue
        if message.get("role") == "user":
            if in_turn:
                count += 1
            in_turn = True
    return count + int(in_turn)


def _write_core_files(
    history_path: str,
    tasks_path: str,
    history: list[Any],
    tasks: list[str],
    write_tasks: bool,
) -> None:
    history_text = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    _atomic_write_text(history_path, history_text)
    if write_tasks:
        tasks_text = json.dumps(tasks, ensure_ascii=False, indent=2)
        _atomic_write_text(tasks_path, tasks_text)
    meta_path = os.path.join(os.path.dirname(history_path) or ".", "meta.json")
    meta_text = json.dumps(
        {
            "turns": _history_turn_count(history),
            "messages": len(history),
            "updated_at": int(time.time()),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    _atomic_write_text(meta_path, meta_text)


def _clip_rag_query(text: str, limit: int = _RAG_QUERY_LIMIT) -> str:
    """Limit a RAG query while keeping both the beginning and latest content."""
    text = text.strip()
    if len(text) <= limit:
        return text
    head = limit // 2
    return text[:head] + "\n...\n" + text[-(limit - head - 5) :]


def _rag_text_from_value(value: Any) -> str:
    """从缓冲条目（pydantic repr 字符串）/ 压缩摘要中提取面向检索与时间线的文本。"""
    if isinstance(value, list):
        parts = [_rag_text_from_value(item) for item in value]
        return "\n".join(part for part in parts if part)
    if not isinstance(value, dict):
        return str(value).strip() if value is not None else ""

    if value.get("compressed") and isinstance(value.get("summary"), str):
        return value["summary"].strip()

    payload = value.get("payload")
    if payload is not value:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return payload.strip()
        return _rag_text_from_value(payload)
    return ""


def _build_rag_query(event: Any) -> str:
    """Build a semantic query from event content, excluding protocol metadata."""
    if event is None:
        return ""
    if isinstance(event, str):
        try:
            parsed = json.loads(event)
        except json.JSONDecodeError:
            return _clip_rag_query(event)
        return _clip_rag_query(_rag_text_from_value(parsed))
    return _clip_rag_query(_rag_text_from_value(event))


def _has_meaningful_memory_query(text: str) -> bool:
    message_texts = [single or double for single, double in _REPR_TEXT_RE.findall(text)]
    if message_texts:
        text = " ".join(message_texts)
    elif "Message(segments=" in text:
        return False
    text = re.sub(r"(?:OneBot)?Image\([^)]*\)|\[图片\]", "", text)
    return len(re.sub(r"[^\w\u4e00-\u9fff]+", "", text)) >= 2


@contextlib.asynccontextmanager
async def _llm_concurrency_guard() -> Any:
    global _semaphore, _semaphore_limit
    try:
        limit = int(config.others.get("agent_max_concurrency") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        yield
        return
    if _semaphore is None or _semaphore_limit != limit:
        _semaphore = asyncio.Semaphore(limit)
        _semaphore_limit = limit
    async with _semaphore:
        yield


def _load_profiles() -> dict[str, _AgentProfile]:
    return _runtime_load_profiles(ROLE_PROMPT)


def _save_profile_name_to_config(name: str) -> None:
    set_config_other("agent_profile", name)


async def timer(interval: int, ev: asyncio.Event) -> None:
    await asyncio.sleep(interval)
    ev.set()


async def sleep_or_stop(seconds: float, stop_ev: asyncio.Event) -> bool:
    """等待 seconds 秒,期间收到停止请求则立即返回 True(用于可被中止的重试等待)。"""
    try:
        await asyncio.wait_for(stop_ev.wait(), timeout=seconds)
    except TimeoutError:
        return False
    return True


class AgentCore:
    def __init__(
        self,
        bot_api: ClientAPI,
        api_manager: ApiProfileManager,
        system_prompt: str | None = None,
        name: str = "main",
        history_path: str = HISTORY_PATH,
        tasks_path: str = TASKS_PATH,
        memory_path: str = "./temps/agent_memory",
        notify_main: Any = None,
        sub_manager: Any = None,
        role: Literal["main", "sub", "system"] | None = None,
        session_key: SessionKey | None = None,
        session_manager: Any = None,
        shared_memory: Any = None,
        preloaded_history: list[Any] | None = None,
        preloaded_tasks: list[str] | None = None,
        preloaded_profile_summary_pending: bool | None = None,
    ) -> None:
        self.bot_api = bot_api
        self.api_manager = api_manager
        runtime = api_manager.snapshot()
        self._api_runtime: ApiRuntime = runtime
        self.name = name
        self.role: Literal["main", "sub", "system"] = role or ("main" if name == "main" else "sub")
        self._set_api_runtime_attrs(runtime)
        self.session_key = session_key
        self.session_manager = session_manager
        self._base_prompt = system_prompt
        self.tools: list[Any] = ToolRegistry.schema(role=self.role)
        self.system_prompt = self._build_system_prompt_for_role()
        self.history_path = history_path
        self.tasks_path = tasks_path
        self.memory_path = memory_path
        self.notify_main = notify_main
        self.sub_manager = sub_manager

        self.extra = {
            "extra_body": {
                # "google": {
                #     "thinking_config": {
                #         "include_thoughts": True
                #     }
                # }
            }
        }
        system_content = self.system_prompt.replace("[ulist]", str(config.owner))
        data: list[Any] = (
            list(preloaded_history) if preloaded_history is not None else read_history_file(self.history_path) or []
        )
        data = _sanitize_loaded_history(data)
        if not data or not isinstance(data[0], dict) or data[0].get("role") != "system":
            data.insert(0, {"role": "system", "content": system_content})
        else:
            data[0]["content"] = system_content
        self.history: list[Any] = data
        if preloaded_profile_summary_pending is not None:
            self._profile_summary_pending = preloaded_profile_summary_pending
        else:
            self._profile_summary_pending = (
                bool(config.others.get("agent_profile_switch_summary", True))
                and self.role == "main"
                and self.session_key is not None
                and self._has_substantive_history()
                and _history_needs_profile_summary(self.history_path)
            )
        self.chat_tasks = (
            list(preloaded_tasks) if preloaded_tasks is not None else (read_tasks_file(self.tasks_path) or [])
        )
        self._tasks_dirty = False
        # RAG 长期记忆(BGE 向量检索 + BM25 降级)
        from modules.AgentTools.memory_store import MemoryStore

        self.memory = shared_memory or MemoryStore(
            self.memory_path, limit=int(config.others.get("agent_memory_limit") or 500)
        )
        self.working = False
        self.pending_notices: list[AgentEvent] = []
        self.report_waiters: dict[str, asyncio.Future[Any]] = {}
        self._report_seq = 0
        self._wakeup_pending = False
        self._notice_count = 0
        self._tool_loop_active = False
        self._prompt_state: tuple[Any, ...] | None = None
        self._responses_tools_cache: list[dict[str, Any]] | None = None
        self._parsed_sources_cache: OrderedDict[int, tuple[str, list[tuple[Literal["text", "image"], str]] | None]] = (
            OrderedDict()
        )
        self._current_rag_context = ""
        self._pending_profile_switch: tuple[str, _AgentProfile, str] | None = None
        self._pending_summary: str | None = None
        self._auto_summary_task: asyncio.Task[None] | None = None
        self.last_used: float = 0.0
        self._evicting = False
        self._state_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self._processing_started: float | None = None  # 当前处理轮开始时刻(monotonic)
        self._stop_ev: asyncio.Event | None = None  # 置位后当前处理轮立即中止
        self._apply_api_runtime(runtime, refresh_prompt=False)
        self._prompt_state = self._current_prompt_state()
        self._responses_tools_cache = self._build_responses_tools()

    # -- runtime 接口(供工具经 ToolContext.runtime 调用) --

    async def summarize_history(self, content: str) -> str:
        """消息总结统一入口:工具回合中延后,外部调用取得处理权后应用。"""
        if self._tool_loop_active:
            self._pending_summary = content
            return "(总结已受理,当前工具回合结束后生效)"
        await self._acquire_processing_slot()
        try:
            return await self._apply_summary(content)
        finally:
            await self._release_processing_slot()

    async def _apply_summary(self, content: str) -> str:
        """实际替换历史;调用方必须确认当前没有未完成的 tool call。"""
        self.history = [
            {"role": "system", "content": self.system_prompt.replace("[ulist]", str(config.owner))},
            {"role": "user", "content": "SYSTEM -- 先前消息的全部总结 --"},
            {"role": "assistant", "content": content},
        ]
        logger.info("更新消息总结： \n" + content)
        await self.save()
        return "(无返回)"

    async def _finish_pending_summary(self) -> None:
        """在当前工具批次完成后应用待处理摘要。"""
        content = self._pending_summary
        self._pending_summary = None
        if content is not None:
            await self._apply_summary(content)

    async def clear_history(self, content: str) -> str:
        """兼容旧名;新调用请使用 summarize_history。"""
        return await self.summarize_history(content)

    def _apply_profile_prompt(self, profile: _AgentProfile) -> None:
        """把指定人设写入 system_prompt 与 history 的第一条 system 消息(不落盘)。"""
        self.system_prompt = _build_system_prompt(
            profile,
            api_mode=self.api_mode,
            web_search=self.web_search,
            native_multimodal=self.native_multimodal,
        )
        new_content = self.system_prompt.replace("[ulist]", str(config.owner))
        for i, m in enumerate(self.history):
            if isinstance(m, dict) and m.get("role") == "system":
                self.history[i]["content"] = new_content
                break
        else:
            self.history.insert(0, {"role": "system", "content": new_content})

    def _history_text_for_summary(self, messages: list[Any] | None = None) -> str:
        """把当前 history 压成可供 LLM 摘要的紧凑文本(跳过 system,截断长消息)。"""
        lines: list[str] = []
        for m in messages if messages is not None else self.history:
            if not isinstance(m, dict) or m.get("role") == "system":
                continue
            role = str(m.get("role"))
            content = str(m.get("content", ""))
            if role == "tool":
                content = f"工具结果: {content}"
            elif role == "assistant" and m.get("tool_calls"):
                names = [
                    str(tc.get("function", {}).get("name", "")) for tc in m.get("tool_calls") if isinstance(tc, dict)
                ]
                content = content or f"调用工具: {', '.join(names)}"
            content = re.sub(r"\s+", " ", content).strip()
            if content:
                lines.append(f"{role}: {content[:1200]}")
        return "\n".join(lines)

    def _has_substantive_history(self) -> bool:
        return any(
            isinstance(message, dict) and message.get("role") != "system" and str(message.get("content") or "").strip()
            for message in self.history
        )

    def _history_without_summary(self) -> tuple[list[dict[str, Any]], str]:
        """Return raw messages without the existing summary and the summary text."""
        markers = {
            PROFILE_SUMMARY_MARKER,
            "SYSTEM -- 先前消息的全部总结 --",
            "SYSTEM -- 先前消息的所有总结 --",
        }
        messages = [
            dict(message) for message in self.history if isinstance(message, dict) and message.get("role") != "system"
        ]
        if (
            len(messages) >= 2
            and messages[0].get("role") == "user"
            and str(messages[0].get("content") or "").strip() in markers
            and messages[1].get("role") == "assistant"
        ):
            existing = str(messages[1].get("content") or "").strip()
            return messages[2:], existing
        return messages, ""

    @staticmethod
    def _turns_from_messages(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        turns: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for message in messages:
            if message.get("role") == "user":
                if current:
                    turns.append(current)
                current = [message]
            elif current:
                current.append(message)
        if current:
            turns.append(current)
        return turns

    def _summary_message_text(self, message: dict[str, Any]) -> str:
        role = str(message.get("role") or "unknown")
        content = message.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        if role == "assistant" and message.get("tool_calls"):
            names = []
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict):
                    names.append(str(function.get("name") or "?"))
            if names:
                text = (text + "\n" if text else "") + "工具调用: " + ", ".join(names)
        elif role == "tool":
            text = f"工具 {message.get('name') or '?'} 返回: {text}"
        return f"{role}: {self._short_text(text, 4000)}"

    def _profile_summary_chunks(self, messages: list[dict[str, Any]]) -> list[str]:
        max_chars = max(2000, int(config.others.get("agent_profile_summary_chunk_chars") or 24000))
        chunks: list[str] = []
        current: list[str] = []
        current_chars = 0
        for message in messages:
            block = self._summary_message_text(message)
            if len(block) > max_chars:
                block = block[:max_chars]
            if current and current_chars + len(block) + 1 > max_chars:
                chunks.append("\n".join(current))
                current = []
                current_chars = 0
            current.append(block)
            current_chars += len(block) + 1
        if current:
            chunks.append("\n".join(current))
        return chunks

    async def _summary_completion(self, system_prompt: str, text: str, max_tokens: int) -> str:
        """Run one text-only summary request through the configured API mode."""
        if self.api_mode == "responses":
            async with _llm_concurrency_guard():
                response = await asyncio.wait_for(
                    self._oai.responses.create(
                        model=self.model,
                        input=cast(
                            Any,
                            [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": text},
                            ],
                        ),
                        max_output_tokens=max_tokens,
                    ),
                    timeout=90,
                )
            result = str(getattr(response, "output_text", "") or "").strip()
            if result:
                return result
            parts: list[str] = []
            for item in getattr(response, "output", []) or []:
                if getattr(item, "type", "") != "message":
                    continue
                for part in getattr(item, "content", []) or []:
                    part_text = getattr(part, "text", "")
                    if part_text:
                        parts.append(str(part_text))
            return "".join(parts).strip()

        async with _llm_concurrency_guard():
            response = await asyncio.wait_for(
                self._oai.chat.completions.create(
                    model=self.model,
                    messages=cast(
                        Any,
                        [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": text},
                        ],
                    ),
                    temperature=0.2,
                    max_tokens=max_tokens,
                    extra_body=self.extra,
                ),
                timeout=90,
            )
        return (response.choices[0].message.content or "").strip()

    async def _generate_profile_switch_summary(
        self,
        messages: list[dict[str, Any]],
        existing_summary: str,
    ) -> str:
        """Summarize a profile switch prefix in chunks, then merge the partials."""
        chunks = self._profile_summary_chunks(messages)
        if not chunks:
            return existing_summary or "（无历史内容）"
        max_tokens = max(500, int(config.others.get("agent_profile_summary_max_tokens") or 3000))
        try:
            semaphore = asyncio.Semaphore(3)

            async def summarize_chunk(index: int, chunk: str) -> str:
                async with semaphore:
                    return await self._summary_completion(
                        PROFILE_SUMMARY_SYSTEM,
                        f"这是第 {index}/{len(chunks)} 段记录:\n\n{chunk}",
                        min(1500, max_tokens),
                    )

            partials = [
                partial
                for partial in await asyncio.gather(
                    *(summarize_chunk(index, chunk) for index, chunk in enumerate(chunks, start=1))
                )
                if partial
            ]
            if len(partials) == 1 and not existing_summary:
                return partials[0]
            merge_parts: list[str] = []
            if existing_summary:
                merge_parts.append("## 已有状态\n" + existing_summary)
            merge_parts.extend(f"## 新增分段摘要 {index}\n{partial}" for index, partial in enumerate(partials, start=1))
            if not merge_parts:
                return "（无历史内容）"
            merged = await self._summary_completion(
                PROFILE_SUMMARY_MERGE_SYSTEM,
                "\n\n".join(merge_parts),
                max_tokens,
            )
            return merged or "（无历史内容）"
        except Exception:
            logger.warning("人设切换总结失败,降级为原文摘录: " + traceback.format_exc())
            return self._fallback_summary("\n\n".join(chunks))

    async def _prepare_profile_switch_history(self) -> bool:
        """Archive old profile context while retaining the most recent raw turns."""
        if self.role != "main":
            return False
        keep_turns = max(0, int(config.others.get("agent_profile_switch_keep_turns") or 6))
        messages, existing_summary = self._history_without_summary()
        turns = self._turns_from_messages(messages)
        if not turns:
            self._profile_summary_pending = False
            return False

        prefix_turns: list[list[dict[str, Any]]]
        tail_turns: list[list[dict[str, Any]]]
        if keep_turns > 0 and len(turns) > keep_turns:
            prefix_turns = turns[:-keep_turns]
            tail_turns = turns[-keep_turns:]
        elif keep_turns > 0:
            prefix_turns = []
            tail_turns = turns
        else:
            prefix_turns = turns
            tail_turns = []

        prefix_messages = [message for turn in prefix_turns for message in turn]
        if not prefix_messages:
            self._profile_summary_pending = False
            return False

        summary = await self._generate_profile_switch_summary(prefix_messages, existing_summary)
        new_history: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt.replace("[ulist]", str(config.owner))},
            {"role": "user", "content": PROFILE_SUMMARY_MARKER},
            {"role": "assistant", "content": summary},
        ]
        for turn in tail_turns:
            new_history.extend(dict(message) for message in turn)
        self.history = new_history
        self._profile_summary_pending = False
        return True

    async def _ensure_profile_context(self) -> None:
        """Lazily summarize history that predates the last global profile switch."""
        if not self._profile_summary_pending:
            return
        try:
            summarized = await self._prepare_profile_switch_history()
            if summarized:
                logger.info(f"{self.name} 已完成人设切换前的上下文归档")
            await self.save()
        except Exception:
            logger.error("人设切换上下文归档失败: " + traceback.format_exc())
        finally:
            self._profile_summary_pending = False

    def _fallback_summary(self, text: str) -> str:
        lines = text.splitlines()
        tail = lines[-120:]
        return "上下文自动总结不可用,降级为原文摘录:\n" + "\n".join(line[:500] for line in tail)

    async def _generate_history_summary(
        self,
        messages: list[Any] | None = None,
        existing_summary: str = "",
    ) -> str:
        """让 LLM 自动压缩当前历史;失败时降级为原文摘录。"""
        text = self._history_text_for_summary(messages)
        if not text.strip():
            return "（当前无对话历史）"
        if existing_summary:
            text = f"已有摘要:\n{existing_summary}\n\n新增记录:\n{text}"
        try:
            summary = await self._summary_completion(
                (
                    "你是对话上下文压缩器。请把下面的QQ机器人聊天历史压缩为一段简洁中文摘要，"
                    "保留关键话题、事件、人物关系、未完成任务与需要跟进的事项。"
                    "不要寒暄，直接输出摘要。"
                ),
                text[-int(config.others.get("agent_summary_input_chars") or 60000) :],
                2000,
            )
            if summary:
                return summary
        except Exception:
            logger.warning("上下文自动总结失败,降级为原文摘录: " + traceback.format_exc())
        return self._fallback_summary(text)

    async def summarize_current_context(self) -> str:
        """命令入口:等待全局 Core 空闲,让 LLM 总结当前上下文并替换历史。"""
        await self._acquire_processing_slot()
        try:
            summary = await self._generate_history_summary()
            await self._apply_summary(summary)
            return "上下文已由 LLM 自动总结"
        finally:
            await self._release_processing_slot()

    def _history_chars(self) -> int:
        return sum(len(str(m.get("content", ""))) for m in self.history if isinstance(m, dict))

    def _maybe_schedule_auto_summary(self) -> None:
        """历史超过阈值时调度一次自动总结。

        只在锁外做检查与调度;总结任务内部通过 _acquire_processing_slot 抢锁,
        与事件处理天然串行。重复调用由 _auto_summary_task 去重。
        """
        max_chars = int(config.others.get("agent_max_history_chars") or 60000)
        if max_chars <= 0 or self._history_chars() < max_chars:
            return
        task = self._auto_summary_task
        if task is not None and not task.done():
            return
        self._auto_summary_task = asyncio.create_task(self._run_auto_summary())

    async def _run_auto_summary(self) -> None:
        logger.info("历史超过阈值，自动总结上下文")
        try:
            await self._acquire_processing_slot()
            try:
                await self._summarize_auto_context()
            finally:
                await self._release_processing_slot()
        except Exception:
            logger.error("自动总结失败: " + traceback.format_exc())

    async def _summarize_auto_context(self) -> None:
        """Archive an old prefix while keeping the latest raw turns intact."""
        keep_turns = max(1, int(config.others.get("agent_auto_summary_keep_turns") or 6))
        messages, existing_summary = self._history_without_summary()
        turns = self._turns_from_messages(messages)
        if len(turns) <= keep_turns:
            logger.info("自动总结未归档：可保留的原文轮次不足")
            return
        prefix_messages = [message for turn in turns[:-keep_turns] for message in turn]
        tail_turns = turns[-keep_turns:]
        summary = await self._generate_history_summary(prefix_messages, existing_summary)
        new_history: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt.replace("[ulist]", str(config.owner))},
            {"role": "user", "content": "SYSTEM -- 先前消息的全部总结 --"},
            {"role": "assistant", "content": summary},
        ]
        for turn in tail_turns:
            new_history.extend(dict(message) for message in turn)
        self.history = new_history
        logger.info(f"自动总结已归档较早上下文，保留最近 {keep_turns} 轮原文")
        await self.save()

    async def _finish_profile_switch(self, name: str, profile: _AgentProfile, summary: str) -> str:
        """先写入自动总结,再应用新人设提示词;调用时已处于安全的历史边界。"""
        await self._apply_summary(summary)
        self._apply_profile_prompt(profile)
        await self.save()
        config.others["agent_profile"] = name  # 同步内存,使 _current_profile_name() 立即反映新值
        await asyncio.to_thread(_save_profile_name_to_config, name)
        logger.info(f"人设已切换为「{name}」(切换前上下文已自动总结)")
        return f"已切换到人设「{name}」,切换前的上下文已自动总结"

    async def _finish_pending_profile_switch(self) -> None:
        """工具循环结束后应用延后的切换,确保 function_call 配对已经完整。"""
        pending = self._pending_profile_switch
        self._pending_profile_switch = None
        if pending is None:
            return
        name, profile, summary = pending
        try:
            await self._finish_profile_switch(name, profile, summary)
        except Exception:
            logger.error(traceback.format_exc())

    async def switch_profile(self, name: str, *, defer: bool | None = None) -> str:
        """人设切换统一入口；System Context 执行全局切换，Main 仅保留兼容路径。"""
        if self.role == "system":
            if self.session_manager is None:
                return "上下文管理器不可用"
            return await self.session_manager.apply_global_profile(name)
        profiles = _load_profiles()
        profile = profiles.get(name)
        if profile is None:
            return f"人设「{name}」不存在,可用: {', '.join(profiles.keys()) or '(无)'}"
        if defer is None:
            defer = self._tool_loop_active
        if defer:
            summary = await self._generate_history_summary()
            self._pending_profile_switch = (name, profile, summary)
            return f"人设「{name}」切换已受理,当前工具回合结束后生效(切换前的上下文会自动总结)"
        await self._acquire_processing_slot()
        try:
            summary = await self._generate_history_summary()
            return await self._finish_profile_switch(name, profile, summary)
        finally:
            await self._release_processing_slot()

    async def reset_history(self) -> str:
        """清空上下文,仅保留 system 提示词。"""
        await self._acquire_processing_slot()
        try:
            self.history = [
                {"role": "system", "content": self.system_prompt.replace("[ulist]", str(config.owner))},
            ]
            await self.save()
            return "上下文已清空"
        finally:
            await self._release_processing_slot()

    def context_info(self) -> str:
        """上下文状态概览:历史条数/字符数、任务列表。"""
        n = len(self.history)
        chars = sum(len(str(m.get("content", ""))) for m in self.history if isinstance(m, dict))
        tasks = self.chat_tasks
        head = f"上下文状态:共 {n} 条消息(约 {chars} 字符)"
        if tasks:
            head += "\n任务列表: " + "; ".join(f"[{i}]{t}" for i, t in enumerate(tasks))
        else:
            head += "\n任务列表: (空)"
        head += f"\n长期记忆: {self.memory.count()} 条{' (向量)' if self.memory.is_ready() else ' (BM25 降级)'}"
        return head

    # -- RAG 长期记忆(向量检索;embedding 为阻塞调用,统一走线程池) --

    async def mem_add(self, content: str) -> str:
        """添加一条长期记忆,返回条目 id。"""
        try:
            mem_id = await asyncio.to_thread(self.memory.add, content)
        except ValueError as e:
            return repr(e)
        return f"已记住 #{mem_id}"

    async def mem_query(self, content: str, top_k: int = 5) -> str:
        """混合检索相关记忆,返回 #id: text (score) 列表。"""
        try:
            rs = await asyncio.to_thread(self.memory.query_entries, content, top_k)
        except Exception as e:
            return f"检索失败: {repr(e)}"
        if not rs:
            return "没有相关记忆"
        return "\n".join(f"#{int(entry['id'])}: {entry['text']} ({score:.3f})" for entry, score in rs)

    async def mem_list(self, limit: int = 20) -> str:
        """列出最近的记忆条目。"""
        items = await asyncio.to_thread(self.memory.list_all, limit)
        if not items:
            return "(记忆为空)"
        return "\n".join(f"#{e['id']}: {e['text']}" for e in items)

    async def mem_delete(self, mem_id: int) -> str:
        """删除指定 id 的记忆。"""
        ok = await asyncio.to_thread(self.memory.delete, mem_id)
        return f"已删除记忆 #{mem_id}" if ok else f"记忆 #{mem_id} 不存在"

    def mem_retrieve(self, query_text: str, top_k: int = 3) -> str:
        """同步检索相关记忆并格式化为注入段(供自动注入调用,阻塞)。"""
        query = _clip_rag_query(query_text)
        if not query:
            return ""
        try:
            rs = self.memory.query_entries(query, top_k)
        except Exception:
            return ""
        if not rs:
            return ""
        lines = []
        for entry, _score in rs:
            ts = int(entry.get("ts", 0))
            stamp = time.strftime("%Y-%m-%d", time.localtime(ts)) if ts > 0 else "未知时间"
            lines.append(f"- [{stamp}] {entry['text']}")
        return "# 相关记忆\n" + "\n".join(lines)

    async def task_add(self, content: str) -> str:
        self.chat_tasks.append(content)
        self._tasks_dirty = True
        return f"index={len(self.chat_tasks) - 1}"

    async def task_remove(self, index: int) -> str:
        self.chat_tasks.pop(index)
        self._tasks_dirty = True
        return str(self.chat_tasks)

    async def task_list(self) -> str:
        return str(self.chat_tasks)

    # -- Main/System 上下文管理 --

    def history_turns(self) -> list[list[dict[str, Any]]]:
        """按 user 消息切分历史轮次；system 消息不计入轮次。"""
        turns: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for raw in self.history:
            if not isinstance(raw, dict) or raw.get("role") == "system":
                continue
            message = cast(dict[str, Any], raw)
            if message.get("role") == "user":
                if current:
                    turns.append(current)
                current = [message]
            elif current:
                current.append(message)
        if current:
            turns.append(current)
        return turns

    @staticmethod
    def history_turn_count(history: list[Any]) -> int:
        count = 0
        in_turn = False
        for raw in history:
            if not isinstance(raw, dict) or raw.get("role") == "system":
                continue
            if raw.get("role") == "user":
                if in_turn:
                    count += 1
                in_turn = True
        return count + int(in_turn)

    def turn_count(self) -> int:
        return self.history_turn_count(self.history)

    async def context_list(self) -> str:
        if self.session_manager is None:
            return "上下文管理器不可用"
        return await self.session_manager.list_contexts()

    async def context_status(self, target: str) -> str:
        if self.session_manager is None:
            return "上下文管理器不可用"
        return await self.session_manager.context_status(target)

    async def context_read(
        self, target: str, count: int = 5, anchor: int | None = None, direction: str = "backward"
    ) -> str:
        if self.session_manager is None:
            return "上下文管理器不可用"
        return await self.session_manager.read_context(target, count, anchor, direction)

    async def context_send(
        self, target: str, content: str, kind: str = "message", request_id: str | None = None
    ) -> str:
        if self.session_manager is None or self.session_key is None:
            return "当前 Core 不支持上下文通信"
        return await self.session_manager.send_context(self.session_key, target, content, kind, request_id)

    async def context_replace_summary(self, target: str, content: str, through_turn: int) -> str:
        if self.session_manager is None or self.role != "system":
            return "只有 System Context 可以替换上下文摘要"
        return await self.session_manager.replace_summary(target, content, through_turn)

    async def sys_ack(self, request_id: str, content: str) -> str:
        """System Context 专用:按 request_id 把系统请求处理结果回调给发起人(去重,仅一次)。"""
        if self.session_manager is None:
            return "上下文管理器不可用"
        return await self.session_manager.ack_sys_request(request_id, content)

    # -- 模块调用(run_module / list_modules / get_module_source) --

    @staticmethod
    def _find_module(name: str) -> type[ModuleClass.Module[Any]] | None:
        """按 module_name 优先、类名次之查找注册模块(忽略大小写)。

        注意:多个模块的类名都是 `Module`,必须优先按 module_name 匹配,
        否则类名匹配会命中错误模块。
        """
        name = name.strip().lower()
        if not name:
            return None
        by_name: list[type[ModuleClass.Module[Any]]] = []
        by_class: list[type[ModuleClass.Module[Any]]] = []
        for ih in ModuleClass.register_modules:
            cls = ih.module
            info_name = ""
            with contextlib.suppress(Exception):
                info_name = cls.info().module_name
            if info_name.lower() == name:
                by_name.append(cls)
            elif cls.__name__.lower() == name:
                by_class.append(cls)
        return (by_name or by_class or [None])[0]

    async def list_modules(self) -> str:
        """模块目录:名称 + 简介 + 触发方式(helps 截断)。"""
        lines: list[str] = []
        seen: set[str] = set()
        for ih in ModuleClass.register_modules:
            cls = ih.module
            try:
                info = cls.info()
                name, desc, helps = info.module_name, info.desc, info.helps
            except Exception:
                name, desc, helps = getattr(cls, "__name__", ""), "", ""
            key = str(name)
            if not key or key in seen:
                continue  # 类名可能都是 Module,必须按 module_name 去重
            seen.add(key)
            lines.append(f"- {name}: {desc or '(无简介)'}")
            if helps:
                lines.append(f"  触发: {helps[:200]}")
        return "可调用模块:\n" + "\n".join(lines) if lines else "(无可用模块)"

    async def run_module(self, ctx: ToolContext, module: str, command: str) -> str:
        """以合成事件驱动模块 handle();发送被捕获为段 JSON 返回;无输出时引导修正。"""
        deny = config.others.get("agent_module_deny") or []
        if module.strip().lower() in {str(d).lower() for d in deny}:
            return f"模块「{module}」已被禁用"
        cls = self._find_module(module)
        if cls is None:
            return f"模块「{module}」不存在。\n{await self.list_modules()}"
        if cls.__name__ in deny:
            return f"模块「{cls.__name__}」已被禁用"
        # 官方构建器构造 OneBot 事件 JSON → 适配器 translate_event 得到 v2 事件
        now = int(time.time())
        builder = OneBotEventBuilder().init(
            time=now,
            self_id=ctx.self_id or 0,
            user_id=ctx.principal_id or 0,
            group_id=cast(int, ctx.scene_id if ctx.ev_type == "group" else None),
        )
        msg_json = OneBotJsonMessageBuilder().text(command).build()
        if ctx.ev_type == "group":
            builder.as_group_message(message=msg_json, message_id="0")
            builder.group_sender(
                nickname="Agent", sex="unknown", age=0, card="", area="", level="", role="member", title=""
            )
        else:
            builder.as_private_message(message=msg_json, message_id="0")
            builder.private_sender(nickname="Agent", sex="unknown", age=0)
        # 被驱动模块按 v2 契约取 scene_type/scene_id/message:必须走适配器的事件翻译
        event = _decode_event(builder.build())
        if event is None:
            return f"模块「{module}」事件构造失败,无法把命令合成为消息事件"
        cap = _CaptureActions(self.bot_api)
        try:
            await cast(Any, cls)(cap, event).handle()
        except Exception as e:
            logger.warning(traceback.format_exc())
            out = json.dumps(cap.captured, ensure_ascii=False) if cap.captured else ""
            return f"模块「{module}」执行出错: {repr(e)}\n" + (f"已捕获输出: {out}" if out else "")
        if cap.captured:
            body = "\n".join(json.dumps(c, ensure_ascii=False) for c in cap.captured)
            return f"已调用模块「{module}」执行: {command}\n模块输出:\n{body}"
        helps = ""
        with contextlib.suppress(Exception):
            helps = cls.info().helps[:200]
        return (
            f"模块「{module}」执行完毕但无输出,可能触发方式/命令格式不对。\n"
            f"帮助: {helps or '(无帮助文本)'}\n"
            f"可调用 get_module_source 查看源码了解触发逻辑。"
        )

    async def get_module_source(self, module: str) -> str:
        """返回模块类完整源码,供模型理解触发方式。"""
        cls = self._find_module(module)
        if cls is None:
            return f"模块「{module}」不存在。\n{await self.list_modules()}"
        try:
            src = inspect.getsource(cls)
        except (OSError, TypeError):
            return f"无法获取模块「{module}」源码"
        return f"模块「{module}」源码:\n{src}"

    async def resolve_forward(self, forward_id: str) -> str:
        """解析合并转发消息:每条 node 的昵称 + 内容段 JSON（经 OneBot get_forward_msg）。"""
        try:
            result = await self.bot_api.raw("get_forward_msg", {"id": forward_id})
        except Exception as e:
            return f"解析转发失败: {repr(e)}"
        data: Any = result.data if hasattr(result, "data") else result
        nodes: Any = data.get("message", []) if isinstance(data, dict) else data
        lines: list[str] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            node_data = node.get("data") if isinstance(node.get("data"), dict) else node
            content: Any = node_data.get("content")
            lines.append(
                f"{node_data.get('nickname')}({node_data.get('user_id')}): {json.dumps(content, ensure_ascii=False)}"
            )
        if not lines:
            return "转发消息为空或无法解析"
        return f"转发消息 ({len(lines)} 条):\n" + "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))

    # -- SubAgent 管理(仅主 Agent core 可用;SubAgent 调用返回错误) --

    async def sub_create(
        self, name: str, prompt: str, scene_id: int, scene_type: str, perm_group: PermGroup = "member"
    ) -> str:
        if self.sub_manager is None:
            return "调用不合法：SubAgent 不能创建 SubAgent"
        return await self.sub_manager.create(
            name,
            prompt,
            scene_type,
            scene_id,
            perm_group,
            self.session_key,
        )

    async def sub_destroy(self, sub_id: int) -> str:
        if self.sub_manager is None:
            return "调用不合法：SubAgent 管理不可用"
        return await self.sub_manager.destroy(sub_id)

    async def sub_list(self) -> str:
        if self.sub_manager is None:
            return "调用不合法：SubAgent 管理不可用"
        return self.sub_manager.list()

    async def sub_status(self, sub_id: int) -> str:
        if self.sub_manager is None:
            return "调用不合法：SubAgent 管理不可用"
        return self.sub_manager.status(sub_id)

    async def sub_feed(self, sub_id: int, content: str, perm_group: PermGroup = "member") -> str:
        if self.sub_manager is None:
            return "调用不合法：SubAgent 管理不可用"
        return await self.sub_manager.feed(sub_id, content, perm_group)

    async def report(self, content: str, need_response: bool = False) -> str:
        """SubAgent → 主 Agent 通讯:报告状态/结果/求助,注入主 Agent history。

        need_response=True 时暂停本 SubAgent 工作,等待主 Agent 用 sub_reply(report_id) 回复;
        每个 report 有唯一 report_id(主 Agent 在 subagent_status 事件中可见)。
        """
        if self.notify_main is None:
            return "调用不合法：仅 SubAgent 可向主 Agent 报告"
        self._report_seq += 1
        report_id = f"r{int(time.time())}_{self._report_seq}"
        self.notify_main(
            {
                "action": "report",
                "report_id": report_id,
                "source": self.name,
                "content": content,
                "need_response": need_response,
            }
        )
        if not need_response:
            return f"已向主 Agent 报告(#{report_id})"
        if self.report_waiters:
            return (
                f"已有等待主 Agent 回复的 report(#{next(iter(self.report_waiters))}),"
                "同一时间只能有一个待回复报告;请等待回复或使用 need_response=False"
            )
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self.report_waiters[report_id] = fut
        try:
            reply = await asyncio.wait_for(fut, timeout=REPORT_TIMEOUT)
        except TimeoutError:
            return f"主 Agent 未在 {REPORT_TIMEOUT}s 内回复(#{report_id})"
        finally:
            self.report_waiters.pop(report_id, None)
        return f"主 Agent 回复(#{report_id}): {reply}"

    async def sub_reply(self, report_id: str, content: str) -> str:
        """主 Agent 回复 SubAgent 的 report:向等待中的 SubAgent 投递回复内容。"""
        if self.sub_manager is None:
            return "调用不合法：SubAgent 管理不可用"
        for sub in self.sub_manager.subagents.values():
            fut = sub.core.report_waiters.get(report_id)
            if fut is not None and not fut.done():
                fut.set_result(content)
                return f"已回复 SubAgent「{sub.name}」的 report #{report_id}"
        return f"未找到待回复的 report #{report_id}(可能已超时或不存在)"

    # -- 通知注入(即时通道) --

    def inject_notice(self, ev: AgentEvent) -> None:
        """把一条事件(如 SubAgent 状态变化)即时写入 history。

        工具循环进行中(末尾是 assistant(tool_calls),或当前 action 批次的
        function_call 还没全部补上 tool output)时暂挂起:直接插入 user 会破坏
        function_call ↔ function_call_output 配对导致 API 400;由 _event_handler
        在配对完成后 flush。
        """
        msg = {
            "role": "user",
            "content": json.dumps({"event": ev.to_dict(), "system_message": "SubAgent 状态通知"}, ensure_ascii=False),
        }
        if self.working or self._tool_loop_active or (self.history and self.history[-1].get("tool_calls")):
            # 请求处理中不能插入 user:下一轮请求可能正在构造 history,统一延后。
            self.pending_notices.append(ev)
        else:
            self.history.append(msg)
        self._notice_count += 1
        if not self._wakeup_pending:
            self._wakeup_pending = True
            asyncio.create_task(self._wakeup())

    async def _wakeup(self) -> None:
        """通知触发的自主处理:基于现有 history(通知已在其中)请求 LLM,不追加新事件。"""
        seen = self._notice_count
        try:
            scene_type: Literal["group", "private", "system"] = "system"
            scene_id = 0
            if self.session_key is not None:
                scene_type = self.session_key.scene_type
                scene_id = self.session_key.scene_id
            await self.event_handler(
                event=None,
                ev_type=scene_type,
                scene_id=scene_id,
                perm_group="bot_owner" if self.role == "system" else "member",
                principal_id=None,
            )
        except Exception:
            logger.error(traceback.format_exc())
        finally:
            self._wakeup_pending = False
            if self._notice_count > seen:
                self._wakeup_pending = True
                asyncio.create_task(self._wakeup())

    def _flush_notices(self) -> None:
        """把暂挂的通知写入 history(配对完成后调用,如工具循环间隙或处理开始前)。"""
        if not self.pending_notices:
            return
        for ev in self.pending_notices:
            data = {"event": ev.to_dict(), "system_message": "SubAgent 状态通知"}
            self.history.append({"role": "user", "content": json.dumps(data, ensure_ascii=False)})
        self.pending_notices.clear()

    # -- 历史与持久化 --

    def _is_google_endpoint(self) -> bool:
        """检测 self._oai.base_url 是否指向 Google OpenAI 兼容端点。"""
        cached = getattr(self, "_google_endpoint_cache", None)
        if cached is not None:
            return cached

        result = False
        try:
            raw = getattr(self._oai, "base_url", None)
            if raw:
                url = str(raw)
                host = (urlparse(url).hostname or url).lower()
                result = any(m in host for m in _GOOGLE_HOST_MARKERS)

                if not result:
                    model = str(getattr(self, "model", None) or getattr(self, "_model", "")).lower()
                    result = model.startswith("gemini") or "gemini-" in model
        except Exception:
            result = False

        self._google_endpoint_cache = result
        if result:
            logger.info("检测到 Google 兼容端点,已启用 thought_signature 自动注入")
        return result

    @staticmethod
    def _to_plain_dict(obj: Any) -> dict[str, Any]:
        """将 Pydantic 模型（ChatCompletionMessage / ToolCall）安全转换为 dict，
        并完整保留 model_extra 中的 extra_content（真签名所在地）。"""
        if isinstance(obj, dict):
            return obj
        if hasattr(obj, "model_dump"):
            data = obj.model_dump(exclude_none=True)
            # 抢救 Pydantic v2 存放在 model_extra 中的 extra_content
            extra = getattr(obj, "model_extra", None) or {}
            if "extra_content" in extra and "extra_content" not in data:
                data["extra_content"] = extra["extra_content"]
            return data
        return dict(obj)

    def _patch_google_signatures(self) -> int:
        """遍历 self.history，把所有 assistant tool_calls 转为 dict 并注入 thought_signature。
        返回本次补齐签名的 tool_call 数量。"""
        if not self._is_google_endpoint():
            return 0

        patched_count = 0
        for idx, msg in enumerate(self.history):
            # 1. 若 message 本身是 Pydantic 对象，原地转为 dict
            if not isinstance(msg, dict):
                try:
                    msg = self._to_plain_dict(msg)
                    self.history[idx] = msg
                except Exception:
                    continue

            if msg.get("role") != "assistant":
                continue

            raw_calls = msg.get("tool_calls") or []
            if not isinstance(raw_calls, list) or not raw_calls:
                continue

            new_calls: list[Any] = []
            first_sig = None

            for call in raw_calls:
                # 2. 关键：将 ChatCompletionMessageToolCall 对象转为普通 dict
                call_dict = self._to_plain_dict(call)

                raw_extra = call_dict.get("extra_content")
                extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
                call_dict["extra_content"] = extra

                raw_google = extra.get("google")
                google: dict[str, Any] = raw_google if isinstance(raw_google, dict) else {}
                extra["google"] = google

                # 3. 已有真签名则保留；否则写入官方跳过校验签名
                if not google.get("thought_signature"):
                    google["thought_signature"] = GEMINI_DUMMY_SIGNATURE
                    patched_count += 1

                if not first_sig:
                    first_sig = google["thought_signature"]

                new_calls.append(call_dict)

            # 原地写回转换后的 dict 列表
            msg["tool_calls"] = new_calls

            # 4. 双保险：同时在 assistant message 顶层挂载 extra_content
            if first_sig:
                raw_msg_extra = msg.get("extra_content")
                msg_extra: dict[str, Any] = raw_msg_extra if isinstance(raw_msg_extra, dict) else {}
                msg["extra_content"] = msg_extra
                raw_msg_google = msg_extra.get("google")
                msg_google: dict[str, Any] = raw_msg_google if isinstance(raw_msg_google, dict) else {}
                msg_extra["google"] = msg_google
                if not msg_google.get("thought_signature"):
                    msg_google["thought_signature"] = first_sig

        if patched_count > 0:
            logger.info(f"已为 {patched_count} 个历史 tool_call 补齐 thought_signature")
        return patched_count

    async def _history_fix(self) -> None:
        """修复悬空的 tool_calls 历史，并自动为 Google 端点补齐 thought_signature。"""
        logger.warning("尝试修复历史记录")

        # 第一步：先把所有 Pydantic 对象规范化为 dict 并补齐 Google 签名
        self._patch_google_signatures()

        pending_ids: set[str] = set()
        pending_indexes: dict[str, int] = {}
        first_invalid = len(self.history)

        for i, message in enumerate(self.history):
            if not isinstance(message, dict):
                first_invalid = min(first_invalid, i)
                continue
            if message.get("role") == "assistant":
                calls = message.get("tool_calls") or []
                if isinstance(calls, list):
                    for call in calls:
                        if isinstance(call, dict) and call.get("id"):
                            call_id = str(call["id"])
                            pending_ids.add(call_id)
                            pending_indexes[call_id] = i
            elif message.get("role") == "tool":
                call_id = str(message.get("tool_call_id") or "")
                if not call_id or call_id not in pending_ids:
                    call_start = pending_indexes.get(call_id)
                    if call_start is None:
                        call_start = next(
                            (
                                j
                                for j in range(i - 1, -1, -1)
                                if isinstance(self.history[j], dict)
                                and self.history[j].get("role") == "assistant"
                                and self.history[j].get("tool_calls")
                            ),
                            i,
                        )
                    first_invalid = min(first_invalid, call_start)
                else:
                    pending_ids.discard(call_id)
                    pending_indexes.pop(call_id, None)

        if first_invalid < len(self.history):
            del self.history[first_invalid:]
            return
        if pending_ids:
            first_pending = min(pending_indexes.values())
            del self.history[first_pending:]

    async def save(self) -> None:
        if not hasattr(self, "_save_lock"):
            self._save_lock = asyncio.Lock()
        async with self._save_lock:
            write_tasks = self._tasks_dirty
            history_snapshot = list(self.history)
            tasks_snapshot = list(self.chat_tasks)
            await asyncio.to_thread(
                _write_core_files,
                self.history_path,
                self.tasks_path,
                history_snapshot,
                tasks_snapshot,
                write_tasks,
            )
        if write_tasks:
            self._tasks_dirty = False

    # -- 工具状态刷新(禁用/启用后,主/子核心的 schema 与 system prompt 保持一致) --

    def _set_api_runtime_attrs(self, runtime: ApiRuntime) -> None:
        profile = runtime.profile
        self._api_runtime = runtime
        self._api_fingerprint = runtime.fingerprint
        self._oai = runtime.client
        self.model = profile.model
        self.api_mode = profile.api_mode
        self.reasoning_effort = profile.reasoning_effort
        self.web_search = self.role != "system" and profile.web_search
        self.native_multimodal = self.role != "system" and profile.native_multimodal
        self._google_endpoint_cache: bool | None = None

    def _apply_api_runtime(self, runtime: ApiRuntime, *, refresh_prompt: bool = True) -> None:
        changed = runtime.fingerprint != getattr(self, "_api_fingerprint", None)
        self._set_api_runtime_attrs(runtime)
        if changed and refresh_prompt and hasattr(self, "history"):
            self._refresh_tools()

    def _sync_api_runtime(self) -> None:
        self._apply_api_runtime(self.api_manager.snapshot())

    def _build_system_prompt_for_role(self) -> str:
        """按角色重建 Main、SubAgent 或 System Context 提示词。"""
        if self.role == "main":
            base = _build_system_prompt(
                api_mode=self.api_mode,
                web_search=self.web_search,
                native_multimodal=self.native_multimodal,
            )
            if self.session_key is not None:
                base += f"\n\n# 当前上下文\n\n- 当前上下文标识：`{self.session_key.value}`。"
            return base
        if self.role == "system":
            return (
                SYSTEM_CONTEXT_PROMPT.replace("{output}", OUTPUT_RULE)
                .replace("{tools}", _build_tools_section(role="system"))
                .replace("{content}", CONTENT_RULE)
            )
        base = self._base_prompt or ""
        tools = _build_tools_section(role="sub")
        if "{tools}" in base:
            return base.replace("{output}", OUTPUT_RULE).replace("{tools}", tools) + "\n\n" + CONTENT_RULE
        return (
            base
            + "\n\n# 可用工具\n\n"
            + tools
            + "\n\n"
            + OUTPUT_RULE
            + "\n\n"
            + SUBAGENT_RULE
            + "\n\n"
            + CONTENT_RULE
            + _web_search_note(self.api_mode, self.web_search)
        )

    def _current_prompt_state(self) -> tuple[Any, ...]:
        profile_name = ""
        profile_value: tuple[str, bool] | None = None
        if self.role == "main":
            profile_name = _current_profile_name()
            profile = _load_profiles().get(profile_name) or _AgentProfile(ROLE_PROMPT)
            profile_value = (profile.prompt, profile.inject_master)
        return (
            self.role,
            self._api_fingerprint,
            profile_name,
            profile_value,
            ToolRegistry._version,
            self.session_key.value if self.session_key is not None else None,
            hash(self._base_prompt),
        )

    def _refresh_tools(self) -> None:
        """仅当影响提示词的状态变化时重建 tools 与 system prompt。"""
        state = self._current_prompt_state()
        if state == self._prompt_state:
            return
        self.tools = ToolRegistry.schema(role=self.role)
        self._responses_tools_cache = self._build_responses_tools()
        self.system_prompt = self._build_system_prompt_for_role()
        new_content = self.system_prompt.replace("[ulist]", str(config.owner))
        for i, m in enumerate(self.history):
            if isinstance(m, dict) and m.get("role") == "system":
                self.history[i]["content"] = new_content
                break
        else:
            self.history.insert(0, {"role": "system", "content": new_content})
        self._prompt_state = state

    # -- 事件处理 --

    async def _acquire_processing_slot(self) -> None:
        """等待并原子取得全局 history 处理权;锁只保护状态切换。"""
        while True:
            await self._idle_event.wait()
            async with self._state_lock:
                if not self.working:
                    self.working = True
                    self._idle_event.clear()
                    return

    async def _release_processing_slot(self) -> None:
        async with self._state_lock:
            self.working = False
            self._idle_event.set()

    def processing_elapsed(self) -> float | None:
        """当前处理轮已进行的秒数;空闲时为 None。"""
        started = self._processing_started
        return None if started is None else time.monotonic() - started

    def request_stop(self) -> bool:
        """请求立即中止当前处理轮;没有处理在进行时返回 False。"""
        stop_ev = self._stop_ev
        if stop_ev is None or self._processing_started is None:
            return False
        stop_ev.set()
        return True

    async def aclose(self) -> None:
        """Shared API clients are owned by ApiProfileManager, not individual cores."""
        return

    async def _notify_execution_error(
        self,
        ev_type: EvType,
        scene_id: int,
        error: Exception,
    ) -> None:
        """把最终无法恢复的异常发送到当前会话或全部 owner。"""
        if ev_type == "system":
            message = f"System Context 处理失败：{type(error).__name__}: {error}"
            if self.session_manager is not None:
                await self.session_manager.notify_owners(message)
                return
            try:
                owners = list(dict.fromkeys(int(uid) for uid in config.owner if str(uid).strip()))
                for owner_id in owners:
                    await self.bot_api.user(str(owner_id)).send(message)
            except Exception:
                logger.error("发送 System Context owner 通知失败：\n" + traceback.format_exc())
            return
        if ev_type not in ("group", "private"):
            return
        message = f"Agent Mod 不能解决的异常：{error}"
        try:
            if ev_type == "group":
                await self.bot_api.group(str(scene_id)).send(message)
            else:
                await self.bot_api.user(str(scene_id)).send(message)
        except Exception:
            logger.error("发送 Agent 异常通知失败：\n" + traceback.format_exc())

    async def _wait_until_idle(self) -> None:
        """等待当前全局 history 请求结束;不持锁等待。"""
        while True:
            await self._idle_event.wait()
            async with self._state_lock:
                if not self.working:
                    return

    async def event_handler(
        self,
        event: Any,
        ev_type: EvType,
        scene_id: int,
        perm_group: PermGroup = "member",
        principal_id: int | None = None,
        self_id: int | None = None,
        tool_choice: str = "auto",
    ) -> None:
        await self._acquire_processing_slot()
        try:
            try:
                await self._event_handler_with_slot(
                    event=event,
                    ev_type=ev_type,
                    scene_id=scene_id,
                    perm_group=perm_group,
                    principal_id=principal_id,
                    self_id=self_id,
                    tool_choice=tool_choice,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error("Agent Core 最终处理异常：\n" + traceback.format_exc())
                await self._notify_execution_error(ev_type, scene_id, error)
        finally:
            await self._release_processing_slot()

    async def _event_handler_with_slot(
        self,
        event: Any,
        ev_type: EvType,
        scene_id: int,
        perm_group: PermGroup = "member",
        principal_id: int | None = None,
        self_id: int | None = None,
        tool_choice: str = "auto",
    ) -> None:
        query_text = "" if event is None else _build_rag_query(event)
        rag_context = ""
        if query_text.strip() and self.memory.count() > 0 and _has_meaningful_memory_query(query_text):
            try:
                rag_context = await asyncio.to_thread(self.mem_retrieve, query_text, 7)
                logger.debug(f"注入 RAG 记忆 {len(rag_context)} 字符")
            except Exception:
                rag_context = ""
        self._sync_api_runtime()
        await self._ensure_profile_context()
        self._flush_notices()
        sys_msg = "如果要回复消息，唯一正确方法是调用工具"
        start_time = time.time()
        stop_ev = asyncio.Event()
        self._stop_ev = stop_ev
        self._processing_started = time.monotonic()
        timer_ev = asyncio.Event()
        timer_task = asyncio.create_task(timer(600, timer_ev))
        bad_retries = 0
        error_retries = 0
        retry_delay = 5
        task: asyncio.Task[Any] | None = None
        timed_out = False
        stopped = False
        ev_envelope: dict[str, Any] | None = None
        if event is not None:
            payload_text = event if isinstance(event, str) else json.dumps(event, ensure_ascii=False, default=str)
            logger.info(payload_text)
            ev = AgentEvent(
                type="message_batch",
                scene_type=ev_type,
                scene_id=scene_id,
                payload=payload_text,
                source=self.name,
            )
            ev_envelope = {"event": ev.to_dict(), "system_message": sys_msg}
        ev_data = json.dumps(ev_envelope, ensure_ascii=False) if ev_envelope is not None else None
        timer_wait = asyncio.create_task(timer_ev.wait())
        stop_wait = asyncio.create_task(stop_ev.wait())
        self._current_rag_context = rag_context
        try:
            while not timer_ev.is_set() and not stop_ev.is_set():
                try:
                    ctx = ToolContext(
                        actions=self.bot_api,
                        ev_type=ev_type,
                        scene_id=scene_id,
                        perm_group=perm_group,
                        principal_id=principal_id,
                        self_id=self_id,
                        runtime=self,
                        role=self.role,
                    )
                    task = asyncio.create_task(
                        self._event_handler(
                            data=ev_data,
                            ev_type=ev_type,
                            scene_id=scene_id,
                            ctx=ctx,
                            tool_choice=tool_choice,
                        )
                    )
                    await asyncio.wait(
                        {task, timer_wait, stop_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if timer_ev.is_set():
                        timed_out = True
                        if not task.done():
                            task.cancel("请求超时")
                    elif stop_ev.is_set():
                        stopped = True
                        if not task.done():
                            task.cancel("用户中止")
                        logger.info(f"{self.name} 处理已被用户中止，准备结束本轮")
                    if (timed_out or stopped) and not task.done():
                        # 取消是异步投递的:先等它落地,让 _event_handler 内的历史修复跑完,
                        # 否则下面取 task.exception() 会因任务未结束而抛 InvalidStateError。
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                    # 取回 task 异常:否则异常成为「never retrieved」,外层重试机制(历史修复)不会触发
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                    break
                except openai.BadRequestError as e:
                    bad_retries += 1
                    if bad_retries >= 3:
                        # 连续 3 次请求被拒(如提示词缺 json 字样等固定问题),放弃本次处理,避免死循环
                        logger.error("连续 3 次 BadRequestError，放弃本次处理")
                        await self._notify_execution_error(ev_type, scene_id, e)
                        break
                    logger.warning(traceback.format_exc())
                    await self._history_fix()
                except (NotImplementedError, RuntimeError) as e:
                    error_retries += 1
                    await self._history_fix()
                    if error_retries >= 5:
                        logger.error(f"{e}, 重试次数过多，放弃")
                        await self._notify_execution_error(ev_type, scene_id, e)
                        break
                    sys_msg = repr(e)
                    logger.warning(f"{e}, {retry_delay}s 后重试")
                    if await sleep_or_stop(retry_delay, stop_ev):
                        stopped = True
                        break
                    retry_delay += 2
                except Exception as e:
                    error_retries += 1
                    await self._history_fix()
                    if error_retries >= 5:
                        logger.error(f"{e}, 重试次数过多，放弃")
                        await self._notify_execution_error(ev_type, scene_id, e)
                        break
                    logger.error(str(e))
                    logger.error(traceback.format_exc())
                    if await sleep_or_stop(retry_delay, stop_ev):
                        stopped = True
                        break
                    retry_delay += 2
            if timed_out and ev_type == "system":
                logger.error("System Context 处理超时，已终止本次请求")
                await self._notify_execution_error(
                    ev_type,
                    scene_id,
                    TimeoutError("System Context 处理超时(600s)"),
                )
        finally:
            self._current_rag_context = ""
            self._stop_ev = None
            self._processing_started = None
            timer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer_task
            for waiter in (timer_wait, stop_wait):
                waiter.cancel()
            for waiter in (timer_wait, stop_wait):
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter
            if task is not None and not task.done():
                task.cancel("外层处理结束")
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            duration = time.time() - start_time
            if stopped:
                logger.info(f"处理已被用户中止，用时 {duration:.3f}s")
            else:
                logger.info(f"处理完成，用时 {duration:.3f}s")
            # 事件处理已结束:此时注入待通知的 SubAgent 状态事件,不会打断 tool_calls 配对
            self._flush_notices()
            await self._finish_pending_summary()
            # 锁已释放,再调度自动总结;任务内部自行抢锁,与后续事件处理串行。
            self._maybe_schedule_auto_summary()

    async def _event_handler(
        self,
        data: str | None,
        ev_type: EvType,
        scene_id: int,
        ctx: ToolContext,
        tool_choice: str = "auto",
    ) -> None:
        try:
            self._refresh_tools()
            tool_choice_n: Any = self._make_tool_choice(tool_choice)
            if data is not None:
                last_user = next(
                    (m for m in reversed(self.history) if isinstance(m, dict) and m.get("role") == "user"),
                    None,
                )
                dup = last_user is not None and last_user.get("content") == data
                if not dup:
                    self.history.append({"role": "user", "content": data})
            while True:
                resp = await self._llm_create(tool_choice_n)
                actions, assistant_msg = self._parse_output(resp)
                logger.info(self._format_assistant_msg(assistant_msg))
                self.history.append(assistant_msg)
                if not actions:
                    break
                had_action = False
                self._tool_loop_active = True
                try:
                    func_actions: list[tuple[dict[str, Any], dict[str, Any]]] = []
                    for act in actions:
                        if act["kind"] == "web_search":
                            items = act.get("data") or []
                            details = (
                                " | ".join(
                                    f"{item.get('type')}#{item.get('id')} "
                                    f"action={AgentCore._short_json(item.get('action'))}"
                                    for item in items
                                    if isinstance(item, dict)
                                )
                                if isinstance(items, list)
                                else AgentCore._short_json(items)
                            )
                            logger.info(f"WebSearch: {details or '(无详情)'}")
                            had_action = True
                            continue
                        try:
                            params = json.loads(cast(str, act["arguments"]))
                        except json.JSONDecodeError as e:
                            logger.error("错误的JSON，重试: " + repr(e))
                            await self._history_fix()
                            await self._event_handler(
                                data=data, ev_type=ev_type, scene_id=scene_id, ctx=ctx, tool_choice=tool_choice
                            )
                            return
                        func_actions.append((act, params))

                    async def dispatch_one(
                        action: dict[str, Any],
                        params: dict[str, Any],
                    ) -> tuple[str, str, dict[str, Any], Any]:
                        name = cast(str, action["name"])
                        call_id = cast(str, action["call_id"])
                        try:
                            rs = await ToolRegistry.dispatch(name, params, ctx)
                        except Exception as e:
                            rs = repr(e)
                        return name, call_id, params, rs

                    def append_result(result: tuple[str, str, dict[str, Any], Any]) -> None:
                        name, call_id, params, rs = result
                        logger.info(
                            f"已完成工具调用： {name}({', '.join([x + '=' + str(params[x]) for x in params])}) -> {rs}"
                        )
                        self.history.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": str(rs)})

                    waves: list[tuple[bool, list[tuple[dict[str, Any], dict[str, Any]]]]] = []
                    for action, params in func_actions:
                        registration = ToolRegistry._tools.get(cast(str, action["name"]))
                        parallel = registration is not None and registration.parallel_safe
                        if parallel and waves and waves[-1][0]:
                            waves[-1][1].append((action, params))
                        else:
                            waves.append((parallel, [(action, params)]))
                    for parallel, wave in waves:
                        if parallel:
                            results = await asyncio.gather(*(dispatch_one(action, params) for action, params in wave))
                            for result in results:
                                append_result(result)
                        else:
                            for action, params in wave:
                                append_result(await dispatch_one(action, params))
                    had_action = had_action or bool(func_actions)
                finally:
                    # 当前 assistant 的所有 function_call 都补完 tool 输出后:
                    # 1) 应用延后的人设切换(切换前自动总结);
                    # 2) 再 flush 通知;中途插入 user 会破坏 function_call↔output 配对。
                    await self._finish_pending_profile_switch()
                    await self._finish_pending_summary()
                    self._flush_notices()
                    self._tool_loop_active = False
                if ctx.release_requested:
                    logger.info(f"{self.name} 已释放本轮,长程任务交由后台处理")
                    break
                if not had_action:
                    break
            await self.save()
        except asyncio.CancelledError as e:
            logger.error(f"处理中断：{repr(e)}")
            await self._history_fix()
            # 修复后的历史立即落盘:否则重启后会带着悬空 tool_calls 再请求一次(触发 400 重试)
            await self.save()

    # -- LLM 通道抽象(chat completions / responses api) --

    def _make_tool_choice(self, tool_choice: str) -> Any:
        if tool_choice == "auto":
            return "auto"
        if self.api_mode == "responses":
            return {"type": "function", "name": tool_choice}
        return {"type": "function", "function": {"name": tool_choice}}

    async def _image_source_to_url(self, source: str) -> str | None:
        """Normalize any supported image source to a model-ready data URI."""
        from modules.AgentRuntime.image_cache import resolve_image_data_uri

        return await resolve_image_data_uri(source)

    @staticmethod
    def _parse_multimodal_sources(content: str) -> list[tuple[Literal["text", "image"], str]] | None:
        try:
            wrapper = json.loads(content)
        except json.JSONDecodeError:
            return None
        if not isinstance(wrapper, dict):
            return None
        event = wrapper.get("event")
        if not isinstance(event, dict):
            return None
        payload = event.get("payload")
        if isinstance(payload, str):
            try:
                batch = json.loads(payload)
            except json.JSONDecodeError:
                return None
        else:
            batch = payload
        if not isinstance(batch, list):
            return None

        parts: list[tuple[Literal["text", "image"], str]] = []
        image_count = 0
        for ev in batch:
            if not isinstance(ev, str):
                continue
            text = ev.strip()
            if text:
                parts.append(("text", text))
            for source in _REPR_IMAGE_RE.findall(ev):
                if image_count >= 4:
                    break
                parts.append(("image", source))
                image_count += 1
        return parts if image_count else None

    def _parsed_sources_for(
        self,
        message: dict[str, Any],
        content: str,
    ) -> list[tuple[Literal["text", "image"], str]] | None:
        if not hasattr(self, "_parsed_sources_cache"):
            self._parsed_sources_cache = OrderedDict()
        key = id(message)
        cached = self._parsed_sources_cache.get(key)
        if cached is not None and cached[0] is content:
            self._parsed_sources_cache.move_to_end(key)
            return cached[1]
        parsed = self._parse_multimodal_sources(content)
        self._parsed_sources_cache.pop(key, None)
        self._parsed_sources_cache[key] = (content, parsed)
        while len(self._parsed_sources_cache) > _USER_PARTS_CACHE_LIMIT:
            self._parsed_sources_cache.popitem(last=False)
        return parsed

    def _multimodal_history_indices(self) -> tuple[set[int], set[int]]:
        all_indices: list[int] = []
        for index, message in enumerate(self.history):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str) and self._parsed_sources_for(message, content) is not None:
                all_indices.append(index)
        keep_turns = max(1, int(config.others.get("agent_multimodal_keep_turns") or 3))
        return set(all_indices), set(all_indices[-keep_turns:])

    @staticmethod
    def _append_user_context(content: Any, extra_text: str) -> Any:
        if not extra_text or not isinstance(content, str):
            return content
        return f"{content}\n\n{extra_text}"

    async def _multimodal_user_parts(
        self,
        content: Any,
        message: dict[str, Any] | None = None,
        *,
        allow_images: bool = True,
        extra_text: str = "",
    ) -> list[tuple[Literal["text", "image"], str]] | None:
        """用户历史消息 → 协议无关的 text/image 内容。

        开启 native_multimodal 且当前用户消息包含可读取图片时,返回协议无关的内容
        列表;没有图片或结构不匹配时返回 None,由调用方保持原有字符串。
        """
        if not self.native_multimodal or not allow_images or not isinstance(content, str):
            return None
        if message is not None:
            parsed = self._parsed_sources_for(message, content)
        else:
            parsed = self._parse_multimodal_sources(content)
        if parsed is None:
            return None
        image_sources = [value for kind, value in parsed if kind == "image"]
        resolved = await asyncio.gather(*(self._image_source_to_url(source) for source in image_sources))
        resolved_sources = iter(resolved)
        parts: list[tuple[Literal["text", "image"], str]] = []
        image_count = 0
        has_text = any(kind == "text" for kind, _ in parsed)
        for kind, value in parsed:
            if kind == "text":
                parts.append(("text", value))
            else:
                image_url = next(resolved_sources)
                if image_url:
                    parts.append(("image", image_url))
                    image_count += 1
                else:
                    parts.append(("text", "[图片下载失败]"))

        if image_count == 0:
            return None
        if not has_text:
            parts.insert(0, ("text", "用户发送了图片"))
        if extra_text:
            parts.append(("text", extra_text))
        return parts

    async def _chat_user_content(
        self,
        content: Any,
        message: dict[str, Any] | None = None,
        *,
        allow_images: bool = True,
        extra_text: str = "",
    ) -> Any:
        """用户历史消息 → Chat Completions content。"""
        parts = await self._multimodal_user_parts(
            content,
            message,
            allow_images=allow_images,
            extra_text=extra_text,
        )
        if parts is None:
            return self._append_user_context(content, extra_text)
        return [
            ({"type": "text", "text": value} if kind == "text" else {"type": "image_url", "image_url": {"url": value}})
            for kind, value in parts
        ]

    async def _responses_user_content(
        self,
        content: Any,
        message: dict[str, Any] | None = None,
        *,
        allow_images: bool = True,
        extra_text: str = "",
    ) -> Any:
        """用户历史消息 → Responses API content。"""
        parts = await self._multimodal_user_parts(
            content,
            message,
            allow_images=allow_images,
            extra_text=extra_text,
        )
        if parts is None:
            return self._append_user_context(content, extra_text)
        return [
            (
                {"type": "input_text", "text": value}
                if kind == "text"
                else {"type": "input_image", "image_url": value, "detail": "auto"}
            )
            for kind, value in parts
        ]

    def _build_tool_call_dict(self, call: dict[str, Any]) -> dict[str, Any]:
        """把一条内部 tool_calls 字典转换为 Chat Completions 需求的格式。

        保留 id / type / function 的同时,原样传承 extra_content
        (因此包含 extra_content.google.thought_signature from history)。
        适配 ChatGPT / Google OpenAI-compat / 通用供应商。
        """
        out: dict[str, Any] = {
            "id": call.get("id", ""),
            "type": call.get("type", "function") or "function",
        }

        func = call.get("function") or {}
        out["function"] = {
            "name": func.get("name", ""),
            "arguments": func.get("arguments", ""),
        }

        # 关键:保留 extra_content (含 Gemini thought_signature)
        extra = call.get("extra_content")
        if isinstance(extra, dict) and extra:
            out["extra_content"] = extra

        return out

    async def _history_to_chat_messages(self) -> list[dict[str, Any]]:
        """把内部 history 转成 Chat Completions 可接受的消息列表。

        内部 history 会携带 reasoning / web_search_call / order 等 Responses 专用字段,
        直接发给 Chat Completions 会被某些供应商拒绝(如 reasoning 必须是 string)。
        这里只保留 OpenAI Chat 协议字段。
        """
        image_indices, recent_images = self._multimodal_history_indices()
        rag_context = getattr(self, "_current_rag_context", "")
        last_user = max(
            (
                index
                for index, message in enumerate(self.history)
                if isinstance(message, dict) and message.get("role") == "user"
            ),
            default=-1,
        )
        out: list[dict[str, Any]] = []
        for index, m in enumerate(self.history):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": m.get("content")}
                reasoning_content = m.get("reasoning_content")
                if isinstance(reasoning_content, str) and reasoning_content.strip():
                    # Chat Completions 提供方(如 rinko)接受 reasoning_content 字符串回传;
                    # 保留思考链,只丢弃 Responses 专用结构。
                    item["reasoning_content"] = reasoning_content
                tool_calls = m.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    item["tool_calls"] = [
                        self._build_tool_call_dict(call) for call in tool_calls if isinstance(call, dict)
                    ]
                out.append(item)
            elif role == "tool":
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.get("tool_call_id", ""),
                        "content": m.get("content", ""),
                    }
                )
            elif role == "user":
                extra_parts: list[str] = []
                if index in image_indices and index not in recent_images:
                    extra_parts.append("[较早轮次图片已省略原生像素，如需重读可调用 read_image]")
                if index == last_user and rag_context:
                    extra_parts.append(rag_context)
                out.append(
                    {
                        "role": "user",
                        "content": await self._chat_user_content(
                            m.get("content", ""),
                            m,
                            allow_images=index not in image_indices or index in recent_images,
                            extra_text="\n\n".join(extra_parts),
                        ),
                    }
                )
            elif role == "system":
                out.append({"role": "system", "content": m.get("content", "")})
        return out

    async def _llm_create(self, tool_choice_n: Any) -> Any:
        if self.api_mode == "responses":
            request: dict[str, Any] = {
                "model": self.model,
                "input": await self._history_to_items(),
                "tools": self._tools_for_responses(),
                "tool_choice": tool_choice_n,
                # 保持服务端默认的并行工具调用能力;本层会等当前 assistant 的
                # 全部 function_call 都补完 output 后才发起下一次请求。
                "reasoning": {"effort": self.reasoning_effort},
                "text": {"format": {"type": "json_object"}},
            }
            if self._uses_muse_encrypted_reasoning():
                # Muse 无法重放裸 rs_ ID;无状态加密 reasoning 需要显式请求。
                request["store"] = False
                request["include"] = ["reasoning.encrypted_content"]
            async with _llm_concurrency_guard():
                return await self._oai.responses.create(**request)
        messages = cast(Any, await self._history_to_chat_messages())
        async with _llm_concurrency_guard():
            return await self._oai.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=self.tools,
                tool_choice=tool_choice_n,
                reasoning_effort=cast(Any, self.reasoning_effort),
                response_format=cast(Any, {"type": "json_object"}),
                extra_body=self.extra,
            )

    async def _history_to_items(self) -> list[dict[str, Any]]:
        """内部 chat 格式 history → Responses API 输入 items。

        Responses 会把 reasoning / function_call 按输入顺序归并到 assistant 轮次,
        因此必须按 _parse_output 记录的 order 重建。服务端签发的 reasoning(尤其是
        Muse 的 encrypted_content)原样回传。DeepSeek 只接受明文 reasoning_text;
        外来的 encrypted-only reasoning 无法转换成明文,工具回合降级为普通文本。
        """
        items: list[dict[str, Any]] = []
        image_indices, recent_images = self._multimodal_history_indices()
        rag_context = getattr(self, "_current_rag_context", "")
        last_user = max(
            (
                index
                for index, message in enumerate(self.history)
                if isinstance(message, dict) and message.get("role") == "user"
            ),
            default=-1,
        )
        # tool 消息不单独输出:其内容作为对应 function_call 的 output 紧跟输出
        tool_out: dict[str, str] = {
            m.get("tool_call_id", ""): m.get("content", "") for m in self.history if m.get("role") == "tool"
        }
        for index, m in enumerate(self.history):
            role = m.get("role")
            if role == "system":
                items.append({"type": "message", "role": "system", "content": m.get("content", "")})
            elif role == "user":
                extra_parts: list[str] = []
                if index in image_indices and index not in recent_images:
                    extra_parts.append("[较早轮次图片已省略原生像素，如需重读可调用 read_image]")
                if index == last_user and rag_context:
                    extra_parts.append(rag_context)
                items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": await self._responses_user_content(
                            m.get("content", ""),
                            m,
                            allow_images=index not in image_indices or index in recent_images,
                            extra_text="\n\n".join(extra_parts),
                        ),
                    }
                )
            elif role == "tool":
                continue  # 已在 function_call 后作为 output 输出
            elif role == "assistant":
                items.extend(self._assistant_items(m, tool_out))
        return items

    def _assistant_items(self, m: dict[str, Any], tool_out: dict[str, str]) -> list[dict[str, Any]]:
        """把一条内部 assistant 消息按原始顺序还原为 Responses items。"""
        raw_reasoning = m.get("reasoning")
        reasoning: list[dict[str, Any] | None] = [
            self._reasoning_item_for_replay(item) for item in (raw_reasoning if isinstance(raw_reasoning, list) else [])
        ]
        ws = list(m.get("web_search_call") or [])
        fcs = list(m.get("tool_calls") or [])
        foreign_reasoning = any(
            self._is_foreign_reasoning(item) and replay is None
            for item, replay in zip(raw_reasoning if isinstance(raw_reasoning, list) else [], reasoning, strict=True)
        )
        if self._uses_deepseek_plain_reasoning() and fcs and foreign_reasoning:
            return self._assistant_tool_turn_as_text(m, tool_out, fcs)
        order = m.get("order")
        out: list[dict[str, Any]] = []
        if order:
            ri = wi = fi = 0
            last_reasoning: dict[str, Any] | None = None
            last_was_reasoning = False

            def ensure_reasoning_for_call() -> None:
                nonlocal ri, last_was_reasoning
                if last_reasoning is None and ri < len(reasoning):
                    # order 与 reasoning 列表不一致时,先把未消费的 reasoning 补到调用前。
                    take_reasoning()
                if self._uses_deepseek_plain_reasoning() and last_reasoning is not None and not last_was_reasoning:
                    out.append(copy.deepcopy(last_reasoning))
                    last_was_reasoning = True

            def take_reasoning() -> None:
                nonlocal ri, last_reasoning, last_was_reasoning
                if ri >= len(reasoning):
                    return
                item = reasoning[ri]
                ri += 1
                if item is not None:
                    last_reasoning = item
                    out.append(item)
                    last_was_reasoning = True

            for typ in order:
                if typ == "reasoning":
                    take_reasoning()
                elif typ == "web_search_call" and wi < len(ws):
                    ensure_reasoning_for_call()
                    out.append(ws[wi])
                    wi += 1
                    last_was_reasoning = False
                elif typ == "function_call" and fi < len(fcs):
                    ensure_reasoning_for_call()
                    fc = fcs[fi]
                    fi += 1
                    cid = fc.get("id", "")
                    out.append(
                        {
                            "type": "function_call",
                            "call_id": cid,
                            "name": fc["function"]["name"],
                            "arguments": fc["function"]["arguments"],
                        }
                    )
                    out.append({"type": "function_call_output", "call_id": cid, "output": tool_out.get(cid, "")})
                    last_was_reasoning = False
                elif typ == "message":
                    out.append({"type": "message", "role": "assistant", "content": m.get("content", "")})
                    last_was_reasoning = False
            return out

        # 旧历史兼容(无 order):reasoning 与 ws / fc 依次配对,尽力贴近真实顺序
        last_reasoning: dict[str, Any] | None = None
        last_was_reasoning = False

        def _take_reasoning() -> None:
            nonlocal last_reasoning, last_was_reasoning
            while reasoning:
                item = reasoning.pop(0)
                if item is not None:
                    last_reasoning = item
                    out.append(item)
                    last_was_reasoning = True
                    return

        def _ensure_reasoning_for_call() -> None:
            nonlocal last_was_reasoning
            if self._uses_deepseek_plain_reasoning() and last_reasoning is not None and not last_was_reasoning:
                out.append(copy.deepcopy(last_reasoning))
                last_was_reasoning = True

        for w in ws:
            _take_reasoning()
            _ensure_reasoning_for_call()
            out.append(w)
            last_was_reasoning = False
        for fc in fcs:
            _take_reasoning()
            _ensure_reasoning_for_call()
            cid = fc.get("id", "")
            out.append(
                {
                    "type": "function_call",
                    "call_id": cid,
                    "name": fc["function"]["name"],
                    "arguments": fc["function"]["arguments"],
                }
            )
            out.append({"type": "function_call_output", "call_id": cid, "output": tool_out.get(cid, "")})
            last_was_reasoning = False
        for r in reasoning:
            if r is not None:
                out.append(r)
        if m.get("content"):
            out.append({"type": "message", "role": "assistant", "content": m["content"]})
        return out

    def _assistant_tool_turn_as_text(
        self, m: dict[str, Any], tool_out: dict[str, str], fcs: list[Any]
    ) -> list[dict[str, Any]]:
        """把无法按原生工具协议重放的历史回合保留为普通文本。"""
        text = m.get("content") if isinstance(m.get("content"), str) else ""
        call_lines: list[str] = []
        for call in fcs:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            if not isinstance(function, dict):
                continue
            call_id = str(call.get("id") or "")
            name = str(function.get("name") or "?")
            arguments = function.get("arguments") or "{}"
            call_lines.append(f"- {name} {arguments} (call_id={call_id})")
        if call_lines:
            block = "[历史工具调用]\n" + "\n".join(call_lines)
            text = f"{text}\n\n{block}" if text else block

        out = [{"type": "message", "role": "assistant", "content": text}]
        result_lines: list[str] = []
        for call in fcs:
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            result = tool_out.get(call_id)
            if result is not None:
                result_lines.append(f"[{call_id}] {result}")
        if result_lines:
            out.append({"type": "message", "role": "user", "content": "[历史工具结果]\n" + "\n".join(result_lines)})
        return out

    def _uses_muse_encrypted_reasoning(self) -> bool:
        model = self.model.lower()
        model_name = re.split(r"[/:]", model)[-1]
        return model_name.startswith("muse-")

    def _uses_deepseek_plain_reasoning(self) -> bool:
        model = self.model.lower()
        model_name = re.split(r"[/:]", model)[-1]
        return model_name.startswith("deepseek-")

    @staticmethod
    def _is_foreign_reasoning(item: Any) -> bool:
        return isinstance(item, dict) and str(item.get("id") or "").startswith("rs_")

    @staticmethod
    def _reasoning_text_parts(item: dict[str, Any]) -> list[dict[str, Any]]:
        content = item.get("content")
        if isinstance(content, str):
            return [{"type": "reasoning_text", "text": content}] if content.strip() else []
        if not isinstance(content, list):
            return []
        parts: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "reasoning_text":
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                parts.append({"type": "reasoning_text", "text": text})
        return parts

    def _reasoning_item_for_replay(self, item: Any) -> dict[str, Any] | None:
        """Return a replayable reasoning item, or None when its provenance is unavailable."""
        if not isinstance(item, dict) or item.get("type") != "reasoning":
            return None
        replay = copy.deepcopy(item)
        if self._uses_deepseek_plain_reasoning():
            parts = self._reasoning_text_parts(replay)
            if parts:
                return {"type": "reasoning", "content": parts}
            if self._is_foreign_reasoning(replay):
                return None
            return {
                "type": "reasoning",
                "content": [
                    {
                        "type": "reasoning_text",
                        "text": "The original reasoning text is unavailable; continue from the tool call and its result.",
                    }
                ],
            }
        encrypted = replay.get("encrypted_content")
        if isinstance(encrypted, str) and encrypted.strip():
            # Encrypted reasoning is self-contained. The issuer-bound ID can be
            # rejected after a restart/profile switch, so send the portable form.
            replay.pop("id", None)
            if not isinstance(replay.get("summary"), list):
                replay["summary"] = cast(list[Any], [])
            return replay

        item_id = replay.get("id")
        synthetic = (
            not isinstance(item_id, str)
            or not item_id.strip()
            or item_id.startswith("chat_reasoning_")
            or re.fullmatch(r".+_dup_[0-9a-f]{32}", item_id) is not None
        )
        if synthetic or self._uses_muse_encrypted_reasoning():
            return None
        return replay

    @staticmethod
    def _short_json(value: Any, limit: int = 240) -> str:
        text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        return text if len(text) <= limit else text[:limit] + "..."

    @staticmethod
    def _short_text(value: Any, limit: int = 300) -> str:
        """把任意值压成单行文本(JSON 或原文),过长截断。"""
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        text = re.sub(r"\s+", " ", text).strip()
        return text if len(text) <= limit else text[:limit] + "..."

    @staticmethod
    def _reasoning_text(item: dict[str, Any]) -> str:
        content = item.get("content")
        if isinstance(content, list):
            return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        return str(content or "")

    @staticmethod
    def _format_assistant_msg(assistant_msg: dict[str, Any]) -> str:
        """把 Completion 格式化为 YAML 风格的多行日志,便于 logger 逐行加时间前缀。"""
        lines = ["Completion:"]

        content = assistant_msg.get("content")
        lines.append(f"  - content: {AgentCore._short_text(content if content is not None else '')}")

        reasoning = assistant_msg.get("reasoning")
        if isinstance(reasoning, list) and reasoning:
            lines.append("  - reasoning:")
            for item in reasoning:
                if not isinstance(item, dict):
                    continue
                enabled = item.get("enabled")
                if not isinstance(enabled, bool):
                    enabled = item.get("status") == "completed"
                lines.append(f"      - enabled: {str(enabled).lower()}")
                lines.append(f"        content: {AgentCore._short_text(AgentCore._reasoning_text(item))}")

        tool_calls = assistant_msg.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            lines.append("  - tool_calls:")
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "?")
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    with contextlib.suppress(json.JSONDecodeError):
                        arguments = json.loads(arguments)
                if isinstance(arguments, dict):
                    params = ", ".join(f"{k}={AgentCore._short_json(v, 160)}" for k, v in arguments.items())
                else:
                    params = AgentCore._short_json(arguments)
                lines.append(f"      - {name}({params})")

        web_search = assistant_msg.get("web_search_call")
        if isinstance(web_search, list) and web_search:
            lines.append("  - web_search:")
            for item in web_search:
                if not isinstance(item, dict):
                    continue
                lines.append(f"      - id: {item.get('id')}")
                lines.append(f"        action: {AgentCore._short_json(item.get('action'))}")

        return "\n".join(lines)

    def _build_responses_tools(self) -> list[dict[str, Any]] | None:
        """Build the immutable Responses tool schema for the current prompt state."""
        tools: list[dict[str, Any]] = []
        for t in self.tools:
            fn = t["function"]
            tools.append(
                {
                    "type": "function",
                    "name": fn["name"],
                    "description": fn["description"],
                    "parameters": fn["parameters"],
                }
            )
        if getattr(self, "web_search", False):
            tools.append({"type": "web_search"})
        return tools or None

    def _tools_for_responses(self) -> list[dict[str, Any]] | None:
        """Return the cached Responses tool schema."""
        cached = getattr(self, "_responses_tools_cache", None)
        if cached is None:
            cached = self._build_responses_tools()
            self._responses_tools_cache = cached
        return cached

    def _parse_output(self, resp: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """解析 LLM 响应为 (动作列表, assistant 内部消息)。"""
        if self.api_mode == "responses":
            actions: list[dict[str, Any]] = []
            contents: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            reasoning: list[dict[str, Any]] = []
            web_search: list[dict[str, Any]] = []
            order: list[str] = []  # 原始 item 顺序:回传时必须保持,DeepSeek 按此归并 assistant 轮次
            for item in resp.output:
                itype = getattr(item, "type", "")
                if itype == "message":
                    content = getattr(item, "content", "")
                    if isinstance(content, str):
                        contents.append(content)
                    else:
                        for part in content or []:
                            contents.append(getattr(part, "text", "") or "")
                    order.append("message")
                elif itype == "reasoning":
                    # 思考模式:reasoning item 必须完整回传,否则 API 400
                    reasoning.append(item.model_dump() if hasattr(item, "model_dump") else dict(item))
                    order.append("reasoning")
                elif itype == "function_call":
                    call_id = getattr(item, "call_id", "")
                    name = getattr(item, "name", "")
                    arguments = getattr(item, "arguments", "{}")
                    tool_calls.append(
                        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
                    )
                    actions.append({"kind": "function", "call_id": call_id, "name": name, "arguments": arguments})
                    order.append("function_call")
                elif itype == "web_search_call":
                    # 服务端搜索调用:必须完整回传(含 action/status),只回 id 会 400
                    web_search.append(item.model_dump() if hasattr(item, "model_dump") else dict(item))
                    order.append("web_search_call")
            raw_content = "".join(contents)
            if raw_content:
                # Flash 偶发把 DSML/XML 伪工具调用写进 content;解析为标准 function_call
                # 并清掉原文,避免污染 history 与后续请求。
                content, embedded_calls, embedded_actions = _parse_embedded_tool_calls(raw_content)
                if embedded_calls:
                    tool_calls.extend(embedded_calls)
                    actions.extend(embedded_actions)
                    # 回传顺序:message 之后补 function_call,工具执行后才有 output。
                    order.extend(["function_call"] * len(embedded_calls))
            else:
                content = raw_content
            assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            if reasoning:
                assistant_msg["reasoning"] = reasoning
            if web_search:
                assistant_msg["web_search_call"] = web_search
                actions.append({"kind": "web_search", "data": web_search})
            if order:
                assistant_msg["order"] = order
            return actions, assistant_msg
        mess = resp.choices[0].message
        actions = [
            {
                "kind": "function",
                "call_id": tc.id,
                "name": cast(str, cast(Any, tc).function.name),
                "arguments": cast(str, cast(Any, tc).function.arguments),
            }
            for tc in (mess.tool_calls or [])
        ]
        assistant_msg: dict[str, Any] = mess.to_dict()
        raw_content = cast(str, getattr(mess, "content", "") or "")
        reasoning_content = getattr(mess, "reasoning_content", None)
        if reasoning_content:
            assistant_msg["reasoning"] = [
                {
                    "type": "reasoning",
                    "id": f"chat_reasoning_{int(time.time() * 1000)}",
                    "summary": list[str](),
                    "status": "completed",
                    "content": [{"type": "reasoning_text", "text": str(reasoning_content)}],
                }
            ]
        if raw_content:
            content, embedded_calls, embedded_actions = _parse_embedded_tool_calls(raw_content)
            assistant_msg["content"] = content
            if embedded_calls:
                assistant_msg["tool_calls"] = list(assistant_msg.get("tool_calls") or []) + embedded_calls
                actions.extend(embedded_actions)
        else:
            assistant_msg["content"] = ""
        return actions, assistant_msg
