"""Repeatable offline benchmarks for Agent performance-sensitive paths."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from cfgr.manager import Serializers
from hyperot import configurator
from hyperot.v2 import Message, Text
from hyperot.v2.common.enums import SceneType
from hyperot.v2.events import MemberJoinedEvent, MessageReceivedEvent

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules import Agent as agent_module  # noqa: E402
from modules.AgentRuntime import content_store  # noqa: E402
from modules.AgentRuntime import core as core_module  # noqa: E402
from modules.AgentRuntime import sessions as sessions_module  # noqa: E402
from modules.AgentRuntime.core import AgentCore  # noqa: E402
from modules.AgentTools import memory_store  # noqa: E402
from modules.AgentTools.registry import ToolContext, ToolRegistration, ToolRegistry  # noqa: E402


def _event_content(image_source: str) -> str:
    event = {
        "type": "message_batch",
        "scene": {"type": "group", "id": 1},
        "payload": json.dumps([f"OneBotImage(source='{image_source}', summary='图片')"]),
        "source": "main",
    }
    return json.dumps({"event": event, "system_message": "回复消息"}, ensure_ascii=False)


def _new_core() -> AgentCore:
    core = AgentCore.__new__(AgentCore)
    core.native_multimodal = True
    core.model = "bench-model"
    core.api_mode = "chat"
    core.role = "main"
    core.name = "main"
    core._tool_loop_active = False
    return core


def _image_urls(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_image_urls(item))
    elif isinstance(value, dict):
        if value.get("type") == "image_url":
            image = value.get("image_url")
            if isinstance(image, dict) and isinstance(image.get("url"), str):
                found.append(image["url"])
        elif value.get("type") == "input_image" and isinstance(value.get("image_url"), str):
            found.append(value["image_url"])
        for item in value.values():
            found.extend(_image_urls(item))
    return found


class Benchmarks:
    def __init__(self) -> None:
        self.metrics: dict[str, float | int | str | bool] = {}
        self.checks: dict[str, bool] = {}
        self.notes: dict[str, str] = {}

    def check(self, name: str, passed: bool, note: str = "") -> None:
        self.checks[name] = passed
        if note:
            self.notes[name] = note

    async def dispatch_gate(self) -> None:
        allowed = list(agent_module._COLLECTED_EVENTS)
        events: list[Any] = []
        for index in range(5_000):
            events.append(
                MessageReceivedEvent(
                    scene_type=SceneType.GROUP,
                    scene_id=str(90_000 + index),
                    user_id=str(10_000 + index),
                    message_id=str(index),
                    message=Message(Text("普通群消息 " * 8)),
                )
            )
            events.append(
                MemberJoinedEvent(
                    scene_type=SceneType.GROUP,
                    scene_id=str(90_000 + index),
                    user_id=str(10_000 + index),
                    member_id=str(10_000 + index),
                )
            )
        started = time.perf_counter()
        accepted = sum(1 for event in events if agent_module.Module.filter(event, allowed))
        elapsed = time.perf_counter() - started
        self.metrics["dispatch_ms"] = round(elapsed * 1000, 3)
        self.metrics["dispatch_accepted"] = accepted
        self.metrics["dispatch_tasks"] = accepted
        self.check(
            "dispatch_gate",
            accepted == 0,
            f"非白名单普通群消息/群通知通过 {accepted} 条，预计分配 {accepted} 个 Task",
        )

    async def multimodal_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history: list[dict[str, Any]] = [{"role": "system", "content": "system"}]
            for index in range(5):
                path = root / f"image-{index}.png"
                path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([index]) * 128)
                history.append({"role": "user", "content": _event_content(path.as_uri())})
                history.append({"role": "assistant", "content": "{}"})

            core = _new_core()
            core.history = history
            chat_first = await core._history_to_chat_messages()
            chat_second = await core._history_to_chat_messages()
            items_first = await core._history_to_items()
            items_second = await core._history_to_items()

            first_urls = _image_urls(chat_first) + _image_urls(items_first)
            second_urls = _image_urls(chat_second) + _image_urls(items_second)
            all_urls = first_urls + second_urls
            data_uri_count = sum(url.startswith("data:image/") for url in all_urls)
            raw_source_count = sum(not url.startswith("data:image/") for url in all_urls)
            self.metrics["multimodal_data_uris"] = data_uri_count
            self.metrics["multimodal_raw_sources"] = raw_source_count
            self.metrics["multimodal_payload_chars"] = sum(len(url) for url in all_urls)
            self.check(
                "multimodal_data_uri_stability",
                bool(all_urls) and raw_source_count == 0,
                f"data URI {data_uri_count} 个，裸来源 {raw_source_count} 个",
            )

            old_content = str(chat_second[1]["content"])
            self.check(
                "multimodal_sliding_window",
                "较早轮次图片已省略" in old_content,
                "较老图片轮次应降级为轻量文本占位",
            )

    async def session_contexts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for group in range(40):
                directory = root / f"group_{80_000 + group}"
                directory.mkdir()
                history: list[dict[str, Any]] = [
                    {"role": "user", "content": f"第 {index // 2} 轮 " + "上下文" * 80}
                    if index % 2 == 0
                    else {"role": "assistant", "content": "回答" * 80}
                    for index in range(200)
                ]
                (directory / "history.json").write_text(json.dumps(history), encoding="utf-8")

            manager = sessions_module.SessionManager.__new__(sessions_module.SessionManager)
            manager.cores = {}
            manager._contexts_cache = None
            manager._contexts_cached_at = 0.0
            lags: list[float] = []
            done = asyncio.Event()

            async def probe() -> None:
                previous = time.perf_counter()
                while not done.is_set():
                    await asyncio.sleep(0.005)
                    current = time.perf_counter()
                    lags.append(current - previous - 0.005)
                    previous = current

            with patch.object(sessions_module, "SESSIONS_PATH", str(root)):
                await manager.list_contexts()
                probe_task = asyncio.create_task(probe())
                started = time.perf_counter()
                result = await manager.list_contexts()
                elapsed = time.perf_counter() - started
                done.set()
                await probe_task

            max_lag_ms = max(lags, default=0.0) * 1000
            self.metrics["session_list_ms"] = round(elapsed * 1000, 3)
            self.metrics["session_max_loop_lag_ms"] = round(max_lag_ms, 3)
            self.metrics["session_context_count"] = len(result.splitlines()) - 1
            self.check(
                "session_loop_lag",
                max_lag_ms < 10,
                f"上下文枚举期间最大事件循环滞后 {max_lag_ms:.2f}ms",
            )

    async def wavefront_tools(self) -> None:
        names = ["bench_notify", "bench_search_a", "bench_search_b", "bench_search_c"]
        original_tools = dict(ToolRegistry._tools)
        for index, name in enumerate(names):
            ToolRegistry._tools[name] = ToolRegistration(
                name=name,
                instance=None,
                method=AsyncMock(),
                perm="member",
                scenes=("group", "private", "system"),
                desc="",
                schema={"type": "object", "properties": {}},
                required=[],
                hints={},
                parallel_safe=index != 0,
            )
        actions = [
            {
                "kind": "function",
                "call_id": f"bench-{index}",
                "name": name,
                "arguments": "{}",
            }
            for index, name in enumerate(names)
        ]
        assistant = {
            "role": "assistant",
            "content": "{}",
            "tool_calls": [
                {
                    "id": action["call_id"],
                    "type": "function",
                    "function": {"name": action["name"], "arguments": action["arguments"]},
                }
                for action in actions
            ],
        }
        core = _new_core()
        core.history = [{"role": "system", "content": "system"}]
        core._refresh_tools = Mock()
        core._make_tool_choice = Mock(return_value="auto")
        core._llm_create = AsyncMock(return_value=object())
        core._parse_output = Mock(side_effect=[(actions, assistant), ([], {"role": "assistant", "content": "{}"})])
        core._finish_pending_profile_switch = AsyncMock()
        core._finish_pending_summary = AsyncMock()
        core._flush_notices = Mock()
        core._history_fix = AsyncMock()
        core.save = AsyncMock()
        ctx = ToolContext(actions=Mock(), ev_type="group", scene_id=1, runtime=core)

        active = 0
        max_active = 0

        async def dispatch(
            _cls: type[ToolRegistry],
            name: str,
            _params: dict[str, Any],
            _ctx: ToolContext,
        ) -> str:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05 if name == names[0] else 0.12)
            active -= 1
            return name

        try:
            started = time.perf_counter()
            with (
                patch.object(ToolRegistry, "dispatch", new=classmethod(dispatch)),
                patch.object(core_module.logger, "info"),
            ):
                await core._event_handler(None, "group", 1, ctx)
            elapsed = time.perf_counter() - started
        finally:
            ToolRegistry._tools = original_tools

        tool_messages = [message for message in core.history if message.get("role") == "tool"]
        ordered = [message["name"] for message in tool_messages] == names
        self.metrics["wavefront_ms"] = round(elapsed * 1000, 3)
        self.metrics["wavefront_max_active"] = max_active
        self.check(
            "wavefront_dispatch",
            ordered and max_active >= 3 and elapsed < 0.3,
            f"耗时 {elapsed * 1000:.1f}ms，最大并发 {max_active}，顺序保持={ordered}",
        )

    async def memory_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "memory")
            seed = [
                {
                    "id": index + 1,
                    "text": f"记忆 {index} needle group-{index // 10}",
                    "ts": 1_700_000_000 + index,
                }
                for index in range(500)
            ]
            Path(path + ".json").write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
            store = memory_store.MemoryStore(path, limit=550)
            store._bm25_only = True
            if memory_store.jieba is not None:
                list(memory_store.jieba.lcut("预热"))

            started = time.perf_counter()
            for round_index in range(50):
                store.add(f"新增记忆 {round_index} 针脚 needle", extra={"round": round_index})
                for _ in range(10):
                    store.query_entries("needle 针脚", top_k=5)
            elapsed = time.perf_counter() - started
            self.metrics["memory_rounds_ms"] = round(elapsed * 1000, 3)
            self.metrics["memory_entries"] = store.count()
            self.check(
                "memory_incremental_index",
                store.count() == 550 and elapsed < 4.0,
                f"50 轮增量写入+500 次检索耗时 {elapsed:.3f}s",
            )

    async def content_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lines = [
                f"line {index:07d} common alpha beta gamma\n"
                if index % 1_000 == 0
                else f"line {index:07d} ordinary noise payload\n"
                for index in range(150_000)
            ]
            text = "".join(lines)
            with (
                patch.object(content_store, "ROOT_DIR", Path(tmp)),
                patch.object(content_store, "_SCOPE_META_INDEX", dict[str, Any](), create=True),
                patch.object(content_store, "_HOT_TEXT_CACHE", OrderedDict(), create=True),
                patch.object(content_store, "_HOT_TEXT_CHARS", 0, create=True),
            ):
                store = content_store.ContentStore("bench")
                meta = store.put(text, kind="log", title="5MB log")
                content_id = str(meta["content_id"])
                started = time.perf_counter()
                for _ in range(20):
                    store.list(limit=20)
                searches = [store.search(content_id, "alpha beta", max_results=5) for _ in range(10)]
                reads = [store.read(content_id, offset=index * 4000, limit=4000) for index in range(10)]
                elapsed = time.perf_counter() - started
            self.metrics["content_bytes"] = len(text.encode("utf-8"))
            self.metrics["content_ops_ms"] = round(elapsed * 1000, 3)
            self.check(
                "content_store_ops",
                all(not item.get("error") for item in searches + reads) and elapsed < 5.0,
                f"20 次 list、10 次 search、10 次 read 总耗时 {elapsed:.3f}s",
            )

    async def run(self) -> None:
        for bench in (
            self.dispatch_gate,
            self.multimodal_cache,
            self.session_contexts,
            self.wavefront_tools,
            self.memory_store,
            self.content_store,
        ):
            print(f"running {bench.__name__} ...", flush=True)
            await bench()


def _load_results(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _print_comparison(baseline: dict[str, Any], metrics: dict[str, Any]) -> None:
    base_metrics = baseline.get("metrics", {})
    print("\nmetric                         baseline        current         change")
    print("-" * 76)
    for name, current in metrics.items():
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            continue
        previous = base_metrics.get(name)
        if not isinstance(previous, (int, float)) or isinstance(previous, bool):
            print(f"{name:30} {'-':>14} {current:>14.3f}")
            continue
        change = "-" if previous == 0 else f"{(current - previous) / previous * 100:+.1f}%"
        print(f"{name:30} {previous:>14.3f} {current:>14.3f} {change:>13}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save-baseline", help="write the current result JSON")
    parser.add_argument("--compare", help="compare against a previous result JSON")
    parser.add_argument("--allow-failures", action="store_true", help="exit 0 even when checks fail")
    args = parser.parse_args()

    benchmarks = Benchmarks()
    started = time.perf_counter()
    await benchmarks.run()
    duration = time.perf_counter() - started
    result = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "duration_seconds": round(duration, 3),
        "metrics": benchmarks.metrics,
        "checks": benchmarks.checks,
        "notes": benchmarks.notes,
    }
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    print("\n" + rendered)
    if args.save_baseline:
        Path(args.save_baseline).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save_baseline).write_text(rendered + "\n", encoding="utf-8")
    if args.compare:
        _print_comparison(_load_results(args.compare), benchmarks.metrics)

    failed = [name for name, passed in benchmarks.checks.items() if not passed]
    if failed:
        print("\nfailed: " + ", ".join(failed))
        return 0 if args.allow_failures else 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
