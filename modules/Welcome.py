import json
import os
import random
import traceback

from hyperot import hyperogger
from hyperot.v2 import ClientAPI, MemberRole, Mention, Message, Quote, Text
from hyperot.v2.events import (
    GroupJoinRequestedEvent,
    MemberJoinedEvent,
    MemberLeftEvent,
    MemberRoleChangedEvent,
    MessageReceivedEvent,
)
from hyperot.v2.messages.segments import Segment
from hyperot_adapter_onebot.events import OneBotMemberLeftEvent
from typing_extensions import override

import ModuleClass

with open("./assets/quick.json", encoding="utf-8") as f:
    quicks = json.load(f)

_logger = hyperogger.Logger()


def _render_mention_template(template: str, user_id: str, replacements: dict[str, str] | None = None) -> Message:
    parts = template.split("<user>")
    segments: list[Segment] = []
    for idx, part in enumerate(parts):
        if replacements:
            for key, value in replacements.items():
                part = part.replace(key, value)
        if part:
            segments.append(Text(text=part))
        if idx < len(parts) - 1:
            segments.append(Mention(user_id=user_id))
    return Message(segments=segments)


async def _resolve_member_label(api: ClientAPI, gid: str, uid: str, *, in_group: bool = True) -> str:
    name: str | None = None
    if in_group:
        try:
            member_info = await api.group(gid).member(uid).profile()
            name = member_info.card or member_info.display_name
        except Exception:
            name = None
    if not name:
        try:
            user_info = await api.user(uid).profile()
            name = user_info.display_name
        except Exception:
            name = None
    return f"{name or '未知用户'}({uid})"


def _cache_path() -> str:
    return "./temps/welcome_requests.json"


def _load_cache() -> dict[str, list[str | None]]:
    """磁盘懒加载;损坏时备份原文件后重置为空。"""
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError):
        _logger.warning("加群请求缓存损坏: " + traceback.format_exc())
        try:
            if os.path.exists(_cache_path()):
                os.replace(_cache_path(), _cache_path() + ".bak")
        except OSError:
            pass
    return {}


def _save_cache(cache: dict[str, list[str | None]]) -> None:
    os.makedirs(os.path.dirname(_cache_path()) or ".", exist_ok=True)
    tmp = _cache_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _cache_path())


@ModuleClass.ModuleRegister.register(
    GroupJoinRequestedEvent,
    MemberJoinedEvent,
    MemberLeftEvent,
    MemberRoleChangedEvent,
    MessageReceivedEvent,
)
class Module(
    ModuleClass.Module[
        GroupJoinRequestedEvent | MemberJoinedEvent | MemberLeftEvent | MemberRoleChangedEvent | MessageReceivedEvent
    ]
):
    @override
    @staticmethod
    def info() -> ModuleClass.ModuleInfo:
        return ModuleClass.ModuleInfo(
            is_hidden=False,
            module_name="Welcome",
            desc="入群欢迎、退群欢送、管理员变动播报、加群请求管理",
            helps=(
                "自动回复：\n"
                "- 新成员入群：随机欢迎消息（邀请入群时附带邀请人）\n"
                "- 成员退群/被踢：随机欢送消息（被踢出时附带操作者）\n"
                "- 管理员变动：播报设为/取消管理员\n"
                "- 加群请求：自动提醒并支持审批\n"
                "- 回复加群请求消息发送 .comment 可查看验证消息\n"
                "- 回复加群请求消息发送 .approve 可通过该请求"
            ),
        )

    @override
    async def handle(self):
        gid = str(self.event.scene_id)
        if isinstance(self.event, MemberJoinedEvent):
            inviter_id = self.event.inviter_id
            if inviter_id and inviter_id != "0" and inviter_id != str(self.event.member_id):
                inviter_label = await _resolve_member_label(self.api, gid, str(inviter_id), in_group=True)
                template = str(random.choice(quicks["group_increase"]["invite"]))
                msg = _render_mention_template(template, str(self.event.member_id), {"<inviter>": inviter_label})
            else:
                template = str(random.choice(quicks["group_increase"]["approve"]))
                msg = _render_mention_template(template, str(self.event.member_id))
            await self.api.group(gid).send(msg)
        elif isinstance(self.event, MemberLeftEvent):
            if isinstance(self.event, OneBotMemberLeftEvent) and self.event.self_kicked:
                _logger.info(f"机器人被移出群 {gid}，操作者: {self.event.operator_id}")
                return
            try:
                user_label = await _resolve_member_label(self.api, gid, str(self.event.member_id), in_group=False)
                sub_type = "kick" if self.event.kicked else "leave"
                text = str(random.choice(quicks["group_decrease"][sub_type])).replace("<user>", user_label)
                if self.event.kicked:
                    operator_id = self.event.operator_id
                    if operator_id and operator_id != "0":
                        operator_label = await _resolve_member_label(self.api, gid, str(operator_id), in_group=True)
                    else:
                        operator_label = "管理员"
                    text = text.replace("<operator>", operator_label)
                await self.api.group(gid).send(Message(Text(text=text)))
            except KeyError:
                return None
        elif isinstance(self.event, MemberRoleChangedEvent):
            if self.event.new_role == MemberRole.ADMIN:
                sub_type = "set"
            elif self.event.new_role == MemberRole.MEMBER:
                sub_type = "unset"
            else:
                return
            try:
                template = str(random.choice(quicks["group_admin"][sub_type]))
            except KeyError:
                return
            await self.api.group(gid).send(_render_mention_template(template, str(self.event.member_id)))
        elif isinstance(self.event, GroupJoinRequestedEvent):
            uinfo = await self.api.user(str(self.event.user_id)).profile()
            msg = await self.api.group(gid).send(
                Message(
                    Text(
                        text=f"有新的入群请求，来自用户 {uinfo.display_name or '未知用户'}（QQ {self.event.user_id}），请尽快处理"
                    )
                )
            )
            cache = _load_cache()
            cache[str(msg.message_id)] = [self.event.comment, str(self.event.request_id)]
            _save_cache(cache)
        elif isinstance(self.event, MessageReceivedEvent):
            _id = None
            for i in self.event.message:
                if isinstance(i, Quote):
                    _id = str(i.message_id)
                    break
            if _id is not None:
                cache = _load_cache()
                if _id not in cache:
                    return
            else:
                return
            comment, flag = cache[_id]
            if ".comment" in str(self.event.message):
                if comment is None:
                    return
                await self.api.scene(self.event.scene_type, self.event.scene_id).send(
                    Message(Quote(message_id=str(self.event.message_id)), Text(text=comment))
                )
            elif ".approve" in str(self.event.message):
                if flag is None:
                    return
                await self.api.group_request(flag).approve()
                cache = _load_cache()
                del cache[_id]
                _save_cache(cache)
