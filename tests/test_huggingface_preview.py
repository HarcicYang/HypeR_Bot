import contextlib
import json
import os
import tempfile
import unittest
from io import BytesIO
from unittest.mock import AsyncMock, Mock, patch

from cfgr.manager import Serializers
from hyperot import configurator
from PIL import Image
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from hyperot.v2 import Message, SceneType, Text  # noqa: E402
from hyperot.v2.events import MessageReceivedEvent  # noqa: E402
from hyperot_adapter_onebot.segments import OneBotJson  # noqa: E402

from modules import WebsiteServices as website_module  # noqa: E402


def make_event(text: str) -> Mock:
    event = Mock(spec=MessageReceivedEvent)
    event.scene_type = SceneType.GROUP
    event.scene_id = "12345"
    event.user_id = "67890"
    event.message = Message(Text(text=text))
    return event


def make_png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (80, 160, 240)).save(buffer, format="PNG")
    return buffer.getvalue()


class HuggingFacePreviewTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        website_module._LAST_PARSED.clear()
        website_module._EVENT_TEXT_CACHE.clear()

    async def test_parses_supported_og_card_types(self) -> None:
        cases = [
            (
                "https://huggingface.co/openai/whisper-large-v3",
                "models",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/models/openai/whisper-large-v3.png",
                "https://huggingface.co/openai/whisper-large-v3",
            ),
            (
                "https://huggingface.co/datasets/nyu-visionx/cambrian-10m",
                "datasets",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/datasets/nyu-visionx/cambrian-10m.png",
                "https://huggingface.co/datasets/nyu-visionx/cambrian-10m",
            ),
            (
                "https://huggingface.co/spaces/black-forest-labs/FLUX.1-schnell",
                "spaces",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/spaces/black-forest-labs/FLUX.1-schnell.png",
                "https://huggingface.co/spaces/black-forest-labs/FLUX.1-schnell",
            ),
            (
                "https://huggingface.co/openai/whisper-large-v3/discussions/188",
                "models",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/models/openai/whisper-large-v3/discussions/188.png",
                "https://huggingface.co/openai/whisper-large-v3/discussions/188",
            ),
            (
                "https://huggingface.co/papers/2307.09288#abstract",
                "papers",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/papers/2307.09288/gradient.png",
                "https://huggingface.co/papers/2307.09288",
            ),
            (
                "https://huggingface.co/openai",
                "users",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/openai.png",
                "https://huggingface.co/openai",
            ),
            (
                "https://huggingface.co/organizations/openai",
                "users",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/openai.png",
                "https://huggingface.co/organizations/openai",
            ),
            (
                "https://huggingface.co/learn/llm-course/chapter1/1",
                "learn",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/learn/llm-course/chapter1/1.png",
                "https://huggingface.co/learn/llm-course/chapter1/1",
            ),
            (
                "https://hf.co/openai/whisper-large-v3",
                "models",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/models/openai/whisper-large-v3.png",
                "https://huggingface.co/openai/whisper-large-v3",
            ),
        ]
        for url, kind, og_url, page_url in cases:
            with self.subTest(url=url):
                view = website_module.HuggingFaceView(url)
                self.assertEqual(view.kind, kind)
                self.assertEqual(view.page_url, page_url)
                self.assertEqual(await view.head(), og_url)

        for url in ("https://huggingface.co/models", "https://huggingface.co/pricing"):
            with self.subTest(url=url):
                self.assertIsNone(website_module.HuggingFaceView(url).kind)

    async def test_resolves_og_image_from_page_meta(self) -> None:
        cases = [
            (
                "https://huggingface.co/collections/mistralai/mistral-5",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/collections/"
                "mistralai/mistral-5-6b23ee2603ae49269d2d1937.png",
            ),
            (
                "https://huggingface.co/docs/transformers/v4.57.1/en/model_doc/llama",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/docs/transformers/model_doc/llama.png",
            ),
            (
                "https://huggingface.co/blog/transformersjs-v3",
                "https://huggingface.co/blog/assets/transformersjs-v3/thumbnail.png",
            ),
            (
                "https://huggingface.co/learn/agents-course",
                "https://cdn-thumbnails.huggingface.co/social-thumbnails/learn/agents-course/unit0/introduction.png",
            ),
        ]
        for url, thumbnail in cases:
            with self.subTest(url=url):
                view = website_module.HuggingFaceView(url)
                with patch.object(website_module, "_fetch_hf_og_image", AsyncMock(return_value=thumbnail)) as fetch:
                    self.assertEqual(await view.head(), thumbnail)
                    fetch.assert_awaited_once_with(url)

    async def test_sends_og_card_and_screenshot(self) -> None:
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("https://huggingface.co/openai/whisper-large-v3")

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            contextlib.chdir(temp_dir),
            patch.object(website_module, "_schedule_cleanup_stale_temps"),
            patch.object(website_module, "get_bv", AsyncMock(return_value=None)),
            patch.object(website_module, "screenshot_url", AsyncMock(return_value=make_png())) as screenshot,
            patch.object(website_module, "_rate_limited", return_value=False),
            patch.object(website_module, "_mark_parsed") as mark,
        ):
            await website_module.Module(client, event).handle()
            self.assertEqual(os.listdir(os.path.join(temp_dir, "temps")), [])

        screenshot.assert_awaited_once_with("https://huggingface.co/openai/whisper-large-v3")
        self.assertEqual(scene.send.await_count, 2)
        first = scene.send.await_args_list[0].args[0].segments[0]
        second = scene.send.await_args_list[1].args[0].segments[0]
        self.assertEqual(
            first.source,
            "https://cdn-thumbnails.huggingface.co/social-thumbnails/models/openai/whisper-large-v3.png",
        )
        self.assertTrue(second.source.startswith("file://"))
        self.assertTrue(second.source.endswith(".png"))
        mark.assert_called_once_with(12345, "huggingface:models:openai/whisper-large-v3")

    async def test_filter_recognizes_hf_text_and_json_segment(self) -> None:
        text_event = make_event("看看 https://huggingface.co/openai/whisper-large-v3")
        self.assertTrue(website_module.Module.filter(text_event, [MessageReceivedEvent]))

        payload = json.dumps({"meta": {"url": "https://hf.co/openai/whisper-large-v3"}})
        json_event = make_event("")
        json_event.message = Message(OneBotJson(payload=payload))
        self.assertTrue(website_module.Module.filter(json_event, [MessageReceivedEvent]))
