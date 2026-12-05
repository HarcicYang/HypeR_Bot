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
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from cfgr.manager import Serializers
from hyperot import configurator
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from modules.AgentRuntime import content_store  # noqa: E402
from modules.AgentRuntime import core as core_module  # noqa: E402
from modules.AgentRuntime import profiles as profiles_module  # noqa: E402
from modules.AgentRuntime.core import AgentCore  # noqa: E402
from modules.AgentRuntime.sticker_store import StickerStore  # noqa: E402
from modules.AgentTools import memory_store  # noqa: E402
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


class AgentPerformanceTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp.name)

    @override
    def tearDown(self) -> None:
        self._temp.cleanup()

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
            core._base_prompt = None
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
