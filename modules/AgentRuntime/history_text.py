"""Readable conversation records for automatic summaries and profile switches."""

import json
import re
from collections.abc import Iterator
from typing import Any

from modules.AgentRuntime.event_text import event_lines

SEND_TOOLS = {"send_group_msg", "send_private_msg", "collected_send", "sticker_send"}


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 5:
        return text[-limit:] if limit > 0 else ""
    head = (limit - 5) // 2
    return text[:head] + "\n...\n" + text[-(limit - 5 - head) :]


def _segments(message: Any) -> str:
    if not isinstance(message, list):
        return str(message or "")
    parts: list[str] = []
    for segment in message:
        if not isinstance(segment, dict):
            continue
        match segment.get("seg"):
            case "text":
                parts.append(str(segment.get("text") or ""))
            case "at":
                parts.append(f"@{segment.get('qq')} ")
            case "reply":
                parts.append(f"[回复 #{segment.get('id')}]")
            case "image":
                parts.append("[图片]")
    return "".join(parts)


def send_record(name: str, params: dict[str, Any], result: str | None) -> str:
    if result is None or result == "未完成":
        status = "未完成"
    elif re.match(r"(?:(?:群消息|私聊消息|合并转发)?发送成功|表情包 #\d+ 已发送)", result):
        status = "已发送"
    else:
        status = "发送失败"
    target = ""
    if params.get("group_id") is not None:
        target = f" 群 {params['group_id']}"
    elif params.get("user_id") is not None:
        target = f" 私聊 {params['user_id']}"
    if name == "sticker_send":
        body = f"表情包 #{params.get('sticker_id')}"
    elif name == "collected_send" and isinstance(params.get("nodes"), list):
        nodes = []
        for node in params["nodes"]:
            if isinstance(node, dict):
                sender = f"{node['user_id']}: " if node.get("user_id") else ""
                nodes.append(sender + _segments(node.get("message")))
        body = "合并转发 " + " | ".join(nodes)
    elif name == "collected_send":
        body = "合并转发 " + _segments(params.get("message"))
    else:
        body = _segments(params.get("message"))
    return f"机器人[{status}{target}] {body}"


def _call_params(function: dict[str, Any]) -> dict[str, Any]:
    value = function.get("arguments")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _call_lines(function: dict[str, Any], result: dict[str, Any] | None) -> Iterator[str]:
    name = function.get("name") or "?"
    content = str(result.get("content") or "") if result is not None else None
    if name in SEND_TOOLS:
        yield send_record(name, _call_params(function), content)
    elif name == "task_add":
        yield f"待办 task_add: {_call_params(function).get('content')} → {content or '未完成'}"
    elif result is None:
        yield f"工具 {name} 未完成"
    else:
        if name == "run_python":
            yield from result.get("ptc_sends", [])
        yield f"工具 {name} 返回: {content}"


def _turn_lines(turn: list[dict[str, Any]]) -> Iterator[str]:
    pending: dict[str, dict[str, Any]] = {}
    for item in turn:
        role = item.get("role")
        content = item.get("content") or ""
        if role == "user":
            for line in event_lines(content):
                yield "user: " + line
        elif role == "assistant":
            for function in pending.values():
                yield from _call_lines(function, None)
            pending.clear()
            if content and content != "{}":
                yield f"assistant: {content}"
            for call in item.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict):
                    pending[str(call.get("id") or "")] = function
        elif role == "tool":
            function = pending.pop(str(item.get("tool_call_id") or ""), {"name": item.get("name")})
            yield from _call_lines(function, item)
    for function in pending.values():
        yield from _call_lines(function, None)


def summary_blocks(turns: list[list[dict[str, Any]]], line_limit: int) -> Iterator[list[str]]:
    for turn in turns:
        lines = [clip_text(re.sub(r"\s+", " ", line).strip(), line_limit) for line in _turn_lines(turn)]
        if lines:
            yield lines


def recent_history(turns: list[list[dict[str, Any]]], budget: int) -> str:
    selected: list[str] = []
    for lines in summary_blocks(list(reversed(turns)), min(1200, budget)):
        block = "\n".join(lines)
        if len(block) > budget:
            if selected:
                break
            important = [line for line in lines if not line.startswith("工具 ")]
            if important:
                lines = important
            last_user = max((index for index, line in enumerate(lines) if line.startswith("user: ")), default=0)
            recent = lines[last_user:]
            if sum(map(len, recent)) + len(recent) - 1 > budget:
                per_line = max(1, (budget + 1) // len(recent) - 1)
                recent = [clip_text(line, per_line) for line in recent]
            for line in reversed(lines[:last_user] + recent):
                if len(line) > budget:
                    break
                selected.append(line)
                budget -= len(line) + 1
            break
        selected.append(block)
        budget -= len(block) + 1
        if budget <= 0:
            break
    return "\n".join(reversed(selected))
