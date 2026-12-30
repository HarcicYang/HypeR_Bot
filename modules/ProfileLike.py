import asyncio
import json
import random
import re
import time
from collections import defaultdict, deque
from datetime import date
from typing import Protocol

from hyperot.v2 import MessageReceivedEvent, SceneType, Text
from typing_extensions import override

import ModuleClass
from modules.AgentRuntime.genai_client import get_genai_client

AUTO_MIN_WINDOW_SIZE = 3
AUTO_WINDOW_SIZE = 10
AUTO_COOLDOWN_SECONDS = 24 * 60 * 60
GEMINI_DECISION_MODEL = "gemini-decision-2"
GEMINI_DECISION_THRESHOLD = 0.80
GEMINI_DECISION_CONCURRENCY = 4
GEMINI_DECISION_DAILY_LIMIT = 100000

with open("./assets/quick.json", encoding="utf-8") as f:
    _MESSAGES: dict[str, list[str]] = json.load(f)["profile_like"]

_AUTO_WINDOWS: defaultdict[tuple[str, str], deque[str]] = defaultdict(lambda: deque(maxlen=AUTO_WINDOW_SIZE))
_AUTO_COOLDOWNS: dict[tuple[str, str], float] = {}
_AUTO_PENDING: set[tuple[str, str]] = set()


class EmotionDecisionBackend(Protocol):
    async def should_trigger(self, messages: tuple[str, ...]) -> bool: ...


_PUNCTUATION_RE = re.compile(r"[\s，。！？、；：“”‘’（）()\[\]【】,.!?;:\"'`~—…·\-]+")


def _normalize_text(text: str) -> str:
    return _PUNCTUATION_RE.sub("", text).lower()


class KeywordEmotionBackend:
    _trigger_phrases = (
        # 厌世 / 绝望口语
        "不想活",
        "想死",
        "活不下去",
        "活着好累",
        "活着没意思",
        "活着干嘛",
        "不想醒来",
        "想消失",
        "消失算了",
        "想重开",
        "重开算了",
        "毁灭吧",
        "好绝望",
        "绝望了",
        "没希望了",
        "看不到头",
        # 崩溃 / 难受 / 心累口语
        "撑不住",
        "扛不住",
        "坚持不下去了",
        "受不了了",
        "崩溃",
        "心态崩了",
        "绷不住了",
        "破防了",
        "快疯了",
        "要碎了",
        "碎掉了",
        "好想哭",
        "快哭了",
        "越想越委屈",
        "越想越难受",
        "心里好难受",
        "好心累",
        "好无力",
        "好窒息",
        "好压抑",
        "好内耗",
        "玉玉了",
        "太难了",
        # 自我否定 / 放弃口语
        "没救了",
        "完蛋了",
        "啥也干不成",
        "什么都做不好",
        "我是废物",
        "好废",
        "真废",
        "好没用",
        "真没用",
        "好讨厌自己",
        "好恨自己",
        "好失败",
        "又搞砸了",
        "没人在乎我",
        "没人懂我",
        "算了吧",
        "摆烂算了",
    )

    _trigger_regex = re.compile(r"(?<![a-z])emo(?![a-z])")

    _negative_phrases = (
        "开玩笑",
        "玩梗",
        "别难过",
        "别难受",
        "别放弃",
        "别哭",
        "别这样",
        "别emo",
        "没事的",
        "会好的",
        "加油",
    )

    async def should_trigger(self, messages: tuple[str, ...]) -> bool:
        if not messages:
            return False
        normalized = _normalize_text(messages[-1])
        if not normalized or any(phrase in normalized for phrase in self._negative_phrases):
            return False
        return any(phrase in normalized for phrase in self._trigger_phrases) or bool(
            self._trigger_regex.search(normalized)
        )


class GeminiDecisionBackend:
    _candidates = (
        # 绝望 / 厌世
        "不想活",
        "想死",
        "活着",
        "重开",
        "毁灭",
        "消失",
        "绝望",
        "没希望",
        "看不到头",
        # 崩溃 / 痛苦 / 难受
        "崩",
        "破防",
        "碎",
        "裂开",
        "麻了",
        "寄",
        "完蛋",
        "完了",
        "没救",
        "撑不住",
        "扛不住",
        "顶不住",
        "受不了",
        "忍不了",
        "坚持不住",
        "坚持不下",
        "难受",
        "难过",
        "伤心",
        "委屈",
        "哭",
        "痛",
        "惨",
        "压抑",
        "窒息",
        "煎熬",
        "无力",
        "迷茫",
        "空虚",
        "孤独",
        "孤单",
        "焦虑",
        "内耗",
        "抑郁",
        "玉玉",
        "郁闷",
        "好累",
        "心累",
        "太累",
        "累了",
        "累死",
        "好烦",
        "烦死",
        "快疯",
        "逼疯",
        "受够",
        "救命",
        "太难了",
        "糟透",
        # 放弃 / 自我否定
        "算了",
        "放弃",
        "摆烂",
        "躺平",
        "没意思",
        "没意义",
        "没劲",
        "白费",
        "不想干",
        "不想做",
        "不想学",
        "废",
        "没用",
        "垃圾",
        "蠢",
        "笨",
        "菜",
        "小丑",
        "失败",
        "挫败",
        "搞砸",
        "弄砸",
        "拖后腿",
        "多余",
        "配不上",
        "自卑",
        "讨厌自己",
        "恨自己",
        "怪我",
        "我的错",
        "对不起",
        "没人懂",
        "没人在乎",
    )
    _candidate_regex = re.compile(r"(?<![a-z])(?:emo|remake)(?![a-z])")
    _instructions = (
        "每个文本段是同一人在同一群里发的一条消息，按时间从早到晚排列。"
        "结合上下文尤其是最近几条消息，判断发言者本人当前是否明显处于绝望、崩溃、情绪低落、无助或自我否定的状态，适合给一点鼓励和安慰。"
        "以下情况判为否："
        "1. 明显是在轻松玩梗、口嗨、反讽或开玩笑，实际上并无低落情绪；"
        "2. 只是顺口吐槽一下小事、单纯犯困或身体劳累，没有明显的情绪沮丧或崩溃感；"
        "3. 引用歌词/台词、转述他人或安慰劝说他人；"
        "4. 前面虽有低落表述但现在已明显好转、话题切回轻松日常。"
    )

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(GEMINI_DECISION_CONCURRENCY)
        self._day = date.today()
        self._requests = 0

    @classmethod
    def _has_candidate(cls, messages: tuple[str, ...]) -> bool:
        for text in messages:
            normalized = _normalize_text(text)
            if not normalized:
                continue
            if any(phrase in normalized for phrase in cls._candidates):
                return True
            if cls._candidate_regex.search(normalized):
                return True
        return False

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
        if not self._has_candidate(messages):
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
    if len(window) < AUTO_MIN_WINDOW_SIZE:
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
            desc="给用户的 QQ 名片点赞，并在群聊中鼓励明显情绪低落或崩溃的人",
            helps=(
                "发送「赞我」给自己点赞 10 次\n"
                f"根据你在本群最近 {AUTO_MIN_WINDOW_SIZE}-{AUTO_WINDOW_SIZE} 条文字消息判断，检测到明显情绪低落或崩溃时自动点赞 10 次，"
                f"每人在本群每 {AUTO_COOLDOWN_SECONDS // 3600} 小时最多自动触发一次\n"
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
