import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from cfgr.manager import Serializers
from hyperot import configurator
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from modules.AgentRuntime import content_store  # noqa: E402
from modules.AgentTools import code_tools  # noqa: E402
from modules.AgentTools.registry import ToolContext, ToolRegistry  # noqa: E402


class _DummyRuntime:
    def __init__(self, name: str = "test_ptc_scope") -> None:
        self.name = name
        self.session_key: Any = None


def _make_ctx(
    *,
    role: Any = "main",
    perm_group: Any = "member",
    ev_type: Any = "group",
    runtime: Any = None,
) -> ToolContext:
    return ToolContext(
        actions=cast(Any, object()),
        ev_type=ev_type,
        scene_id=123456,
        perm_group=perm_group,
        principal_id=10001,
        self_id=20002,
        runtime=runtime or _DummyRuntime(),
        role=role,
    )


class CodeToolsPTCTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self._orig_tools = dict(ToolRegistry._tools)
        self._orig_disabled = dict(ToolRegistry._disabled)
        self._orig_version = ToolRegistry._version
        self._orig_root = content_store.ROOT_DIR
        self._temp = tempfile.TemporaryDirectory()
        content_store.ROOT_DIR = Path(self._temp.name) / "content"
        content_store.clear_hot_text_cache()
        ToolRegistry._disabled = {}
        self.ctx = _make_ctx()

    @override
    def tearDown(self) -> None:
        ToolRegistry._tools = self._orig_tools
        ToolRegistry._disabled = self._orig_disabled
        ToolRegistry._version = self._orig_version
        ToolRegistry._schema_cache.clear()
        content_store.ROOT_DIR = self._orig_root
        content_store.clear_hot_text_cache()
        self._temp.cleanup()

    def _register_fake(
        self,
        name: str,
        method: Any,
        *,
        perm: str = "member",
        scenes: tuple[str, ...] = ("group", "private", "system"),
        preserve: bool = False,
        parallel_safe: bool = True,
        main_visible: bool = True,
        system_visible: bool = False,
    ) -> None:
        ToolRegistry.register(
            name=name,
            desc=f"fake {name}",
            perm=perm,
            scenes=scenes,
            instance=None,
            method=method,
            group="test",
            main_visible=main_visible,
            system_visible=system_visible,
            preserve=preserve,
            parallel_safe=parallel_safe,
        )

    async def test_sync_pure_python_execution(self) -> None:
        res = await ToolRegistry.dispatch("run_python", {"code": "print(sum(range(1, 11)))"}, self.ctx)
        self.assertEqual(res.strip(), "55")

    async def test_sequential_calls_positional_keyword_list_and_call(self) -> None:
        async def add(ctx: ToolContext, a: int, b: int = 1) -> dict[str, Any]:
            return {"sum": a + b}

        self._register_fake("ptc_add", add)
        code = """
import json
r1 = await tools.ptc_add(3, 4)
r2 = await tools.ptc_add(a=10)
r3 = await tools.call("ptc_add", 5, b=7)
listing = tools.list()
assert "ptc_add" in listing and listing["ptc_add"] == ["a", "b"]
assert "run_python" not in listing
print(json.dumps([r1["sum"], r2["sum"], r3["sum"]]))
"""
        res = await ToolRegistry.dispatch("run_python", {"code": code}, self.ctx)
        self.assertIn("[7, 11, 12]", res)
        self.assertIn("ptc_add×3", res)

    async def test_parallel_safe_tools_run_concurrently(self) -> None:
        async def slow_read(ctx: ToolContext, item: int) -> int:
            await asyncio.sleep(0.15)
            return item * 2

        self._register_fake("ptc_slow_read", slow_read, parallel_safe=True)
        code = """
res = await asyncio.gather(
    tools.ptc_slow_read(1),
    tools.ptc_slow_read(2),
    tools.ptc_slow_read(3),
)
print(res)
"""
        started = time.monotonic()
        res = await ToolRegistry.dispatch("run_python", {"code": code}, self.ctx)
        elapsed = time.monotonic() - started
        self.assertIn("[2, 4, 6]", res)
        self.assertLess(elapsed, 0.42, f"并发安全工具未真正并发，耗时 {elapsed:.3f}s")

    async def test_serial_tools_preserve_fifo_order_and_delays(self) -> None:
        order: list[str] = []

        async def send_like(ctx: ToolContext, seq: int, delay: float) -> str:
            order.append(f"start-{seq}")
            await asyncio.sleep(delay)
            order.append(f"end-{seq}")
            return f"ok-{seq}"

        self._register_fake("ptc_send_like", send_like, parallel_safe=False)
        code = """
res = await asyncio.gather(
    tools.ptc_send_like(1, 0.16),
    tools.ptc_send_like(2, 0.03),
    tools.ptc_send_like(3, 0.03),
)
print(res)
"""
        started = time.monotonic()
        res = await ToolRegistry.dispatch("run_python", {"code": code}, self.ctx)
        elapsed = time.monotonic() - started
        self.assertIn("['ok-1', 'ok-2', 'ok-3']", res)
        self.assertEqual(order, ["start-1", "end-1", "start-2", "end-2", "start-3", "end-3"])
        self.assertGreaterEqual(elapsed, 0.21, f"串行延迟被重叠压缩，耗时 {elapsed:.3f}s")

    async def test_preserve_skipped_inside_ptc_and_applied_to_final_output(self) -> None:
        big_text = "A" * 5500

        async def big_tool(ctx: ToolContext) -> str:
            return big_text

        self._register_fake("ptc_big_tool", big_tool, preserve=True)

        res_filtered = await ToolRegistry.dispatch(
            "run_python",
            {"code": "data = await tools.ptc_big_tool()\nprint(len(data), 'content_id' in data)"},
            self.ctx,
        )
        self.assertIn("5500 False", res_filtered)
        self.assertNotIn("[完整内容已保存]", res_filtered)

        res_big_out = await ToolRegistry.dispatch(
            "run_python",
            {"code": "data = await tools.ptc_big_tool()\nprint(data)"},
            self.ctx,
        )
        self.assertIn("[完整内容已保存]", res_big_out)
        self.assertIn("content_id:", res_big_out)

    async def test_dispatch_enforces_disabled_perm_scene_and_no_recursion(self) -> None:
        async def owner_only(ctx: ToolContext) -> str:
            return "secret"

        async def private_only(ctx: ToolContext) -> str:
            return "pm"

        async def disabled_tool(ctx: ToolContext) -> str:
            return "nope"

        self._register_fake("ptc_owner", owner_only, perm="bot_owner")
        self._register_fake("ptc_private", private_only, scenes=("private",))
        self._register_fake("ptc_disabled", disabled_tool)
        ToolRegistry._disabled["ptc_disabled"] = ToolRegistry.PERMANENT

        code = """
import json
out = {}
for name in ("ptc_owner", "ptc_private", "ptc_disabled", "run_python"):
    try:
        out[name] = await tools.call(name)
    except ToolCallError as e:
        out[name] = f"ERR:{e.message}"
print(json.dumps(out, ensure_ascii=False))
"""
        res = await ToolRegistry.dispatch("run_python", {"code": code}, self.ctx)
        first_line = res.splitlines()[0]
        data = json.loads(first_line)
        self.assertIn("bot_owner", data["ptc_owner"])
        self.assertIn("不适用于当前场景", data["ptc_private"])
        self.assertIn("已被禁用", data["ptc_disabled"])
        self.assertIn("递归", data["run_python"])

    async def test_unawaited_call_reports_hint(self) -> None:
        async def noop(ctx: ToolContext) -> str:
            return "ok"

        self._register_fake("ptc_noop", noop)
        res = await ToolRegistry.dispatch("run_python", {"code": "tools.ptc_noop()"}, self.ctx)
        self.assertIn("未 await", res)
        self.assertIn("tools.ptc_noop()", res)

    async def test_max_calls_timeout_and_cancellation_cleanup(self) -> None:
        async def ping(ctx: ToolContext) -> str:
            return "pong"

        self._register_fake("ptc_ping", ping)
        with patch.dict(code_tools.config.others, {"agent_ptc_max_calls": 2}, clear=False):
            code = """
results = []
for i in range(4):
    try:
        results.append(await tools.ptc_ping())
    except ToolCallError as e:
        results.append(f"LIMIT:{e.message}")
print(results)
"""
            res = await ToolRegistry.dispatch("run_python", {"code": code}, self.ctx)
        self.assertIn("pong", res)
        self.assertIn("LIMIT:已达到单次脚本最大工具调用次数上限 (2)", res)

        with patch.dict(code_tools.config.others, {"agent_ptc_timeout": 0.4}, clear=False):
            res_timeout = await ToolRegistry.dispatch(
                "run_python",
                {"code": "await asyncio.sleep(5)\nprint('never')"},
                self.ctx,
            )
        self.assertIn("执行超时", res_timeout)
        self.assertEqual(len(code_tools._ACTIVE_PROCS), 0)

        task = asyncio.create_task(
            ToolRegistry.dispatch("run_python", {"code": "await asyncio.sleep(10)"}, self.ctx)
        )
        await asyncio.sleep(0.15)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(code_tools._ACTIVE_PROCS), 0)

    async def test_security_ast_audit_ssrf_and_network_imports(self) -> None:
        for snippet in ("import os", "import subprocess", "import pathlib", "open('config.json')"):
            res = await ToolRegistry.dispatch("run_python", {"code": snippet}, self.ctx)
            self.assertIn("禁止", res, f"AST 未拦截: {snippet} -> {res}")

        bypass_open = """
try:
    f = __builtins__["open"]("config.json", "r")
    print("LEAKED")
except Exception as e:
    print("BLOCKED_OPEN:", type(e).__name__, e)
"""
        res_open = await ToolRegistry.dispatch("run_python", {"code": bypass_open}, self.ctx)
        self.assertIn("BLOCKED_OPEN: PermissionError", res_open)
        self.assertNotIn("LEAKED", res_open)

        bypass_write = """
try:
    f = __builtins__["open"]("/tmp/ptc_evil.txt", "w")
    print("WROTE")
except Exception as e:
    print("BLOCKED_WRITE:", type(e).__name__, e)
"""
        res_write = await ToolRegistry.dispatch("run_python", {"code": bypass_write}, self.ctx)
        self.assertIn("BLOCKED_WRITE: PermissionError", res_write)
        self.assertNotIn("WROTE", res_write)

        ssrf_code = """
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.connect(("127.0.0.1", 80))
    print("CONNECTED")
except Exception as e:
    print("BLOCKED_SSRF:", type(e).__name__, e)
finally:
    s.close()
"""
        res_ssrf = await ToolRegistry.dispatch("run_python", {"code": ssrf_code}, self.ctx)
        self.assertIn("BLOCKED_SSRF: PermissionError", res_ssrf)
        self.assertNotIn("CONNECTED", res_ssrf)

        import_net = """
import httpx
import urllib.request
import aiohttp
import requests
print("NET_IMPORTS_OK")
"""
        res_net = await ToolRegistry.dispatch("run_python", {"code": import_net}, self.ctx)
        self.assertIn("NET_IMPORTS_OK", res_net, f"网络库导入失败: {res_net}")


if __name__ == "__main__":
    unittest.main()
