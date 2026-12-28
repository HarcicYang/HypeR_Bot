import asyncio
import builtins
import copy
import json
import os
import sys
import tempfile
import time
import types
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from cfgr.manager import Serializers
from hyperot import configurator
from openai.types.chat import ChatCompletionMessage
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from modules.AgentRuntime import collector, content_store, models  # noqa: E402
from modules.AgentRuntime import core as core_module  # noqa: E402
from modules.AgentRuntime import profiles as profiles_module  # noqa: E402
from modules.AgentRuntime.api_profiles import ApiProfile, ApiRuntime  # noqa: E402
from modules.AgentRuntime.capture import decode_message_event  # noqa: E402
from modules.AgentRuntime.core import AgentCore  # noqa: E402
from modules.AgentRuntime.models import TurnMetrics  # noqa: E402
from modules.AgentRuntime.sticker_store import StickerStore  # noqa: E402
from modules.AgentTools import code_tools, memory_store, registry  # noqa: E402
from modules.AgentTools.registry import ToolContext, ToolRegistration, ToolRegistry  # noqa: E402


def _new_core() -> AgentCore:
    core = cast(AgentCore, object.__new__(AgentCore))
    core.native_multimodal = True
    core.model = "test-model"
    core.api_mode = "chat"
    core.role = "main"
    core.name = "main"
    core._tool_loop_active = False
    return core


def _event_content(image_source: str) -> str:
    payload = json.dumps([f"OneBotImage(source='{image_source}', summary='图片')"])
    event = {
        "type": "message_batch",
        "scene": {"type": "group", "id": 1},
        "payload": payload,
        "source": "main",
    }
    return json.dumps({"event": event, "system_message": "回复消息"}, ensure_ascii=False)


def _onebot_message(text: str, message_id: int = 1, *, image: bool = False) -> str:
    segments = [{"type": "text", "data": {"text": text}}] if text else []
    if image:
        segments.append({"type": "image", "data": {"file": "test.jpg", "url": "https://example.org/test.jpg"}})
    event = decode_message_event(
        {
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "time": 1766551234,
            "group_id": 1,
            "self_id": 99,
            "user_id": 12,
            "message_id": message_id,
            "sender": {"user_id": 12, "nickname": "小明", "role": "member"},
            "raw_message": "重复的协议字段",
            "message": segments,
        }
    )
    assert event is not None
    return collector.event_repr(event)


def _chat_reply(*arguments: str, text: str = "", name: str = "task_list") -> Any:
    calls = [
        {"id": f"call-{index}", "type": "function", "function": {"name": name, "arguments": raw}}
        for index, raw in enumerate(arguments)
    ]
    message = ChatCompletionMessage.model_validate({"role": "assistant", "content": text, "tool_calls": calls or None})
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=message)],
        usage={"prompt_tokens": 10, "completion_tokens": 4, "prompt_cache_hit_tokens": 2},
    )


class AgentPerformanceTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp.name)

    @override
    def tearDown(self) -> None:
        self._temp.cleanup()

    def _session(self, mode: Literal["chat", "responses"] = "chat") -> tuple[AgentCore, AsyncMock]:
        manager = Mock()
        client = Mock(base_url="https://example.org")
        create = AsyncMock()
        client.chat.completions.create = client.responses.create = create
        profile = ApiProfile("offline", client.base_url, "test", "test-model", api_mode=mode, web_search=False)
        manager.snapshot.return_value = ApiRuntime(profile, client)
        core = AgentCore(
            Mock(),
            manager,
            history_path=str(self.temp_dir / "history.json"),
            tasks_path=str(self.temp_dir / "tasks.json"),
            memory_path=str(self.temp_dir / "memory"),
        )
        self.notify = AsyncMock()
        core._notify_execution_error = self.notify
        return core, create

    async def test_turn_paces_direct_and_python_sends_and_records_replies(self) -> None:
        core, create = self._session("responses")
        now = 5.0
        sent = []

        async def advance(delay: float) -> None:
            nonlocal now
            now += delay

        async def send(message: Any) -> Any:
            sent.append(now)
            return types.SimpleNamespace(message_id=str(len(sent)))

        bot = Mock()
        bot.group.return_value.send = send
        bot.user.return_value.send = send
        core.bot_api = bot
        message = [{"seg": "text", "text": "直接回复"}]
        script = 'await tools.send_group_msg(1, [{"seg": "text", "text": "脚本内回复"}])'
        calls = [
            ("send_private_msg", {"user_id": 12, "message": message}),
            ("send_group_msg", {"group_id": 1, "message": message}),
            ("run_python", {"code": script}),
            ("collected_send", {"group_id": 1, "message": [{"seg": "text", "text": "转发正文"}]}),
            ("send_group_msg", {"group_id": 2, "message": message}),
        ]
        output = [
            types.SimpleNamespace(type="function_call", call_id=str(index), name=name, arguments=json.dumps(params))
            for index, (name, params) in enumerate(calls)
        ]
        create.side_effect = [types.SimpleNamespace(output=output), types.SimpleNamespace(output=[])]
        clock = types.SimpleNamespace(monotonic=lambda: now, time=time.time, time_ns=time.time_ns)
        metrics = TurnMetrics(started=0, collect_ms=3000, trigger="normal")
        with (
            patch.object(registry, "time", clock),
            patch.object(registry, "asyncio", types.SimpleNamespace(sleep=advance)),
            patch.object(models, "time", clock),
            patch.object(core_module, "time", clock),
            patch.object(code_tools, "WORKDIR", str(self.temp_dir)),
            patch.object(core_module.logger, "info") as log,
        ):
            await asyncio.wait_for(core.event_handler(["请转发"], "group", 1, self_id=99, metrics=metrics), 5)
        self.assertEqual(sent, [5, 5.5, 7, 8.5, 9])
        self.assertEqual((metrics.tool_calls, metrics.ptc_calls), (5, 1))
        reports = [json.loads(msg[12:]) for (msg,), _ in log.call_args_list if msg.startswith("[AgentTurn] ")]
        self.assertEqual(len(reports), 1)
        keys = ("queue_ms", "first_reply_ms", "tool_ms", "total_ms")
        self.assertEqual([reports[0][key] for key in keys], [2000, 5500, 4000, 9000])
        restored, _ = self._session()
        summary = restored._history_text_for_summary()
        for text in ("直接回复", "脚本内回复", "转发正文"):
            self.assertIn(text, summary)
        self.assertNotIn("ptc_sends", str(await restored._history_to_chat_messages()))
        self.assertNotIn("ptc_sends", str(await restored._history_to_items()))

    async def test_stop_preserves_completed_send_and_runs_queued_batch(self) -> None:
        core, create = self._session()
        second_started = asyncio.Event()
        sent: list[str] = []

        async def send(message: Any) -> Any:
            if sent:
                second_started.set()
                await asyncio.Event().wait()
            sent.append(str(message))
            return types.SimpleNamespace(message_id=42)

        bot = Mock()
        bot.user.return_value.send = send
        core.bot_api = bot
        args = [json.dumps({"user_id": 12, "message": [{"seg": "text", "text": text}]}) for text in ("已发", "中止")]
        create.side_effect = [_chat_reply(*args, name="send_private_msg"), _chat_reply()]
        queue = collector.Collector(12, "usr", lambda: core)
        queue.trigger("第一批", 12, "bot_owner", 99, immediate=True)
        await asyncio.wait_for(second_started.wait(), 2)
        queue.trigger("下一批", 12, "bot_owner", 99, immediate=True)
        self.assertTrue(core.request_stop())
        assert queue.doing_task is not None
        await asyncio.wait_for(queue.doing_task, 2)
        self.assertEqual(len(sent), 1)
        self.assertEqual(create.await_count, 2)
        request = create.await_args_list[-1].kwargs["messages"]
        self.assertIn("下一批", request[-1]["content"])
        self.assertEqual([item["tool_call_id"] for item in request if item["role"] == "tool"], ["call-0", "call-1"])
        summary = core._history_text_for_summary()
        self.assertIn("机器人[已发送 私聊 12] 已发", summary)
        self.assertIn("机器人[未完成 私聊 12] 中止", summary)
        self.notify.assert_not_awaited()

    async def test_invalid_batch_stops_after_four_requests_without_dispatch(self) -> None:
        core, create = self._session()
        create.side_effect = [_chat_reply("{}", raw) for raw in ("{", "null", "[]", '"text"')]
        metrics = TurnMetrics()
        with patch.object(ToolRegistry, "dispatch", new_callable=AsyncMock) as dispatch:
            await asyncio.wait_for(core.event_handler(["请求"], "group", 1, metrics=metrics), 2)
        dispatch.assert_not_awaited()
        self.notify.assert_awaited_once()
        self.assertEqual(create.await_count, 4)
        self.assertEqual((metrics.status, metrics.llm_calls, metrics.format_retries), ("failed", 4, 3))
        self.assertEqual(metrics.usage, {"input_tokens": 40, "output_tokens": 16, "cached_tokens": 8})
        self.assertIsNone(metrics.first_reply_ms)
        self.assertEqual([entry["role"] for entry in core.history], ["system", "user"])
        for request in create.await_args_list[1:]:
            self.assertIn("JSON 对象", request.kwargs["messages"][-1]["content"])

    async def test_responses_regenerates_mixed_batch_and_keeps_completed_calls(self) -> None:
        core, create = self._session("responses")
        embedded = '<function_calls><invoke name="task_list"></invoke></function_calls>'
        first = types.SimpleNamespace(type="function_call", call_id="first", name="task_list", arguments="{}")
        bad = types.SimpleNamespace(type="function_call", call_id="bad", name="task_list", arguments="null")
        xml = types.SimpleNamespace(type="message", content=embedded)
        create.side_effect = [
            types.SimpleNamespace(
                output=items, usage={"input_tokens": 20, "input_tokens_details": {"cached_tokens": 7}}
            )
            for items in ([first], [bad, xml], [xml], list[Any]())
        ]
        metrics = TurnMetrics()
        await asyncio.wait_for(core.event_handler(["待办"], "private", 1, metrics=metrics), 2)
        self.assertEqual((metrics.status, metrics.tool_calls, metrics.format_retries), ("completed", 2, 1))
        self.assertEqual(metrics.usage, {"input_tokens": 80, "cached_tokens": 28})
        self.assertIn("JSON 对象", create.await_args_list[2].kwargs["input"][-1]["content"])
        calls = [call["id"] for entry in core.history for call in entry.get("tool_calls") or []]
        self.assertEqual(calls, [entry["tool_call_id"] for entry in core.history if entry["role"] == "tool"])
        self.assertEqual(calls[0], "first")
        self.assertNotIn("bad", calls)
        self.assertEqual(sum(entry["role"] == "user" for entry in core.history), 1)
        self.notify.assert_not_awaited()

    async def test_collector_isolates_busy_batches_and_uses_last_trigger(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        batches = []

        async def handle(**batch: Any) -> None:
            batches.append(batch)
            entered.set()
            await release.wait()
            if len(batches) == 2:
                queue.append_passive("下次的背景")

        core = Mock(event_handler=handle)
        queue = collector.Collector(1, "grp", lambda: core)
        queue.trigger("主人", 10, "bot_owner", 101, immediate=True)
        await asyncio.wait_for(entered.wait(), 1)
        worker = queue.doing_task
        assert worker is not None
        queue.append_passive("背景")
        queue.trigger("再次 @", 10, "bot_owner", 101, immediate=True)
        queue.trigger("成员 @", 20, "whitelist", 102, immediate=True)
        queue.append_passive("旁听")
        release.set()
        await asyncio.wait_for(worker, 1)
        self.assertEqual([batch["event"] for batch in batches], [["主人"], ["背景", "再次 @", "成员 @", "旁听"]])
        self.assertEqual(
            [(batch["principal_id"], batch["perm_group"], batch["self_id"]) for batch in batches],
            [(10, "bot_owner", 101), (20, "whitelist", 102)],
        )
        self.assertEqual(queue.buffer, ["下次的背景"])
        self.assertFalse(queue.active)

    async def test_collector_deadlines_and_shutdown(self) -> None:
        core = Mock(event_handler=AsyncMock())
        queue = collector.Collector(1, "usr", lambda: core)
        with patch.object(collector, "time") as clock:
            for arrivals, ready in [([0], 3), ([5, 7, 9, 11], 13)]:
                for instant in arrivals:
                    clock.monotonic.return_value = instant
                    queue.trigger(str(instant), 1, "member", 99, immediate=False)
                clock.monotonic.return_value = ready
                assert queue.doing_task is not None
                await asyncio.wait_for(queue.doing_task, 1)
                batch = core.event_handler.await_args.kwargs
                self.assertEqual(batch["metrics"].collect_ms, (ready - arrivals[0]) * 1000)
                self.assertEqual(batch["event"], list(map(str, arrivals)))
            queue.trigger("等待重载", 1, "member", 99, immediate=False)
            await asyncio.sleep(0)
            queue.shutdown()
            assert queue.doing_task is not None
            with self.assertRaises(asyncio.CancelledError):
                await queue.doing_task
        self.assertFalse(queue.active)
        self.assertEqual(core.event_handler.await_count, 2)

    async def test_unload_cancels_collecting_and_waiting_for_model(self) -> None:
        from modules import Agent

        core, create = self._session()
        waiting = asyncio.Event()
        now = 0.0
        clock = types.SimpleNamespace(monotonic=lambda: now, time=time.time, time_ns=time.time_ns)
        with patch.object(Agent.ApiProfileManager, "load"):
            agent = Agent._Agent()
        agent.session_manager = Mock(aget_core=AsyncMock(return_value=core), _cleanup_task=None)
        group = agent._collector("group", 1)
        private = agent._collector("private", 12)
        permit = asyncio.Semaphore(0)

        async def wait_for_permit() -> bool:
            waiting.set()
            return await permit.acquire()

        with (
            patch.object(Agent, "_agent", agent),
            patch.object(collector, "time", clock),
            patch.object(core_module, "time", clock),
            patch.object(models, "time", clock),
            patch.dict(core_module.config.others, agent_max_concurrency=1),
            patch.object(core_module, "_semaphore_limit", 1),
            patch.object(core_module, "_semaphore", asyncio.Semaphore(1)) as semaphore,
            patch.object(semaphore, "acquire", wait_for_permit),
            patch.object(core_module.logger, "info") as log,
        ):
            group.trigger(_onebot_message("立即处理"), 12, "whitelist", 99, immediate=True)
            private.trigger("等待收集", 12, "member", 99, immediate=False)
            await asyncio.wait_for(waiting.wait(), timeout=2)
            now = 2.0
            group.trigger("下一批", 12, "whitelist", 99, immediate=True)
            assert group.doing_task is not None and private.doing_task is not None
            with patch.object(Agent, "asyncio", Mock(get_running_loop=Mock(side_effect=RuntimeError))):
                Agent.unload()
            await asyncio.gather(group.doing_task, private.doing_task, return_exceptions=True)
        self.assertFalse(agent.collectors or group.active or private.active or core.working)
        self.assertFalse(group.buffer or private.buffer)
        create.assert_not_awaited()
        reports = [json.loads(msg[12:]) for (msg,), _ in log.call_args_list if msg.startswith("[AgentTurn] ")]
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["status"], "aborted")
        self.assertEqual(reports[0]["llm_calls"], 0)
        self.assertEqual(reports[0]["llm_wait_ms"], 2000)

    async def test_onebot_text_drives_time_window_retrieval(self) -> None:
        core, create = self._session()
        core.memory._bm25_only = True
        now = time.mktime((2026, 5, 10, 12, 0, 0, 0, 0, -1))
        core.memory.add("约好去看展", extra={"ts": int(now - 86400)})
        core.memory.add("另一天的记录", extra={"ts": int(now)})
        create.return_value = _chat_reply()
        with (
            patch.object(core, "_image_source_to_url", AsyncMock(return_value=None)),
            patch.object(memory_store, "time", Mock(time=lambda: now)),
            patch.object(core.memory, "query_entries", wraps=core.memory.query_entries) as query,
            patch.object(core.memory, "_vector_ranking") as vector,
            patch.object(core.memory, "_bm25_ranking") as bm25,
        ):
            for text in ("", "？！", "昨天"):
                await core.event_handler([_onebot_message(text, image=not text)], "group", 1)
            query.assert_called_once()
            self.assertEqual(query.call_args.args[0], "昨天")
            vector.assert_not_called()
            bm25.assert_not_called()
        last = create.await_args_list[-1].kwargs["messages"][-1]["content"]
        self.assertIn("约好去看展", last)
        self.assertNotIn("另一天的记录", last)

    async def test_folded_image_batch_keeps_context_across_both_apis(self) -> None:
        core = _new_core()
        text = "他说 \"好\"\n路径 C:\\test 和 '引号'"
        digest = {"compressed": True, "summary": _onebot_message(text, 12)}
        batch = [digest, _onebot_message("看这张", 13, image=True), _onebot_message("补充", 14, image=True)]
        self.assertEqual(core_module._build_rag_query(batch), text + "\n看这张\n补充")
        content = json.dumps({"event": {"type": "message_batch", "payload": json.dumps(batch)}})
        core.history = [{"role": "user", "content": content}]
        uri = "data:image/jpeg;base64,AAAA"
        for convert, image_kind in (
            (core._history_to_chat_messages, "image_url"),
            (core._history_to_items, "input_image"),
        ):
            with patch.object(core, "_image_source_to_url", AsyncMock(side_effect=[uri, None])):
                parts = (await convert())[-1]["content"]
            self.assertIn("小明 QQ 12 #12 " + text, parts[0]["text"])
            self.assertIn("看这张", parts[1]["text"])
            self.assertEqual(parts[2]["type"], image_kind)
            self.assertIn(uri, str(parts[2]))
            self.assertIn("补充", parts[3]["text"])
            self.assertIn("图片下载失败", parts[4]["text"])

    async def test_long_batch_and_send_outcomes_reach_both_summaries(self) -> None:
        core, create = self._session()
        batch = [_onebot_message("背景" * 100, index) for index in range(1, 20)]
        batch.append(_onebot_message("最后的问题" + "长" * 4600 + "什么时候出发？", 20))
        args = [json.dumps({"user_id": 12, "message": [{"seg": "text", "text": text}]}) for text in ("九点", "十点")]
        create.side_effect = [_chat_reply(*args, name="send_private_msg"), _chat_reply()]
        bot = Mock()
        bot.user.return_value.send = AsyncMock(side_effect=[types.SimpleNamespace(message_id=42), RuntimeError("失败")])
        core.bot_api = bot
        with patch.dict(
            core_module.config.others, agent_summary_input_chars=1500, agent_profile_summary_chunk_chars=2000
        ):
            await core.event_handler(batch, "group", 1, "bot_owner", 12, 99)
            summary = core._history_text_for_summary()
            chunks = core._profile_summary_chunks(core.history)
        self.assertLessEqual(len(summary), 1500)
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))
        for archive in (summary, "\n".join(chunks)):
            self.assertIn("小明 QQ 12 #20 最后的问题", archive)
            self.assertIn("什么时候出发？", archive)
            self.assertIn("机器人[已发送 私聊 12] 九点", archive)
            self.assertIn("机器人[发送失败 私聊 12] 十点", archive)
            self.assertNotIn("重复的协议字段", archive)

    async def test_multimodal_history_reuses_local_image_data(self) -> None:
        core = _new_core()
        history: list[dict[str, Any]] = [{"role": "system", "content": "system"}]
        for index in range(20):
            image_path = self.temp_dir / f"image-{index}.png"
            image_path.write_bytes(b"\x89PNG\r\n\x1a\n" + index.to_bytes(4, "big") + b"\x00\x00\x00\rIHDR" + bytes(64))
            content = _event_content(image_path.as_uri()) if index < 10 else f"普通文本 {index}"
            history.append({"role": "user", "content": content})
            history.append({"role": "assistant", "content": "{}"})
        core.history = history

        opened_images = 0
        real_open = builtins.open

        def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal opened_images
            if str(file).endswith(".png"):
                opened_images += 1
            return real_open(file, *args, **kwargs)

        started = time.perf_counter()
        with patch("builtins.open", side_effect=counting_open):
            for _ in range(5):
                await core._history_to_chat_messages()
                await core._history_to_items()
        elapsed = time.perf_counter() - started

        self.assertLessEqual(opened_images, 10, f"图片被重复读盘 {opened_images} 次")
        self.assertLess(elapsed, 2.0, f"10 次历史转换耗时 {elapsed:.3f}s")

    async def test_parallel_safe_tools_run_concurrently_and_keep_order(self) -> None:
        names = ["perf_parallel_a", "perf_parallel_b", "perf_parallel_c"]
        original_tools = dict(ToolRegistry._tools)
        for name in names:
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
            )

        core = _new_core()
        core.history = [{"role": "system", "content": "system"}]
        actions = [
            {
                "kind": "function",
                "call_id": f"call-{index}",
                "name": name,
                "arguments": json.dumps({"index": index}),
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
        core._refresh_tools = Mock()
        core._make_tool_choice = Mock(return_value="auto")
        core._llm_create = AsyncMock(return_value=object())
        core._parse_output = Mock(side_effect=[(actions, assistant), ([], {"role": "assistant", "content": "{}"})])
        core._finish_pending_profile_switch = AsyncMock()
        core._finish_pending_summary = AsyncMock()
        core._flush_notices = Mock()
        core._history_fix = AsyncMock()
        core.save = AsyncMock()
        ctx = ToolContext(actions=cast(Any, Mock()), ev_type="group", scene_id=1, runtime=core)

        async def dispatch(
            _cls: type[ToolRegistry],
            name: str,
            params: dict[str, Any],
            _ctx: ToolContext,
        ) -> str:
            await asyncio.sleep(0.1)
            return f"{name}:{params['index']}"

        try:
            started = time.perf_counter()
            with patch.object(ToolRegistry, "dispatch", new=classmethod(dispatch)):
                await core._event_handler(None, "group", 1, ctx)
            elapsed = time.perf_counter() - started
        finally:
            ToolRegistry._tools = original_tools

        tool_messages = [message for message in core.history if message.get("role") == "tool"]
        self.assertEqual([message["name"] for message in tool_messages], names)
        self.assertEqual([message["tool_call_id"] for message in tool_messages], [f"call-{i}" for i in range(3)])
        self.assertLess(elapsed, 0.2, f"三个 0.1s 工具串行执行耗时 {elapsed:.3f}s")

    async def test_unsafe_tool_is_a_serial_barrier_before_parallel_wave(self) -> None:
        names = ["perf_serial_a", "perf_serial_b", "perf_serial_c", "perf_serial_d"]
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

        core = _new_core()
        core.history = [{"role": "system", "content": "system"}]
        actions = [
            {
                "kind": "function",
                "call_id": f"serial-{index}",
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
        core._refresh_tools = Mock()
        core._make_tool_choice = Mock(return_value="auto")
        core._llm_create = AsyncMock(return_value=object())
        core._parse_output = Mock(side_effect=[(actions, assistant), ([], {"role": "assistant", "content": "{}"})])
        core._finish_pending_profile_switch = AsyncMock()
        core._finish_pending_summary = AsyncMock()
        core._flush_notices = Mock()
        core._history_fix = AsyncMock()
        core.save = AsyncMock()
        ctx = ToolContext(actions=cast(Any, Mock()), ev_type="group", scene_id=1, runtime=core)
        active = 0
        max_active = 0

        async def dispatch(_cls: type[ToolRegistry], name: str, _params: dict[str, Any], _ctx: ToolContext) -> str:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            return name

        try:
            with patch.object(ToolRegistry, "dispatch", new=classmethod(dispatch)):
                await core._event_handler(None, "group", 1, ctx)
        finally:
            ToolRegistry._tools = original_tools

        tool_messages = [message for message in core.history if message.get("role") == "tool"]
        self.assertEqual([message["name"] for message in tool_messages], names)
        self.assertEqual(max_active, 3)

    async def test_memory_store_shares_embedding_model_and_retrieves_500_entries(self) -> None:
        class FakeEmbedding:
            instances: list["FakeEmbedding"] = []

            def __init__(self, _model_name: str) -> None:
                self.instances.append(self)

            def embed(self, texts: list[str]) -> Iterator[np.ndarray]:
                for text in texts:
                    yield np.array([1.0, len(text) % 7 + 1.0, 0.5], dtype=np.float32)

        fake_module = types.ModuleType("fastembed")
        fake_module.TextEmbedding = FakeEmbedding  # type: ignore[attr-defined]
        with (
            patch.dict(sys.modules, {"fastembed": fake_module}),
            patch.object(memory_store, "_SHARED_MODEL", None, create=True),
            patch.object(memory_store, "_MODEL_FAILED", False, create=True),
        ):
            first = memory_store.MemoryStore(str(self.temp_dir / "first"), limit=20)
            second = memory_store.MemoryStore(str(self.temp_dir / "second"), limit=20)
            self.assertTrue(first._ensure_model())
            self.assertTrue(second._ensure_model())

        self.assertEqual(len(FakeEmbedding.instances), 1)
        self.assertIs(first._model, second._model)

        store = memory_store.MemoryStore(str(self.temp_dir / "retrieval"), limit=500)
        store.entries = [
            {
                "id": index,
                "text": f"entry-{index} needle group-{index // 10}" if index == 42 else f"entry-{index} filler",
                "ts": 1_700_000_000 + index,
            }
            for index in range(500)
        ]
        store.vecs = np.zeros((500, 3), dtype=np.float32)
        store.vecs[42] = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        store._next_id = 501
        store._rebuild_token_index_locked()
        store._publish_snapshot_locked()
        store._bm25_only = True
        if memory_store.jieba is not None:
            list(memory_store.jieba.lcut("预热"))

        started = time.perf_counter()
        result = store.query_entries("needle", top_k=5)
        elapsed = time.perf_counter() - started

        self.assertIn(42, [int(entry["id"]) for entry, _ in result])
        self.assertLess(elapsed, 1.0, f"500 条混合检索耗时 {elapsed:.3f}s")

    async def test_save_avoids_deepcopy_and_writes_atomic_complete_files(self) -> None:
        core = _new_core()
        core.history = [{"role": "system", "content": "system"}]
        for index in range(200):
            core.history.append({"role": "user", "content": f"u{index:03d}:" + "x" * 145})
            core.history.append({"role": "assistant", "content": f"a{index:03d}:" + "y" * 145})
        core.chat_tasks = ["任务一"]
        core.history_path = str(self.temp_dir / "history.json")
        core.tasks_path = str(self.temp_dir / "tasks.json")
        core._tasks_dirty = True
        real_to_thread = asyncio.to_thread
        first_thread_call: list[float] = []

        def measured_to_thread(*args: Any, **kwargs: Any) -> Any:
            if not first_thread_call:
                first_thread_call.append(time.perf_counter())
            return real_to_thread(*args, **kwargs)

        with (
            patch.object(core_module.copy, "deepcopy", wraps=copy.deepcopy) as deepcopy_mock,
            patch.object(core_module.os, "replace", wraps=os.replace) as replace_mock,
            patch.object(core_module.asyncio, "to_thread", new=measured_to_thread),
        ):
            started = time.perf_counter()
            await core.save()
            elapsed = time.perf_counter() - started
        sync_elapsed = first_thread_call[0] - started

        self.assertFalse(deepcopy_mock.called)
        self.assertGreaterEqual(replace_mock.call_count, 2)
        self.assertEqual(json.loads(Path(core.history_path).read_text(encoding="utf-8")), core.history)
        self.assertEqual(json.loads(Path(core.tasks_path).read_text(encoding="utf-8")), core.chat_tasks)
        self.assertFalse(core._tasks_dirty)
        self.assertLess(sync_elapsed, 0.01, f"事件循环同步段耗时 {sync_elapsed * 1000:.3f}ms")
        self.assertLess(elapsed, 1.0, f"60KB 历史保存耗时 {elapsed:.3f}s")

    async def test_cleanup_all_scans_entries_once(self) -> None:
        for scope in ("group_1", "group_2"):
            directory = self.temp_dir / scope
            directory.mkdir()
            content_id = f"c_{scope}"
            (directory / f"{content_id}.txt").write_text("content", encoding="utf-8")
            (directory / f"{content_id}.json").write_text(
                json.dumps(
                    {
                        "content_id": content_id,
                        "scope": scope,
                        "created_at": int(time.time()),
                        "accessed_at": int(time.time()),
                    }
                ),
                encoding="utf-8",
            )

        real_iter_entries = content_store._iter_entries
        with (
            patch.object(content_store, "ROOT_DIR", self.temp_dir),
            patch.object(content_store, "TTL_HOURS", 168),
            patch.object(content_store, "MAX_ITEMS_PER_SCOPE", 10),
            patch.object(content_store, "MAX_TOTAL_MB", 0),
            patch.object(content_store, "_iter_entries", side_effect=real_iter_entries) as iter_mock,
        ):
            content_store.cleanup_all_locked(time.time())

        self.assertEqual(iter_mock.call_count, 1)

        with (
            patch.object(content_store, "ROOT_DIR", self.temp_dir),
            patch.object(content_store, "MAX_TOTAL_MB", 0),
        ):
            await asyncio.wait_for(asyncio.to_thread(content_store.cleanup_all), timeout=1)

    async def test_sticker_store_persists_once_and_keeps_indexes_in_sync(self) -> None:
        sticker_store = StickerStore(str(self.temp_dir / "stickers"), limit=10)
        sticker_store._bm25_only = True
        raw = b"\x89PNG\r\n\x1a\nsticker"
        with patch.object(sticker_store, "_persist", wraps=sticker_store._persist) as persist:
            entry = sticker_store.add_sticker(raw, "测试表情", "测试", 1)

        self.assertEqual(persist.call_count, 1)
        sticker_id = int(entry["id"])
        self.assertIs(sticker_store.get(sticker_id), entry)
        self.assertIs(sticker_store.find_by_md5(raw), entry)
        with patch.object(sticker_store, "_persist", wraps=sticker_store._persist) as persist:
            duplicate = sticker_store.add_sticker(raw, "重复", "重复", 2)
        self.assertIs(duplicate, entry)
        self.assertEqual(persist.call_count, 0)
        self.assertIsNotNone(sticker_store.delete_sticker(sticker_id))
        self.assertIsNone(sticker_store.get(sticker_id))
        self.assertIsNone(sticker_store.find_by_md5(raw))

    async def test_schema_and_prompt_caches_invalidate_with_tool_version(self) -> None:
        original_version = ToolRegistry._version
        original_schema_cache = dict(ToolRegistry._schema_cache)
        try:
            ToolRegistry._schema_cache.clear()
            with patch.object(ToolRegistry, "registrations", wraps=ToolRegistry.registrations) as registrations:
                first_schema = ToolRegistry.schema("main")
                second_schema = ToolRegistry.schema("main")
                self.assertEqual(registrations.call_count, 1)
                ToolRegistry._version += 1
                ToolRegistry.schema("main")
            self.assertEqual(first_schema, second_schema)
            self.assertEqual(registrations.call_count, 2)

            core = _new_core()
            core._api_fingerprint = "test"
            core.session_key = None
            core._prompt_state = None
            core.history = [{"role": "system", "content": "old"}]
            core._build_system_prompt_for_role = Mock(side_effect=["first prompt", "second prompt"])
            core._refresh_tools()
            core._refresh_tools()
            self.assertEqual(core._build_system_prompt_for_role.call_count, 1)
            ToolRegistry._version += 1
            core._refresh_tools()
            self.assertEqual(core._build_system_prompt_for_role.call_count, 2)
        finally:
            ToolRegistry._version = original_version
            ToolRegistry._schema_cache = original_schema_cache

    async def test_profile_cache_reuses_unchanged_file_and_tracks_replacement(self) -> None:
        profile_path = self.temp_dir / "profiles.json"
        profile_path.write_text(
            json.dumps({"cat": {"prompt": "第一版", "inject_master": True}}, ensure_ascii=False),
            encoding="utf-8",
        )
        real_open = builtins.open
        opens = 0

        def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal opens
            if str(file) == str(profile_path):
                opens += 1
            return real_open(file, *args, **kwargs)

        with (
            patch.object(profiles_module, "PROFILES_PATH", str(profile_path)),
            patch.object(profiles_module, "_PROFILE_CACHE", None),
        ):
            with patch("builtins.open", side_effect=counting_open):
                first = profiles_module.load_profiles("fallback")
                second = profiles_module.load_profiles("fallback")

            self.assertEqual(first["cat"].prompt, "第一版")
            self.assertEqual(second["cat"].prompt, "第一版")
            self.assertEqual(opens, 1)

            profile_path.write_text(
                json.dumps({"cat": {"prompt": "第二版更长", "inject_master": False}}, ensure_ascii=False),
                encoding="utf-8",
            )
            with patch.object(profiles_module, "_PROFILE_LAST_CHECK", 0.0):
                updated = profiles_module.load_profiles("fallback")

        self.assertEqual(updated["cat"].prompt, "第二版更长")
        self.assertFalse(updated["cat"].inject_master)


if __name__ == "__main__":
    unittest.main()
