"""Read stored QQ event batches without reconstructing adapter objects."""

import ast
import json
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from modules.AgentRuntime.collector import TRUNCATED_MARK

_STRING = r"""(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
_FIELD = re.compile(
    r"\b(?:OneBot)?(?P<segment>Text|Image|Quote|Mention)\((?:text|source|message_id|user_id)="
    rf"(?P<argument>{_STRING}|-?\d+)"
    rf"|\b(?P<key>user_id|message_id|nick_name|display_name)=(?P<value>{_STRING}|-?\d+)"
    rf"|{_STRING}"
)
_TIMESTAMP = re.compile(r"\btimestamp=datetime\.datetime\((\d+(?:,\s*\d+){4,6})")
_EVENT = re.compile(r"^\w+Event\(")


def _unquote(value: str) -> str:
    if value[0] not in "\"'":
        return value
    if "\\" not in value:
        return value[1:-1]
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return value[1:-1]


def batch_from_content(content: str) -> list[Any] | None:
    try:
        wrapper = json.loads(content)
        if isinstance(wrapper, dict) and isinstance(wrapper.get("event"), dict):
            wrapper = wrapper["event"]
        if isinstance(wrapper, dict) and "payload" in wrapper:
            wrapper = wrapper["payload"]
            if isinstance(wrapper, str):
                if not wrapper.lstrip().startswith(("[", "{")):
                    return [wrapper]
                wrapper = json.loads(wrapper)
    except (ValueError, RecursionError):
        return None
    if isinstance(wrapper, dict) and wrapper.get("compressed"):
        return [wrapper]
    return wrapper if isinstance(wrapper, list) else None


def image_sources(event: str) -> Iterator[str]:
    if "Image(source=" in event:
        for match in _FIELD.finditer(event):
            if match["segment"] == "Image":
                yield _unquote(match["argument"])


def _message_text(event: str, query: bool) -> str:
    fields: dict[str, str] = {}
    parts: list[str] = []
    for match in _FIELD.finditer(event):
        kind = match["segment"]
        if kind == "Text":
            parts.append(_unquote(match["argument"]))
        elif query:
            continue
        elif kind == "Quote":
            parts.append(f"[回复 #{_unquote(match['argument'])}]")
        elif kind == "Mention":
            parts.append("@" + _unquote(match["argument"]) + " ")
        elif kind == "Image":
            parts.append("[图片]")
        elif match["key"]:
            fields.setdefault(match["key"], _unquote(match["value"]))

    body = "".join(parts).strip()
    if query:
        return body
    labels: list[str] = []
    stamp = _TIMESTAMP.search(event)
    if stamp:
        try:
            values = [int(value) for value in stamp[1].split(",")]
            year, month, day, hour, minute = values[:5]
            second = values[5] if len(values) > 5 else 0
            labels.append(datetime(year, month, day, hour, minute, second).isoformat(sep=" "))
        except ValueError:
            pass
    name = fields.get("display_name") or fields.get("nick_name")
    if name:
        labels.append(name)
    if "user_id" in fields:
        labels.append(f"QQ {fields['user_id']}")
    if "message_id" in fields:
        labels.append(f"#{fields['message_id']}")
    return " ".join([*labels, body or "[非文本消息]"])


def event_lines(value: Any, *, query: bool = False) -> Iterator[str]:
    if isinstance(value, list):
        for entry in value:
            yield from event_lines(entry, query=query)
    elif isinstance(value, dict):
        if value.get("compressed"):
            lines = str(value.get("summary") or "").splitlines()
            if lines and lines[0] == TRUNCATED_MARK:
                lines.pop(0)
                if lines and not _EVENT.match(lines[0]) and "raw_message=" in lines[0]:
                    lines.pop(0)
            for line in lines:
                yield from event_lines(line, query=query)
        elif "event" in value:
            yield from event_lines(value["event"], query=query)
        elif "payload" in value:
            yield from event_lines(value["payload"], query=query)
        elif not query:
            yield json.dumps(value, ensure_ascii=False)
    elif isinstance(value, str) and (text := value.strip()):
        if text.startswith(("{", "[")):
            batch = batch_from_content(text)
            if batch is not None:
                yield from event_lines(batch, query=query)
                return
        if "Message(segments=" in text or re.match(r"^(?:OneBot)?(?:Text|Image|Quote|Mention)\(", text):
            body = _message_text(text, query)
            if body:
                yield body
        elif not query or not _EVENT.match(text):
            yield text
