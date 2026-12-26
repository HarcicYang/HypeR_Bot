import json
import tempfile
import unittest
from io import BytesIO
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

from cfgr.manager import Serializers
from hyperot import configurator
from PIL import Image
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from modules.AgentTools import deepseek_web, search_tools, webpage_tools  # noqa: E402
from modules.AgentTools.registry import ToolContext  # noqa: E402
from modules.AgentTools.search_tools import SearchTools  # noqa: E402
from modules.AgentTools.webpage_tools import WebpageTools  # noqa: E402


class DeepSeekWebToolTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self.ctx = cast(ToolContext, cast(Any, object()))

    async def test_web_search_uses_deepseek_without_fallback(self) -> None:
        results = [
            {
                "title": "Example",
                "url": "https://example.com",
                "summary": "DeepSeek result",
            }
        ]
        with (
            patch.object(deepseek_web, "search", AsyncMock(return_value=results)) as deepseek_search,
            patch.object(search_tools, "_do_search") as fallback,
        ):
            result = await SearchTools().web_search(self.ctx, "example")

        self.assertIn("Example", result)
        deepseek_search.assert_awaited_once_with(
            self.ctx,
            "example",
            5,
            search_type="text",
            original_question="",
            include_content=False,
            image_url="",
            image_base64="",
            image_region=None,
        )
        fallback.assert_not_called()

    async def test_web_search_forwards_text_options_and_formats_metadata(self) -> None:
        results = [
            {
                "title": "Fresh result",
                "url": "https://example.com/fresh",
                "summary": "Short model summary",
                "content": "Full page content",
                "site_name": "Example News",
                "date": "2026-12-25T08:00:00+08:00",
                "authority": 3,
                "rerank_score": 2.4,
            }
        ]
        with (
            patch.object(deepseek_web, "search", AsyncMock(return_value=results)) as deepseek_search,
            patch.object(search_tools, "_do_search") as fallback,
        ):
            result = await SearchTools().web_search(
                self.ctx,
                "example",
                max_results=99,
                original_question="What changed today?",
                include_content=True,
            )

        self.assertIn("Example News", result)
        self.assertIn("权威度: 3/4", result)
        self.assertIn("相关度: 2.40", result)
        self.assertIn("Full page content", result)
        deepseek_search.assert_awaited_once_with(
            self.ctx,
            "example",
            50,
            search_type="text",
            original_question="What changed today?",
            include_content=True,
            image_url="",
            image_base64="",
            image_region=None,
        )
        fallback.assert_not_called()

    async def test_web_search_empty_result_does_not_fallback(self) -> None:
        with (
            patch.object(deepseek_web, "search", AsyncMock(return_value=[])),
            patch.object(search_tools, "_do_search") as fallback,
        ):
            result = await SearchTools().web_search(self.ctx, "missing")

        self.assertEqual(result, "没有找到与「missing」相关的结果")
        fallback.assert_not_called()

    async def test_web_search_falls_back_when_deepseek_unavailable(self) -> None:
        fallback_results = [
            {
                "title": "Fallback",
                "href": "https://fallback.example",
                "body": "Fallback result",
            }
        ]
        with (
            patch.object(
                deepseek_web,
                "search",
                AsyncMock(side_effect=deepseek_web.DeepSeekWebUnavailable("service down")),
            ),
            patch.object(search_tools, "_do_search", Mock(return_value=fallback_results)) as fallback,
        ):
            result = await SearchTools().web_search(self.ctx, "example")

        self.assertIn("Fallback", result)
        fallback.assert_called_once()

    async def test_web_search_formats_image_results_without_fallback(self) -> None:
        results = [
            {
                "title": "Poster",
                "url": "https://example.com/page",
                "summary": "A matching poster",
                "image": {
                    "url": "https://example.com/image",
                    "thumbnail_url": "https://example.com/thumb",
                    "image_alt": "Release poster",
                },
                "site_name": "Example",
                "authority": 2,
                "rerank_score": 2.1,
            }
        ]
        with (
            patch.object(deepseek_web, "search", AsyncMock(return_value=results)) as deepseek_search,
            patch.object(search_tools, "_do_search") as fallback,
        ):
            result = await SearchTools().web_search(
                self.ctx,
                "same style",
                search_type="image_to_image",
                image_url="https://example.com/input.png",
            )

        self.assertIn("https://example.com/image", result)
        self.assertIn("https://example.com/page", result)
        self.assertIn("Release poster", result)
        deepseek_search.assert_awaited_once_with(
            self.ctx,
            "same style",
            5,
            search_type="image_to_image",
            original_question="",
            include_content=False,
            image_url="https://example.com/input.png",
            image_base64="",
            image_region=None,
        )
        fallback.assert_not_called()

    async def test_image_search_failure_does_not_fall_back(self) -> None:
        with (
            patch.object(
                deepseek_web,
                "search",
                AsyncMock(side_effect=deepseek_web.DeepSeekWebUnavailable("service down")),
            ),
            patch.object(search_tools, "_do_search") as fallback,
        ):
            result = await SearchTools().web_search(self.ctx, "poster", search_type="text_to_image")

        self.assertIn("搜索失败", result)
        self.assertIn("DeepSeek Search 不可用", result)
        fallback.assert_not_called()

    async def test_read_webpage_uses_deepseek_before_local_chain(self) -> None:
        with (
            patch.object(webpage_tools, "_check_public_url", AsyncMock()),
            patch.object(
                deepseek_web, "fetch", AsyncMock(return_value=("Title", "DeepSeek content"))
            ) as deepseek_fetch,
            patch.object(webpage_tools, "_fetch_static", AsyncMock()) as static_fetch,
        ):
            result = await WebpageTools().read_webpage(self.ctx, "https://example.com/article")

        self.assertIn("读取方式：DeepSeek Fetch", result)
        self.assertIn("DeepSeek content", result)
        deepseek_fetch.assert_awaited_once_with(self.ctx, "https://example.com/article")
        static_fetch.assert_not_awaited()

    async def test_read_webpage_falls_back_when_deepseek_unavailable(self) -> None:
        with (
            patch.object(webpage_tools, "_check_public_url", AsyncMock()),
            patch.object(
                deepseek_web,
                "fetch",
                AsyncMock(side_effect=deepseek_web.DeepSeekWebUnavailable("service down")),
            ),
            patch.object(webpage_tools, "_fetch_static", AsyncMock(return_value=None)) as static_fetch,
            patch.object(webpage_tools, "_jina_read", AsyncMock(return_value=None)),
        ):
            result = await WebpageTools().read_webpage(self.ctx, "https://example.com/article")

        self.assertIn("网页阅读失败", result)
        static_fetch.assert_awaited_once_with("https://example.com/article")

    async def test_read_webpage_uses_jina_after_local_sources_fail(self) -> None:
        with (
            patch.object(webpage_tools, "_check_public_url", AsyncMock()),
            patch.object(
                deepseek_web,
                "fetch",
                AsyncMock(side_effect=deepseek_web.DeepSeekWebUnavailable("service down")),
            ),
            patch.object(webpage_tools, "_fetch_static", AsyncMock(return_value=None)),
            patch.object(webpage_tools, "_jina_read", AsyncMock(return_value="Jina content")) as jina_read,
        ):
            result = await WebpageTools().read_webpage(self.ctx, "https://example.com/article")

        self.assertIn("读取方式：Jina Reader", result)
        self.assertIn("Jina content", result)
        jina_read.assert_awaited_once_with("https://example.com/article")

    async def test_render_html_uses_browserless(self) -> None:
        with BytesIO() as buffer:
            Image.new("RGB", (720, 480)).save(buffer, "PNG")
            png = buffer.getvalue()
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(webpage_tools, "RENDER_DIR", temp_dir),
                patch.object(webpage_tools, "screenshot_html", AsyncMock(return_value=png)) as screenshot,
            ):
                result = await WebpageTools().render_html(
                    self.ctx,
                    "<h1>Example</h1>",
                    width=720,
                    height=480,
                    full_page=True,
                    wait_ms=1_200,
                )

            payload = json.loads(result)
            self.assertEqual((payload["width"], payload["height"]), (720, 480))
            self.assertFalse(payload["truncated"])
            self.assertTrue(payload["file"].startswith(temp_dir))
        screenshot.assert_awaited_once_with(
            "<h1>Example</h1>",
            width=720,
            height=480,
            full_page=True,
            wait_ms=1_200,
        )

    async def test_deepseek_search_empty_results_are_valid(self) -> None:
        with patch.object(deepseek_web, "_post", AsyncMock(return_value={"results": []})) as post:
            result = await deepseek_web.search(self.ctx, "missing", 5)

        self.assertEqual(result, [])
        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_SEARCH_PATH,
            {"query": "missing", "count": 5, "need_content": False},
            deepseek_web.DEEPSEEK_SEARCH_TIMEOUT,
        )

    async def test_deepseek_search_supports_text_options(self) -> None:
        with patch.object(deepseek_web, "_post", AsyncMock(return_value={"results": []})) as post:
            await deepseek_web.search(
                self.ctx,
                "DeepSeek release",
                50,
                original_question="What did DeepSeek release today?",
                include_content=True,
            )

        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_SEARCH_PATH,
            {
                "query": "DeepSeek release",
                "count": 50,
                "need_content": True,
                "ori_question": "What did DeepSeek release today?",
            },
            deepseek_web.DEEPSEEK_SEARCH_TIMEOUT,
        )

    async def test_deepseek_search_supports_text_to_image(self) -> None:
        with patch.object(deepseek_web, "_post", AsyncMock(return_value={"results": []})) as post:
            await deepseek_web.search(self.ctx, "DeepSeek poster", 3, search_type="text_to_image")

        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_SEARCH_PATH,
            {"type": "text_to_image", "query": "DeepSeek poster", "count": 3, "need_content": False},
            deepseek_web.DEEPSEEK_IMAGE_SEARCH_TIMEOUT,
        )

    async def test_deepseek_search_supports_image_to_image_with_region(self) -> None:
        with patch.object(deepseek_web, "_post", AsyncMock(return_value={"results": []})) as post:
            await deepseek_web.search(
                self.ctx,
                "same style",
                4,
                search_type="image_to_image",
                image_url="https://example.com/input.png",
                image_region={"x_min": 0.1, "y_min": 0.2, "x_max": 0.9, "y_max": 0.8},
            )

        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_SEARCH_PATH,
            {
                "type": "image_to_image",
                "image": {
                    "url": "https://example.com/input.png",
                    "region": {"x_min": 0.1, "y_min": 0.2, "x_max": 0.9, "y_max": 0.8},
                },
                "query": "same style",
                "count": 4,
                "need_content": False,
            },
            deepseek_web.DEEPSEEK_IMAGE_SEARCH_TIMEOUT,
        )

    async def test_deepseek_search_normalizes_base64_and_rejects_invalid_images(self) -> None:
        with patch.object(deepseek_web, "_post", AsyncMock(return_value={"results": []})) as post:
            await deepseek_web.search(
                self.ctx,
                "",
                1,
                search_type="image_to_image",
                image_base64="data:image/png;base64,QUJD",
            )

        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_SEARCH_PATH,
            {
                "type": "image_to_image",
                "image": {"base64": "QUJD"},
                "count": 1,
                "need_content": False,
            },
            deepseek_web.DEEPSEEK_IMAGE_SEARCH_TIMEOUT,
        )

        with (
            patch.object(deepseek_web, "_post", AsyncMock()) as post,
            self.assertRaisesRegex(ValueError, "只能提供一个"),
        ):
            await deepseek_web.search(
                self.ctx,
                "",
                1,
                search_type="image_to_image",
                image_url="https://example.com/input.png",
                image_base64="QUJD",
            )
        post.assert_not_called()

        with (
            patch.object(deepseek_web, "_post", AsyncMock()) as post,
            self.assertRaisesRegex(ValueError, "x_max > x_min"),
        ):
            await deepseek_web.search(
                self.ctx,
                "",
                1,
                search_type="image_to_image",
                image_url="https://example.com/input.png",
                image_region={"x_min": 0.8, "x_max": 0.2},
            )
        post.assert_not_called()

    async def test_deepseek_fetch_request_contract(self) -> None:
        with patch.object(
            deepseek_web,
            "_post",
            AsyncMock(return_value={"title": "Title", "content": "# Content"}),
        ) as post:
            title, content = await deepseek_web.fetch(self.ctx, "https://example.com/article")

        self.assertEqual((title, content), ("Title", "# Content"))
        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_FETCH_PATH,
            {"url": "https://example.com/article"},
            deepseek_web.DEEPSEEK_FETCH_TIMEOUT,
        )

    async def test_deepseek_fetch_404_preserves_trace_id(self) -> None:
        failure = deepseek_web.DeepSeekRequestFailed("HTTP 404: fetch failed", 404, "trace-404")
        with (
            patch.object(deepseek_web, "_post", AsyncMock(side_effect=failure)) as post,
            self.assertRaises(deepseek_web.DeepSeekFetchTargetUnavailable) as raised,
        ):
            await deepseek_web.fetch(self.ctx, "https://example.com/article")

        self.assertEqual(raised.exception.trace_id, "trace-404")
        self.assertIn("https://example.com/article", str(raised.exception))
        post.assert_awaited_once_with(
            self.ctx,
            deepseek_web.DEEPSEEK_FETCH_PATH,
            {"url": "https://example.com/article"},
            deepseek_web.DEEPSEEK_FETCH_TIMEOUT,
        )


if __name__ == "__main__":
    unittest.main()
