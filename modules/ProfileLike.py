import asyncio
import json
import random
import time
from collections import defaultdict, deque
from datetime import date
from typing import Protocol

from hyperot.v2 import MessageReceivedEvent, SceneType, Text
from typing_extensions import override

import ModuleClass
from modules.AgentRuntime.genai_client import get_genai_client

AUTO_WINDOW_SIZE = 10
AUTO_COOLDOWN_SECONDS = 10 * 60
GEMINI_DECISION_MODEL = "gemini-decision-2"
GEMINI_DECISION_THRESHOLD = 0.80
GEMINI_DECISION_CONCURRENCY = 4
GEMINI_DECISION_DAILY_LIMIT = 500

with open("./assets/quick.json", encoding="utf-8") as f:
    _MESSAGES: dict[str, list[str]] = json.load(f)["profile_like"]

_AUTO_WINDOWS: defaultdict[tuple[str, str], deque[str]] = defaultdict(lambda: deque(maxlen=AUTO_WINDOW_SIZE))
_AUTO_COOLDOWNS: dict[tuple[str, str], float] = {}
_AUTO_PENDING: set[tuple[str, str]] = set()


class EmotionDecisionBackend(Protocol):
    async def should_trigger(self, messages: tuple[str, ...]) -> bool: ...


class KeywordEmotionBackend:
    _trigger_phrases = (
        "不想活",
        "活着没意思",
        "不想继续",
        "不想坚持",
        "彻底放弃",
        "放弃一切",
        "我放弃了",
        "算了毁灭吧",
        "我摆烂了",
        "摆烂吧",
        "躺平了",
        "没救了",
    )
    _negative_phrases = (
        "不想放弃",
        "不会放弃",
        "不能放弃",
        "别放弃",
        "不要放弃",
        "不想摆烂",
        "拒绝摆烂",
        "不想躺平",
    )

    async def should_trigger(self, messages: tuple[str, ...]) -> bool:
        for text in messages:
            normalized = "".join(text.split())
            if any(phrase in normalized for phrase in self._negative_phrases):
                continue
            if any(phrase in normalized for phrase in self._trigger_phrases):
                return True
        return False


class GeminiDecisionBackend:
    _candidates = (
        "算了",
        "不想",
        "放弃",
        "没意思",
        "没意义",
        "撑不住",
        "撑不下去",
        "坚持不下去",
        "摆烂",
        "躺平",
        "崩溃",
        "绝望",
        "没救",
        "毁灭吧",
        "自暴自弃",
        "一无是处",
        "活不下去",
    )
    _instructions = (
        "每个文本段是同一人在同一群里发的一条消息，按时间从早到晚排列。"
        "结合全部消息，尤其是最近的表述，发言者本人目前是否明显表现出自暴自弃、对自己彻底失望或失去继续生活的意愿？"
        "普通抱怨、暂时疲惫、放弃某件具体的事、玩梗、引用、劝说他人、否定这类想法或语义不明确均判为否。"
    )

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(GEMINI_DECISION_CONCURRENCY)
        self._day = date.today()
        self._requests = 0

    def _decide(self, key: str, messages: tuple[str, ...]) -> bool:
        client = get_genai_client(key, decisions=True)
        response = client.decisions.create(
            model=GEMINI_DECISION_MODEL,
            input=[{"type": "text", "text": text} for text in messages],
            questions={"self_abandonment": {"type": "noul", "instructions": self._instructions}},
        )
        answer = response.answers["self_abandonment"]
        probability = answer.noul
        return (
            answer.type == "noul"
            and type(probability) in (int, float)
            and GEMINI_DECISION_THRESHOLD <= probability <= 1
        )

    async def should_trigger(self, messages: tuple[str, ...]) -> bool:
        normalized = "\n".join("".join(text.split()) for text in messages)
        if not any(phrase in normalized for phrase in self._candidates):
            return False
        key = ModuleClass.config.others.get("gemini_key")
        if not isinstance(key, str) or not key.strip():
            return False

        async with self._slots:
            today = date.today()
            if self._day != today:
                self._day = today
                self._requests = 0
            if self._requests >= GEMINI_DECISION_DAILY_LIMIT:
                return False
            self._requests += 1
            try:
                return await asyncio.to_thread(self._decide, key.strip(), messages)
            except Exception as exc:
                ModuleClass.logger.warning(f"ProfileLike 决策失败（{type(exc).__name__}）")
                return False


def _build_emotion_backend() -> EmotionDecisionBackend:
    configured = ModuleClass.config.others.get("profile_like_emotion_backend", "gemini")
    backend_name = str(configured).strip().lower()
    if backend_name == "gemini":
        return GeminiDecisionBackend()
    if backend_name != "keyword":
        ModuleClass.logger.warning(f"ProfileLike 未实现情绪决策后端 {backend_name!r}，回退到 keyword")
    return KeywordEmotionBackend()


_EMOTION_BACKEND = _build_emotion_backend()


async def _should_auto_like(key: tuple[str, str], text: str) -> bool:
    window = _AUTO_WINDOWS[key]
    window.append(text)
    if len(window) < AUTO_WINDOW_SIZE:
        return False
    if key in _AUTO_PENDING or _AUTO_COOLDOWNS.get(key, 0.0) > time.monotonic():
        return False
    _AUTO_PENDING.add(key)
    try:
        if not await _EMOTION_BACKEND.should_trigger(tuple(window)):
            return False
    finally:
        _AUTO_PENDING.remove(key)
    _AUTO_COOLDOWNS[key] = time.monotonic() + AUTO_COOLDOWN_SECONDS
    return True


@ModuleClass.ModuleRegister.register(MessageReceivedEvent)
class ProfileLike(ModuleClass.Module[MessageReceivedEvent]):
    @override
    @staticmethod
    def info() -> ModuleClass.ModuleInfo:
        return ModuleClass.ModuleInfo(
            is_hidden=False,
            module_name="ProfileLike",
            desc="给用户的 QQ 名片点赞，并在群聊中回应明显的自暴自弃表达",
            helps=(
                "发送「赞我」给自己点赞 10 次\n"
                f"根据你在本群最近 {AUTO_WINDOW_SIZE} 条文字消息判断，检测到明显的自暴自弃表达时自动点赞 10 次\n"
                "others.profile_like_emotion_backend 默认 gemini，复用 gemini_key，设为 keyword 可使用本地判断"
            ),
        )

    @override
    async def handle(self) -> None:
        user_id = self.event.user_id
        if user_id is None or self.event.scene_type not in (SceneType.GROUP, SceneType.USER):
            return

        segments = self.event.message.segments
        text = "".join(segment.text for segment in segments if isinstance(segment, Text)).strip()
        manual = text == "赞我" and all(isinstance(segment, Text) for segment in segments)
        if not manual:
            if self.event.scene_type != SceneType.GROUP or not text:
                return
            if not await _should_auto_like((self.event.scene_id, user_id), text):
                return

        try:
            await self.api.raw("send_like", {"user_id": user_id, "times": 10})
        except Exception:
            if not manual:
                return
            outcome = "manual_failure"
        else:
            outcome = "manual_success" if manual else "auto_success"
        await self.api.scene(self.event.scene_type, self.event.scene_id).send(random.choice(_MESSAGES[outcome]))
