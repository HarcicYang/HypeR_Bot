import contextlib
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
    Image.new("RGB", (8, 8), (240, 120, 80)).save(buffer, format="PNG")
    return buffer.getvalue()


class GitHubPreviewTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        website_module._LAST_PARSED.clear()
        website_module._EVENT_TEXT_CACHE.clear()

    async def test_parses_github_content_types(self) -> None:
        cases = [
            (
                "https://github.com/vercel/next.js",
                "repo",
                "vercel/next.js",
                "https://github.com/vercel/next.js",
            ),
            (
                "https://github.com/vercel/next.js/tree/canary",
                "repo",
                "vercel/next.js",
                "https://github.com/vercel/next.js",
            ),
            (
                "https://github.com/python/cpython/issues/163819?foo=bar#note",
                "issue",
                "python/cpython",
                "https://github.com/python/cpython/issues/163819",
            ),
            (
                "https://github.com/python/cpython/pull/163919",
                "pull",
                "python/cpython",
                "https://github.com/python/cpython/pull/163919",
            ),
            (
                "https://github.com/python/cpython/pull/163919/files",
                "pull_files",
                "python/cpython",
                "https://github.com/python/cpython/pull/163919/files",
            ),
            (
                "https://github.com/python/cpython/commit/042fd35f",
                "commit",
                "python/cpython",
                "https://github.com/python/cpython/commit/042fd35f",
            ),
            (
                "https://github.com/vercel/next.js/releases/tag/v16.5.3",
                "release",
                "vercel/next.js",
                "https://github.com/vercel/next.js/releases/tag/v16.5.3",
            ),
            (
                "https://github.com/vercel/next.js/releases/latest",
                "release_latest",
                "vercel/next.js",
                "https://github.com/vercel/next.js/releases/latest",
            ),
            (
                "https://github.com/vercel/next.js/discussions/100787",
                "discussion",
                "vercel/next.js",
                "https://github.com/vercel/next.js/discussions/100787",
            ),
            (
                "https://github.com/orgs/community/discussions/1",
                "org_discussion",
                "orgs/community",
                "https://github.com/orgs/community/discussions/1",
            ),
            (
                "https://github.com/orgs/community",
                "org",
                "orgs/community",
                "https://github.com/orgs/community",
            ),
            ("https://github.com/HarcicYang", "user", "HarcicYang", "https://github.com/HarcicYang"),
        ]
        for url, kind, full_name, page_url in cases:
            with self.subTest(url=url):
                view = website_module.GitHubView(url)
                self.assertEqual(view.kind, kind)
                self.assertEqual(view.full_name, full_name)
                self.assertEqual(view.page_url, page_url)

    async def test_resolves_direct_and_redirected_og_cards(self) -> None:
        repo_discussion = website_module.GitHubView("https://github.com/vercel/next.js/discussions/100787")
        self.assertEqual(
            await repo_discussion.head_any(),
            "https://opengraph.githubassets.com/Yenai/vercel/next.js/discussions/100787",
        )

        org_discussion = website_module.GitHubView("https://github.com/orgs/community/discussions/1")
        self.assertEqual(
            await org_discussion.head_any(),
            "https://opengraph.githubassets.com/Yenai/orgs/community/discussions/1",
        )

        full_sha = "042fd35f0401a5d787a64afe9b180817526abe6c"
        commit = website_module.GitHubView(f"https://github.com/python/cpython/commit/{full_sha}")
        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(side_effect=AssertionError)):
            self.assertEqual(
                await commit.head_any(),
                f"https://opengraph.githubassets.com/Yenai/python/cpython/commit/{full_sha}",
            )

        issue = website_module.GitHubView("https://github.com/python/cpython/issues/163819")
        with patch.object(website_module, "_resolve_github_redirect", AsyncMock(return_value=issue.page_url)):
            self.assertEqual(
                await issue.head_any(),
                "https://opengraph.githubassets.com/Yenai/python/cpython/issues/163819",
            )

        issue_to_pr = website_module.GitHubView("https://github.com/python/cpython/issues/163919")
        with patch.object(
            website_module,
            "_resolve_github_redirect",
            AsyncMock(return_value="https://github.com/python/cpython/pull/163919"),
        ):
            self.assertEqual(
                await issue_to_pr.head_any(),
                "https://opengraph.githubassets.com/Yenai/python/cpython/pull/163919",
            )

        pull_to_discussion = website_module.GitHubView("https://github.com/vercel/next.js/pull/100787")
        with patch.object(
            website_module,
            "_resolve_github_redirect",
            AsyncMock(return_value="https://github.com/vercel/next.js/discussions/100787"),
        ):
            self.assertEqual(
                await pull_to_discussion.head_any(),
                "https://opengraph.githubassets.com/Yenai/vercel/next.js/discussions/100787",
            )

        self.assertIsNone(await website_module.GitHubView("https://github.com/HarcicYang").head_any())
        self.assertIsNone(await website_module.GitHubView("https://github.com/orgs/community").head_any())

    async def test_resolves_page_meta_og_and_repo_fallback(self) -> None:
        custom_preview = "https://repository-images.githubusercontent.com/70107786/4602445c-10a2-4903-a360-c96d70531f67"
        repo = website_module.GitHubView("https://github.com/vercel/next.js/tree/canary")
        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(return_value=custom_preview)) as fetch:
            self.assertEqual(await repo.head_any(), custom_preview)
            fetch.assert_awaited_once_with("https://github.com/vercel/next.js")

        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(return_value=None)):
            self.assertEqual(
                await repo.head_any(),
                "https://opengraph.githubassets.com/Yenai/vercel/next.js",
            )

        release = website_module.GitHubView("https://github.com/vercel/next.js/releases/tag/v16.5.3")
        release_card = (
            "https://opengraph.githubassets.com/6832f13ed4f16b600666a5f07bd19b4323ed4587215df76166d3404ed3c41252/"
            "vercel/next.js/releases/tag/v16.5.3"
        )
        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(return_value=release_card)) as fetch:
            self.assertEqual(await release.head_any(), release_card)
            fetch.assert_awaited_once_with("https://github.com/vercel/next.js/releases/tag/v16.5.3")

        latest_release = website_module.GitHubView("https://github.com/vercel/next.js/releases/latest")
        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(return_value=release_card)) as fetch:
            self.assertEqual(await latest_release.head_any(), release_card)
            fetch.assert_awaited_once_with("https://github.com/vercel/next.js/releases/latest")

        short_commit = website_module.GitHubView("https://github.com/python/cpython/commit/042fd35f")
        full_sha = "042fd35f0401a5d787a64afe9b180817526abe6c"
        commit_card = (
            f"https://opengraph.githubassets.com/e4bc168638025288818e61e9c594d8526e6f0a4a33a85e2879de3b848365f124/"
            f"python/cpython/commit/{full_sha}"
        )
        with patch.object(website_module, "_fetch_github_og_image", AsyncMock(return_value=commit_card)) as fetch:
            self.assertEqual(await short_commit.head_any(), commit_card)
            fetch.assert_awaited_once_with("https://github.com/python/cpython/commit/042fd35f")

    async def test_filters_untrusted_og_image_hosts(self) -> None:
        for image_url, expected in [
            ("https://opengraph.githubassets.com/hash/a/b", "https://opengraph.githubassets.com/hash/a/b"),
            (
                "https://repository-images.githubusercontent.com/1/2",
                "https://repository-images.githubusercontent.com/1/2",
            ),
            ("https://github.githubassets.com/assets/github-logo.png", None),
            ("https://example.com/og.png", None),
            ("http://opengraph.githubassets.com/hash/a/b", None),
        ]:
            with (
                self.subTest(image_url=image_url),
                patch.object(website_module, "_fetch_page_og_image", AsyncMock(return_value=image_url)),
            ):
                self.assertEqual(
                    await website_module._fetch_github_og_image("https://github.com/vercel/next.js"),
                    expected,
                )

    async def test_module_sends_discussion_card_and_screenshot(self) -> None:
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("https://github.com/vercel/next.js/discussions/100787")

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

        screenshot.assert_awaited_once_with("https://github.com/vercel/next.js/discussions/100787")
        self.assertEqual(scene.send.await_count, 2)
        first = scene.send.await_args_list[0].args[0].segments[0]
        second = scene.send.await_args_list[1].args[0].segments[0]
        self.assertEqual(
            first.source,
            "https://opengraph.githubassets.com/Yenai/vercel/next.js/discussions/100787",
        )
        self.assertTrue(second.source.startswith("file://"))
        self.assertTrue(second.source.endswith(".png"))
        mark.assert_called_once_with(12345, "github:vercel/next.js")
