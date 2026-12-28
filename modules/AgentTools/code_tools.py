"""代码执行与编程式工具调用(PTC)工具:在受限沙箱中运行 Python 代码。

功能:
- 通用 Python 计算与数据处理(支持顶层 await)。
- 允许公网出站请求(httpx / aiohttp / requests / urllib / http / ssl / socket)，
  默认拦截本机/内网/Unix Socket(SSRF 防护，可用 config.others.agent_python_allow_private_net 放开)。
- 编程式工具调用(PTC):通过异步 JSON-RPC stdio 帧协议桥接宿主 ToolRegistry.dispatch，
  模型可在脚本内使用 `await tools.<工具名>(...)`、`await asyncio.gather(...)`、
  `tools.call(name, **kwargs)`、`tools.list()` 编排当前上下文可见的全部工具
  (仅禁止递归调用 `run_python` 本身)。
- 并发安全工具(`parallel_safe=True`)通过有界信号量并发执行;
  顺序敏感工具(`parallel_safe=False`，如发消息/合并转发/写状态)进入单一 FIFO 队列串行执行，
  保证调用顺序与基于内容长度的自动延迟不被并发打乱。

安全模型(三层纵深防御):
1. Linux bwrap 最小化只读根文件系统(`--tmpfs /` + 仅挂载运行时/TLS/DNS/venv 只读视图，
   不暴露项目目录/config.json/home，无 `--unshare-net`，开启 PID/IPC/UTS/USER 隔离 + `--cap-drop ALL`)。
   若宿主内核/容器不支持 bwrap userns，则自动降级为直接子进程 + setrlimit。
2. 不可逆 Python `sys.addaudithook`:拦截命令执行/进程派生/原生代码逃逸/文件系统写入，
   限制只读 open/listdir/scandir 仅允许受信标准库或 venv 帧访问只读运行时/TLS/DNS 白名单，
   并在 `socket.connect` 层实施 SSRF 拦截(放行显式配置的 HTTP(S)_PROXY)。
3. AST 静态检查(支持 `PyCF_ALLOW_TOP_LEVEL_AWAIT`):拦截危险模块与内置调用。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import time
from collections import Counter
from typing import Any
from urllib.parse import urlparse

from hyperot import configurator, hyperogger

from modules.AgentRuntime.history_text import SEND_TOOLS, clip_text, send_record
from modules.AgentTools.registry import AgentToolBase, ToolContext, ToolRegistry, tool

config = configurator.BotConfig.get("hyper-bot")
logger = hyperogger.Logger()
logger.set_level(config.log_level)

WORKDIR = "./temps/agent_code/"
TIMEOUT_TOTAL = 60.0
SUBCALL_TIMEOUT = 30.0
MAX_CALLS = 20
MAX_CONCURRENCY = 5
_CPU_LIMIT = 10
_MEM_LIMIT = 512 * 1024 * 1024  # RLIMIT_AS: 512MB
_MAX_STDIO_CHARS = 65536
_MAX_RPC_RESULT_CHARS = 2 * 1024 * 1024
_STREAM_LIMIT = 4 * 1024 * 1024  # asyncio StreamReader 单行上限(4MB)
_BWRAP_PATH = shutil.which("bwrap")

_SELF_TOOL_NAME = "run_python"
_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
_PROXY_URL_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")

# AST 黑名单(纵深防御;真正边界是 bwrap 最小化根 + 不可逆 sys.addaudithook)
# 允许网络库: httpx / aiohttp / requests / urllib / http / ssl / socket 及 asyncio
FORBIDDEN_MODULES = {
    "os",
    "sys",
    "subprocess",
    "shutil",
    "pathlib",
    "glob",
    "tempfile",
    "ctypes",
    "multiprocessing",
    "signal",
    "pty",
    "resource",
    "importlib",
    "platform",
    "fcntl",
    "mmap",
    "webbrowser",
}

FORBIDDEN_CALLS = {"__import__", "exec", "eval", "compile", "open", "input", "breakpoint"}

_ETC_RO_PATHS = (
    "/etc/ld.so.cache",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/gai.conf",
    "/etc/services",
    "/etc/protocols",
    "/etc/localtime",
    "/etc/ssl",
    "/etc/ca-certificates",
)

_ACTIVE_PROCS: set[asyncio.subprocess.Process] = set()


def _config_float(name: str, default: float) -> float:
    raw = config.others.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _config_int(name: str, default: int) -> int:
    raw = config.others.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _allow_private_net() -> bool:
    return bool(config.others.get("agent_python_allow_private_net", False))


def _ast_check(code: str) -> str | None:
    """静态检查代码:语法错误(支持顶层 await)、危险模块导入、危险内置调用。"""
    try:
        tree = compile(code, "<agent_code>", "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError as e:
        return f"代码语法错误: {e}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_MODULES:
                    return f"代码包含被禁止的模块: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in FORBIDDEN_MODULES:
                return f"代码包含被禁止的模块: {node.module}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            return f"代码包含被禁止的调用: {node.func.id}"
    return None


def _runtime_prefixes() -> list[str]:
    """返回需要只读挂载/放行的 Python 运行时前缀列表(已去重)。"""
    candidates = [
        sys.prefix,
        sys.base_prefix,
        os.path.dirname(os.path.dirname(os.path.realpath(sys.executable))),
    ]
    prefixes: list[str] = []
    for path in candidates:
        if not path:
            continue
        norm = os.path.abspath(path)
        if norm not in prefixes:
            prefixes.append(norm)
    return prefixes


def _allowed_read_prefixes() -> list[str]:
    """只读白名单:仅用于信任框架(stdlib/venv/TLS/DNS)读取运行必需文件。"""
    items: list[str] = [
        *_runtime_prefixes(),
        "/usr/lib",
        "/usr/share",
        *_ETC_RO_PATHS,
        "/dev/null",
        "/dev/urandom",
        "/proc/cpuinfo",
    ]
    dedup: list[str] = []
    for item in items:
        norm = os.path.normpath(item)
        if norm not in dedup:
            dedup.append(norm)
    return dedup


def _extract_allowed_proxies(env: dict[str, str]) -> list[tuple[str, int]]:
    """从代理环境变量提取 (host_or_ip, port) 列表，供 audit hook 放行显式代理。"""
    proxies: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for key in _PROXY_URL_KEYS:
        raw = env.get(key)
        if not raw:
            continue
        target = raw if "://" in raw else f"http://{raw}"
        try:
            parsed = urlparse(target)
        except ValueError:
            continue
        host = (parsed.hostname or "").strip().lower()
        if not host:
            continue
        default_port = 443 if parsed.scheme == "https" else (1080 if parsed.scheme.startswith("socks") else 80)
        try:
            port = parsed.port or default_port
        except ValueError:
            continue
        pair = (host, port)
        if pair not in seen:
            seen.add(pair)
            proxies.append(pair)
        with contextlib.suppress(OSError):
            for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                if info[4]:
                    ip_pair = (str(info[4][0]).lower(), port)
                    if ip_pair not in seen:
                        seen.add(ip_pair)
                        proxies.append(ip_pair)
    return proxies


def _minimal_env(home_dir: str) -> tuple[dict[str, str], list[tuple[str, int]]]:
    env: dict[str, str] = {}
    for key in ("PATH", "LANG"):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["HOME"] = home_dir
    for key in _PROXY_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env.pop("GOOGLE_API_KEY", None)
    return env, _extract_allowed_proxies(env)


def _sandbox_runner_source() -> str:
    """沙箱内执行的引导脚本:建立 stdio JSON-RPC、安装不可逆 audit hook、运行顶层 async 用户代码。"""
    return r'''
import asyncio
import inspect
import io
import ipaddress
import json
import os
import socket
import sys
import threading
import traceback

_rpc_in = os.fdopen(os.dup(0), "rb", buffering=0)
_rpc_out = os.fdopen(os.dup(1), "wb", buffering=0)
_write_lock = threading.Lock()

_init_line = _rpc_in.readline()
if not _init_line:
    raise SystemExit(1)
_cfg = json.loads(_init_line.decode("utf-8"))

_PREFIX = _cfg["prefix"]
_CODE = _cfg["code"]
_TOOL_SPECS = _cfg["tool_specs"]
_CALLABLE_NAMES = _cfg["callable_names"]
_ALLOW_PRIVATE_NET = bool(_cfg["allow_private_net"])
_ALLOWED_PROXIES = {(str(h).lower(), int(p)) for h, p in _cfg["allowed_proxies"]}
_MAX_STDIO = int(_cfg["max_stdio_chars"])
_CPU_LIMIT = int(_cfg["cpu_limit"])
_READ_PREFIXES = tuple(os.path.normpath(p) for p in _cfg["allowed_read_prefixes"])
_TRUSTED_CALLER_PREFIXES = tuple(os.path.normpath(p) for p in _cfg["trusted_caller_prefixes"])


class _CappedStringIO(io.StringIO):
    def __init__(self, limit):
        super().__init__()
        self._limit = limit
        self._count = 0
        self._truncated = False

    def write(self, s):
        if not s:
            return 0
        s = str(s)
        remain = self._limit - self._count
        if remain <= 0:
            self._truncated = True
            return len(s)
        if len(s) > remain:
            super().write(s[:remain])
            self._count += remain
            self._truncated = True
            return len(s)
        super().write(s)
        self._count += len(s)
        return len(s)

    def get_text(self):
        text = self.getvalue()
        if self._truncated:
            text += "\n...(输出超过上限，已截断)"
        return text


def _send_frame(obj):
    raw = (_PREFIX + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with _write_lock:
        _rpc_out.write(raw)
        _rpc_out.flush()


_stdout_buf = _CappedStringIO(_MAX_STDIO)
_stderr_buf = _CappedStringIO(_MAX_STDIO)
sys.stdin = io.StringIO("")
sys.stdout = _stdout_buf
sys.stderr = _stderr_buf

_send_frame({"type": "ready"})

if sys.platform == "linux":
    try:
        import resource as _resource
        _resource.setrlimit(_resource.RLIMIT_CPU, (_CPU_LIMIT, _CPU_LIMIT))
    except (ValueError, OSError, ImportError):
        pass

_DENIED_EVENTS = frozenset({
    "subprocess.Popen",
    "os.system",
    "os.posix_spawn",
    "os.fork",
    "os.forkpty",
    "os.exec",
    "os.spawn",
    "os.startfile",
    "os.kill",
    "pty.spawn",
    "webbrowser.open",
    "ctypes.dlopen",
    "ctypes.dlsym",
    "ctypes.call_function",
    "fcntl.ioctl",
    "os.remove",
    "os.unlink",
    "os.rename",
    "os.replace",
    "os.mkdir",
    "os.rmdir",
    "os.chmod",
    "os.chown",
    "os.symlink",
    "os.link",
    "os.truncate",
    "os.chdir",
    "os.putenv",
    "os.unsetenv",
})
_WRITE_MODES = frozenset({"w", "a", "x", "+"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_LOCAL_HOSTS = frozenset({"localhost", "localhost.localdomain"})
_hook_state = threading.local()
_self_filename = __file__ if "__file__" in globals() else "<string>"


def _under_prefixes(path_str, prefixes):
    for prefix in prefixes:
        if path_str == prefix or path_str.startswith(prefix.rstrip(os.sep) + os.sep):
            return True
    return False


def _is_trusted_caller():
    frame = sys._getframe(2)
    if frame is None:
        return False
    filename = frame.f_code.co_filename or ""
    if filename == "<agent_code>":
        return False
    if filename.startswith("<frozen ") or filename == _self_filename:
        return True
    norm = os.path.normpath(os.path.abspath(filename))
    return _under_prefixes(norm, _TRUSTED_CALLER_PREFIXES)


def _norm_target_path(raw_path):
    if isinstance(raw_path, bytes):
        raw_path = raw_path.decode("utf-8", errors="surrogateescape")
    elif isinstance(raw_path, os.PathLike):
        raw_path = os.fspath(raw_path)
        if isinstance(raw_path, bytes):
            raw_path = raw_path.decode("utf-8", errors="surrogateescape")
    if not isinstance(raw_path, str):
        return None
    return os.path.normpath(os.path.realpath(raw_path))


def _check_ip_public(host):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


def _audit_hook(event, args):
    if getattr(_hook_state, "active", False):
        return
    _hook_state.active = True
    try:
        if event in _DENIED_EVENTS or event.startswith(("shutil.", "os.exec", "os.spawn")):
            raise PermissionError(f"沙箱禁止操作: {event}")

        if event == "open":
            path = args[0] if len(args) > 0 else None
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            if isinstance(mode, str) and any(ch in _WRITE_MODES for ch in mode):
                raise PermissionError("沙箱禁止写入本地文件")
            if isinstance(flags, int) and (flags & _WRITE_FLAGS):
                raise PermissionError("沙箱禁止写入本地文件")
            if not _is_trusted_caller():
                raise PermissionError("沙箱禁止访问本地文件")
            if isinstance(path, int):
                return
            norm = _norm_target_path(path)
            if norm is None or not _under_prefixes(norm, _READ_PREFIXES):
                raise PermissionError("沙箱禁止访问本地文件")
            return

        if event in ("os.listdir", "os.scandir", "glob.glob"):
            if not _is_trusted_caller():
                raise PermissionError("沙箱禁止枚举本地目录")
            if args and args[0] is not None:
                norm = _norm_target_path(args[0])
                if norm is None or not _under_prefixes(norm, _READ_PREFIXES):
                    raise PermissionError("沙箱禁止枚举本地目录")
            return

        if event == "socket.connect" and not _ALLOW_PRIVATE_NET:
            address = args[1] if len(args) > 1 else None
            if not isinstance(address, tuple):
                raise PermissionError("沙箱禁止连接本地 Unix Socket")
            host = str(address[0])
            port = int(address[1]) if len(address) > 1 else 0
            host_lower = host.lower().rstrip(".")
            if (host_lower, port) in _ALLOWED_PROXIES:
                return
            public = _check_ip_public(host)
            if public is True:
                return
            if public is False:
                raise PermissionError(f"沙箱禁止访问内网或本机地址: {host}")
            if host_lower in _LOCAL_HOSTS:
                raise PermissionError(f"沙箱禁止访问本机地址: {host}")
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError:
                return
            for info in infos:
                if info[4]:
                    resolved_host = str(info[4][0])
                    if (resolved_host.lower(), port) in _ALLOWED_PROXIES:
                        continue
                    if _check_ip_public(resolved_host) is False:
                        raise PermissionError(f"沙箱禁止访问内网或本机地址: {host} -> {resolved_host}")
    finally:
        _hook_state.active = False


sys.addaudithook(_audit_hook)


class ToolCallError(Exception):
    def __init__(self, tool, message):
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message


async def _sandbox_main():
    loop = asyncio.get_running_loop()
    pending = {}
    req_seq = 0
    created_calls = []
    in_queue = asyncio.Queue()
    reader_transport = None
    reader_task = None
    use_pipe = False

    class _LineProtocol(asyncio.Protocol):
        def __init__(self):
            self._buf = bytearray()

        def data_received(self, data):
            self._buf.extend(data)
            while True:
                idx = self._buf.find(b"\n")
                if idx < 0:
                    break
                line = bytes(self._buf[:idx])
                del self._buf[:idx + 1]
                in_queue.put_nowait(line)

        def eof_received(self):
            in_queue.put_nowait(None)
            return False

        def connection_lost(self, exc):
            in_queue.put_nowait(None)

    if os.name == "posix":
        try:
            reader_transport, _ = await loop.connect_read_pipe(_LineProtocol, _rpc_in)
            use_pipe = True
        except (NotImplementedError, OSError, ValueError):
            use_pipe = False

    if not use_pipe:
        async def _thread_reader():
            try:
                while True:
                    line = await asyncio.to_thread(_rpc_in.readline)
                    if not line:
                        in_queue.put_nowait(None)
                        break
                    in_queue.put_nowait(line.rstrip(b"\r\n"))
            except Exception:
                in_queue.put_nowait(None)

        reader_task = asyncio.create_task(_thread_reader())

    async def _dispatch_incoming():
        while True:
            line = await in_queue.get()
            if line is None:
                for fut in list(pending.values()):
                    if not fut.done():
                        fut.set_exception(ToolCallError("rpc", "宿主连接已断开"))
                pending.clear()
                break
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            if msg.get("type") == "result":
                req_id = msg.get("id")
                fut = pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    if msg.get("ok"):
                        fut.set_result(msg.get("data"))
                    else:
                        fut.set_exception(ToolCallError(str(msg.get("tool") or ""), str(msg.get("error") or "调用失败")))

    incoming_task = asyncio.create_task(_dispatch_incoming())

    def _bind_params(name, args, kwargs):
        params = dict(kwargs)
        spec = _TOOL_SPECS.get(name)
        if spec is None:
            if args:
                raise TypeError(f"未知工具 {name} 不支持位置参数，请使用关键字参数")
            return params
        if len(args) > len(spec):
            raise TypeError(f"tools.{name}() 最多接受 {len(spec)} 个位置参数，但收到了 {len(args)} 个")
        for pname, val in zip(spec, args):
            if pname in params:
                raise TypeError(f"tools.{name}() 参数 {pname} 重复传入")
            params[pname] = val
        return params

    def _make_call(name, args, kwargs):
        params = _bind_params(name, args, kwargs)
        state = {"awaited": False, "name": name}

        async def _invoke():
            nonlocal req_seq
            state["awaited"] = True
            req_seq += 1
            req_id = req_seq
            fut = loop.create_future()
            pending[req_id] = fut
            _send_frame({"type": "call", "id": req_id, "tool": name, "params": params})
            return await fut

        coro = _invoke()
        created_calls.append((state, coro))
        return coro

    class _ToolsNamespace:
        def list(self):
            return {name: list(_TOOL_SPECS.get(name, [])) for name in _CALLABLE_NAMES}

        def call(self, name, *args, **kwargs):
            return _make_call(str(name), args, kwargs)

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)

            def _wrapper(*args, **kwargs):
                return _make_call(name, args, kwargs)

            return _wrapper

        def __repr__(self):
            return f"<PTCTools callable={len(_CALLABLE_NAMES)}>"

    tools = _ToolsNamespace()
    user_ns = {
        "__name__": "__main__",
        "asyncio": asyncio,
        "tools": tools,
        "ToolCallError": ToolCallError,
    }

    try:
        compiled = compile(_CODE, "<agent_code>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        result = eval(compiled, user_ns)
        if inspect.iscoroutine(result):
            await result
    except SystemExit:
        pass
    except BaseException:
        _stderr_buf.write(traceback.format_exc())
    finally:
        for state, coro in created_calls:
            if not state["awaited"]:
                try:
                    coro.close()
                except Exception:
                    pass
                _stderr_buf.write(
                    f"\n提示: tools.{state['name']}() 返回了协程但未 await，该工具调用未执行。"
                    f"请使用 await tools.{state['name']}(...) 或 await asyncio.gather(...)。\n"
                )
        incoming_task.cancel()
        if reader_task is not None:
            reader_task.cancel()
        if reader_transport is not None:
            reader_transport.close()
        _send_frame({
            "type": "done",
            "stdout": _stdout_buf.get_text(),
            "stderr": _stderr_buf.get_text(),
        })


import ast
asyncio.run(_sandbox_main())
'''


_SANDBOX_RUNNER = _sandbox_runner_source()


def _build_bwrap_cmd(bwrap: str) -> list[str]:
    """构建最小化只读 rootfs 的 bwrap 命令(不挂载项目目录，允许公网)。"""
    cmd: list[str] = [
        bwrap,
        "--tmpfs",
        "/",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for path in ("/bin", "/sbin", "/lib", "/lib64"):
        if os.path.islink(path):
            cmd.extend(["--symlink", os.readlink(path), path])
        elif os.path.isdir(path):
            cmd.extend(["--ro-bind", path, path])
    for etc_path in _ETC_RO_PATHS:
        cmd.extend(["--ro-bind-try", etc_path, etc_path])
    for prefix in _runtime_prefixes():
        if prefix == "/usr" or prefix.startswith("/usr/"):
            continue
        cmd.extend(["--ro-bind", prefix, prefix])
    cmd.extend(
        [
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/work",
            "--chdir",
            "/work",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-user",
            "--cap-drop",
            "ALL",
            "--die-with-parent",
            "--new-session",
            sys.executable,
            "-I",
            "-u",
            "-c",
            _SANDBOX_RUNNER,
        ]
    )
    return cmd


def _build_direct_cmd() -> list[str]:
    return [sys.executable, "-I", "-u", "-c", _SANDBOX_RUNNER]


def _make_direct_preexec() -> Any:
    if sys.platform != "linux":
        return None

    def _limits() -> None:
        try:
            import resource

            resource.setrlimit(resource.RLIMIT_AS, (_MEM_LIMIT, _MEM_LIMIT))
            resource.setrlimit(resource.RLIMIT_CPU, (_CPU_LIMIT, _CPU_LIMIT))
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        except (ValueError, OSError, ImportError):
            pass

    return _limits


def _json_safe(value: Any) -> Any:
    """将工具返回值规范化为可 JSON 序列化的结构。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "model_dump"):
        with contextlib.suppress(Exception):
            return _json_safe(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _cap_text(text: str, limit: int = _MAX_STDIO_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...(输出超过上限，已截断)"


async def _kill_process(proc: asyncio.subprocess.Process) -> None:
    """安全终止子进程(POSIX 上终止整个进程组)。"""
    if proc.returncode is not None:
        return
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def aclose() -> None:
    """模块热重载/退出时终止所有残留沙箱子进程。"""
    procs = list(_ACTIVE_PROCS)
    _ACTIVE_PROCS.clear()
    if procs:
        await asyncio.gather(*(_kill_process(proc) for proc in procs), return_exceptions=True)


def _format_summary(call_counts: Counter[str], elapsed: float) -> str:
    total = sum(call_counts.values())
    if total == 0:
        return ""
    detail = ", ".join(f"{name}×{count}" for name, count in call_counts.items())
    return f"[PTC: 共调用 {total} 次工具 ({detail}), 耗时 {elapsed:.2f}s]"


def _format_final(
    stdout_text: str,
    stderr_text: str,
    call_counts: Counter[str],
    elapsed: float,
    *,
    note: str = "",
) -> str:
    parts: list[str] = []
    if stdout_text.strip():
        parts.append(stdout_text.rstrip())
    if stderr_text.strip():
        parts.append(stderr_text.rstrip())
    if note:
        parts.append(note)
    summary = _format_summary(call_counts, elapsed)
    if summary:
        parts.append(summary)
    return "\n".join(parts).strip() or "(无输出)"


class _RunResult:
    __slots__ = ("bwrap_failed_before_ready", "stdout", "stderr", "raw_stdout", "raw_stderr", "got_done")

    def __init__(self) -> None:
        self.bwrap_failed_before_ready = False
        self.stdout = ""
        self.stderr = ""
        self.raw_stdout = ""
        self.raw_stderr = ""
        self.got_done = False


async def _run_once(
    *,
    use_bwrap: bool,
    code: str,
    ctx: ToolContext,
    workdir_abs: str,
    tool_specs: dict[str, list[str]],
    callable_names: list[str],
    max_calls: int,
    max_concurrency: int,
    subcall_timeout: float,
    total_timeout: float,
    call_counts: Counter[str],
) -> _RunResult:
    result = _RunResult()
    nonce = secrets.token_hex(16)
    prefix = f"\x1e__PTC_{nonce}__"
    prefix_bytes = prefix.encode("utf-8")

    home_dir = "/work" if use_bwrap else workdir_abs
    env, allowed_proxies = _minimal_env(home_dir)
    if use_bwrap and _BWRAP_PATH:
        cmd = _build_bwrap_cmd(_BWRAP_PATH)
        cwd = None
        preexec_fn = None
    else:
        cmd = _build_direct_cmd()
        cwd = workdir_abs
        preexec_fn = _make_direct_preexec()

    init_payload = {
        "prefix": prefix,
        "code": code,
        "tool_specs": tool_specs,
        "callable_names": callable_names,
        "allow_private_net": _allow_private_net(),
        "allowed_proxies": [list(pair) for pair in allowed_proxies],
        "max_stdio_chars": _MAX_STDIO_CHARS,
        "cpu_limit": _CPU_LIMIT,
        "allowed_read_prefixes": _allowed_read_prefixes(),
        "trusted_caller_prefixes": _runtime_prefixes(),
    }

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=os.name == "posix",
        preexec_fn=preexec_fn,
        limit=_STREAM_LIMIT,
    )
    _ACTIVE_PROCS.add(proc)

    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdin = proc.stdin
    stdout = proc.stdout
    stderr = proc.stderr

    stdin_lock = asyncio.Lock()
    parallel_sem = asyncio.Semaphore(max_concurrency)
    serial_queue: asyncio.Queue[tuple[int, int, str, dict[str, Any]] | None] = asyncio.Queue()
    in_flight: set[asyncio.Task[Any]] = set()
    stray_stdout: list[str] = []
    stray_stdout_len = 0
    stray_stderr: list[str] = []
    stray_stderr_len = 0
    call_count = 0
    got_ready = False

    async def _send_result(req_id: int, tool_name: str, *, ok: bool, data: Any = None, error: str = "") -> None:
        if stdin.is_closing() or proc.returncode is not None:
            return
        frame: dict[str, Any] = {"type": "result", "id": req_id, "tool": tool_name, "ok": ok}
        if ok:
            frame["data"] = data
        else:
            frame["error"] = error
        encoded = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with stdin_lock:
            if stdin.is_closing() or proc.returncode is not None:
                return
            try:
                stdin.write(encoded)
                await stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    async def _execute_subcall(call_idx: int, req_id: int, tool_name: str, params: dict[str, Any]) -> None:
        ctx.metrics.ptc_calls += 1
        started = time.monotonic()
        raw_res = None
        try:
            raw_res = await asyncio.wait_for(
                ToolRegistry.dispatch(tool_name, params, ctx, allow_preserve=False),
                timeout=subcall_timeout,
            )
            safe_res = _json_safe(raw_res)
            serialized = json.dumps(safe_res, ensure_ascii=False)
            if len(serialized) > _MAX_RPC_RESULT_CHARS:
                err_msg = f"工具返回值过大 ({len(serialized)} 字符)，超过单次 PTC 返回上限 ({_MAX_RPC_RESULT_CHARS})"
                logger.info(
                    f"[PTC] #{call_idx}/{max_calls} {tool_name} -> too_large ({len(serialized)} chars, "
                    f"{time.monotonic() - started:.2f}s)"
                )
                await _send_result(req_id, tool_name, ok=False, error=err_msg)
                return
            logger.info(
                f"[PTC] #{call_idx}/{max_calls} {tool_name} -> ok ({len(serialized)} chars, "
                f"{time.monotonic() - started:.2f}s)"
            )
            await _send_result(req_id, tool_name, ok=True, data=safe_res)
        except TimeoutError:
            logger.info(
                f"[PTC] #{call_idx}/{max_calls} {tool_name} -> timeout ({time.monotonic() - started:.2f}s)"
            )
            await _send_result(req_id, tool_name, ok=False, error=f"工具 {tool_name} 执行超时 ({subcall_timeout:g}s)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raw_res = repr(exc)
            logger.info(
                f"[PTC] #{call_idx}/{max_calls} {tool_name} -> error {exc!r} ({time.monotonic() - started:.2f}s)"
            )
            await _send_result(req_id, tool_name, ok=False, error=repr(exc))
        finally:
            if tool_name in SEND_TOOLS:
                ctx.ptc_sends.append(clip_text(send_record(tool_name, params, raw_res), 4000))

    async def _serial_worker() -> None:
        while True:
            item = await serial_queue.get()
            if item is None:
                serial_queue.task_done()
                break
            call_idx, req_id, tool_name, params = item
            try:
                await _execute_subcall(call_idx, req_id, tool_name, params)
            finally:
                serial_queue.task_done()

    async def _parallel_wrapper(call_idx: int, req_id: int, tool_name: str, params: dict[str, Any]) -> None:
        async with parallel_sem:
            await _execute_subcall(call_idx, req_id, tool_name, params)

    async def _read_stderr() -> None:
        nonlocal stray_stderr_len
        while True:
            chunk = await stderr.read(8192)
            if not chunk:
                break
            if stray_stderr_len < _MAX_STDIO_CHARS:
                text = chunk.decode("utf-8", errors="replace")
                remain = _MAX_STDIO_CHARS - stray_stderr_len
                stray_stderr.append(text[:remain])
                stray_stderr_len += min(len(text), remain)

    async def _read_stdout_loop() -> None:
        nonlocal call_count, got_ready, stray_stdout_len
        while True:
            try:
                raw_line = await stdout.readline()
            except ValueError:
                await _send_result(0, "rpc", ok=False, error="沙箱输出单行超过协议上限")
                break
            if not raw_line:
                break
            if raw_line.startswith(prefix_bytes):
                body = raw_line[len(prefix_bytes) :].decode("utf-8", errors="replace").strip()
                try:
                    msg = json.loads(body)
                except json.JSONDecodeError:
                    continue
                mtype = msg.get("type")
                if mtype == "ready":
                    got_ready = True
                elif mtype == "call":
                    req_id = int(msg.get("id") or 0)
                    tool_name = str(msg.get("tool") or "")
                    params = msg.get("params")
                    if not isinstance(params, dict):
                        await _send_result(req_id, tool_name, ok=False, error="工具参数必须是字典对象")
                        continue
                    if tool_name == _SELF_TOOL_NAME:
                        await _send_result(
                            req_id, tool_name, ok=False, error="禁止在 run_python 中递归调用 run_python"
                        )
                        continue
                    if call_count >= max_calls:
                        await _send_result(
                            req_id,
                            tool_name,
                            ok=False,
                            error=f"已达到单次脚本最大工具调用次数上限 ({max_calls})",
                        )
                        continue
                    call_count += 1
                    call_counts[tool_name] += 1
                    reg = ToolRegistry._tools.get(tool_name)
                    if reg is not None and reg.parallel_safe:
                        task = asyncio.create_task(_parallel_wrapper(call_count, req_id, tool_name, params))
                        in_flight.add(task)
                        task.add_done_callback(in_flight.discard)
                    else:
                        serial_queue.put_nowait((call_count, req_id, tool_name, params))
                elif mtype == "done":
                    result.got_done = True
                    result.stdout = str(msg.get("stdout") or "")
                    result.stderr = str(msg.get("stderr") or "")
                    break
            else:
                if stray_stdout_len < _MAX_STDIO_CHARS:
                    text = raw_line.decode("utf-8", errors="replace")
                    remain = _MAX_STDIO_CHARS - stray_stdout_len
                    stray_stdout.append(text[:remain])
                    stray_stdout_len += min(len(text), remain)

    serial_task = asyncio.create_task(_serial_worker())
    stderr_task = asyncio.create_task(_read_stderr())
    try:
        init_bytes = (json.dumps(init_payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            stdin.write(init_bytes)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

        await asyncio.wait_for(_read_stdout_loop(), timeout=total_timeout)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stderr_task, timeout=1.0)
    finally:
        serial_task.cancel()
        stderr_task.cancel()
        for task in list(in_flight):
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await serial_task
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await stderr_task
        if in_flight:
            await asyncio.gather(*list(in_flight), return_exceptions=True)
        in_flight.clear()
        with contextlib.suppress(Exception):
            stdin.close()
        await _kill_process(proc)
        _ACTIVE_PROCS.discard(proc)

    result.raw_stdout = _cap_text("".join(stray_stdout))
    result.raw_stderr = _cap_text("".join(stray_stderr))
    if use_bwrap and not got_ready and not result.got_done and "bwrap:" in result.raw_stderr:
        result.bwrap_failed_before_ready = True
    return result


async def _execute_ptc(code: str, ctx: ToolContext) -> str:
    err = _ast_check(code)
    if err:
        return err

    total_timeout = _config_float("agent_ptc_timeout", TIMEOUT_TOTAL)
    subcall_timeout = _config_float("agent_ptc_subcall_timeout", SUBCALL_TIMEOUT)
    max_calls = _config_int("agent_ptc_max_calls", MAX_CALLS)
    max_concurrency = _config_int("agent_ptc_max_concurrency", MAX_CONCURRENCY)

    exclude = {_SELF_TOOL_NAME}
    tool_specs = ToolRegistry.ptc_tool_specs(ctx, exclude=exclude)
    callable_names = ToolRegistry.ptc_callable_names(ctx, exclude=exclude)
    call_counts: Counter[str] = Counter()
    started = time.monotonic()

    os.makedirs(WORKDIR, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="run_", dir=WORKDIR) as tempdir:
        workdir_abs = os.path.abspath(tempdir)
        use_bwrap = sys.platform == "linux" and bool(_BWRAP_PATH)
        try:
            res = await _run_once(
                use_bwrap=use_bwrap,
                code=code,
                ctx=ctx,
                workdir_abs=workdir_abs,
                tool_specs=tool_specs,
                callable_names=callable_names,
                max_calls=max_calls,
                max_concurrency=max_concurrency,
                subcall_timeout=subcall_timeout,
                total_timeout=total_timeout,
                call_counts=call_counts,
            )
            if res.bwrap_failed_before_ready:
                logger.warning(f"bwrap 启动失败，降级为直接沙箱执行: {res.raw_stderr.strip()}")
                res = await _run_once(
                    use_bwrap=False,
                    code=code,
                    ctx=ctx,
                    workdir_abs=workdir_abs,
                    tool_specs=tool_specs,
                    callable_names=callable_names,
                    max_calls=max_calls,
                    max_concurrency=max_concurrency,
                    subcall_timeout=subcall_timeout,
                    total_timeout=total_timeout,
                    call_counts=call_counts,
                )
        except TimeoutError:
            elapsed = time.monotonic() - started
            summary = _format_summary(call_counts, elapsed)
            msg = f"（执行超时，已终止进程；超时阈值 {total_timeout:g}s）"
            return f"{msg}\n{summary}" if summary else msg
        except FileNotFoundError:
            return "（无法启动沙箱进程）"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return f"（沙箱执行失败: {exc}）"

    elapsed = time.monotonic() - started
    if res.got_done:
        stdout_combined = "\n".join(part for part in (res.raw_stdout.strip(), res.stdout.strip()) if part)
        stderr_combined = "\n".join(part for part in (res.stderr.strip(), res.raw_stderr.strip()) if part)
        return _format_final(stdout_combined, stderr_combined, call_counts, elapsed)
    return _format_final(res.raw_stdout, res.raw_stderr, call_counts, elapsed)


class CodeTools(AgentToolBase):
    @tool(group="code", preserve=True, parallel_safe=False)
    async def run_python(self, ctx: ToolContext, code: str) -> str:
        """在受限沙箱中执行 Python 代码，支持公网请求与编程式工具调用(PTC)，禁止命令执行与本地文件访问。

        用法：
        - 支持顶层 `await` 与 `print(...)` 输出；仅将 `print(...)` 输出返回给模型。
        - 可通过 `await tools.<工具名>(...)`（位置/关键字参数均可）、`tools.call(name, **kwargs)`、
          `tools.list()` 调用当前可见的全部工具（仅禁止递归调用 `run_python`）。
        - 可用 `await asyncio.gather(...)` 并发编排工具；顺序敏感工具（如发消息）会自动 FIFO 串行执行并保留延迟。
        - 子工具在脚本内返回完整原始数据（不触发 ContentStore 截断）；捕获错误使用 `ToolCallError`。
        - 允许公网库：`httpx`、`aiohttp`、`requests`、`urllib`、`http`、`ssl`、`socket`（默认拦截本机/内网）。
        """
        return await _execute_ptc(code, ctx)
