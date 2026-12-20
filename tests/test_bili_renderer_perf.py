import asyncio
import contextlib
import json
import os
import tempfile
import threading
import time
import unittest
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from cfgr.manager import Serializers
from hyperot import configurator
from PIL import Image, ImageChops, ImageDraw, ImageStat
from typing_extensions import override

try:
    configurator.BotConfig.get("hyper-bot")
except KeyError:
    configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

from hyperot.v2 import Message, SceneType, Text  # noqa: E402
from hyperot.v2.events import MessageReceivedEvent  # noqa: E402
from hyperot_adapter_onebot.segments import OneBotJson  # noqa: E402

from modules import WebsiteServices as website_module  # noqa: E402
from modules import bili_renderer as renderer_module  # noqa: E402
from modules.bili_renderer import render  # noqa: E402

FIXTURE_PATH = Path(__file__).with_name("fixtures") / "bili_render_baseline.jpg"


def make_render_inputs() -> tuple[dict[str, Any], Image.Image, Image.Image]:
    cover = Image.new("RGB", (1920, 1080))
    cover_draw = ImageDraw.Draw(cover)
    for y in range(cover.height):
        cover_draw.line((0, y, cover.width, y), fill=(20 + y % 120, 70 + y % 90, 140 + y % 70))
    cover_draw.rectangle((110, 120, 1810, 760), fill=(32, 76, 118))
    cover_draw.ellipse((760, 240, 1160, 640), fill=(235, 145, 64))

    avatar = Image.new("RGB", (240, 240), (225, 110, 76))
    avatar_draw = ImageDraw.Draw(avatar)
    avatar_draw.ellipse((30, 30, 210, 210), fill=(255, 220, 180))

    description_prefix = "这是长简介的中英混排 Mixed English content 2026，包含标点、数字与测试文本。\n"
    description = (description_prefix * 100)[:1998] + "👑⚠"
    assert len(description) == 2000
    info: dict[str, Any] = {
        "bvid": "BV1PerfTest26",
        "tname_v2": "计算机技术",
        "duration": 868,
        "pubdate": 1797600000,
        "title": "【中文 English 2026】Bilibili 卡片性能测试 👑",
        "owner": {"name": "测试 UP 主 ⚠"},
        "desc": description,
        "stat": {
            "view": 1_234_567,
            "like": 98_765,
            "coin": 54_321,
            "favorite": 12_345,
        },
    }
    return info, cover, avatar


def make_event(text: str) -> Mock:
    event = Mock(spec=MessageReceivedEvent)
    event.scene_type = SceneType.GROUP
    event.scene_id = "12345"
    event.user_id = "67890"
    event.message = Message(Text(text=text))
    return event


def make_json_event(payload: str) -> Mock:
    event = make_event("")
    event.message = Message(OneBotJson(payload=payload))
    return event


def clear_render_caches() -> None:
    renderer_module._emoji_img_cache.clear()
    renderer_module._bbox_cache.clear()
    renderer_module._length_cache.clear()
    renderer_module._cjk_char_w.clear()
    renderer_module._gradient_ramp_cache.clear()
    renderer_module._gradient_mask_cache.clear()
    renderer_module._avatar_mask_cache.clear()
    renderer_module._bar_mask_cache.clear()
    renderer_module._rounded_mask_cache.clear()
    renderer_module._rounded_corner_cache.clear()
    renderer_module._glow_mask_cache.clear()
    renderer_module._glow_tile_cache.clear()
    renderer_module._tonal_top_grad_cache.clear()
    renderer_module._tonal_bot_grad_cache.clear()
    renderer_module._tv_icon_cache.clear()
    renderer_module._icon_cache.clear()
    renderer_module._base_icons.clear()
    fonts = getattr(renderer_module._font_local, "fonts", None)
    if fonts is not None:
        fonts.clear()


class BiliRendererPerformanceTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        website_module._LAST_PARSED.clear()
        website_module._EVENT_TEXT_CACHE.clear()
        website_module._clear_bili_runtime_state()
        renderer_module._emoji_missing_until.clear()
        renderer_module._emoji_disk_present.clear()
        renderer_module._b23_cache.clear()
        renderer_module._b23_inflight.clear()
        renderer_module._avatar_bytes_cache.clear()
        renderer_module._avatar_img_cache.clear()
        website_module._last_temp_cleanup = None
        website_module._temp_cleanup_running = False

    async def test_visual_baseline_matches_reference(self) -> None:
        info, cover, avatar = make_render_inputs()
        with patch("urllib.request.urlopen", side_effect=AssertionError("render must not use network")):
            jpeg = render(info, cover, avatar)

        opened = Image.open(BytesIO(jpeg))
        self.assertEqual(opened.format, "JPEG")
        image = opened.convert("RGB")
        self.assertEqual(image.size, (1920, 1080))
        reference = Image.open(FIXTURE_PATH).convert("RGB")
        self.assertEqual(reference.size, image.size)

        diff = ImageChops.difference(reference, image)
        mean_diff = sum(ImageStat.Stat(diff).mean) / 3
        self.assertLess(mean_diff, 0.5, f"视觉参考平均像素差 {mean_diff:.4f}")

        plain = dict(info)
        plain["title"] = "纯文本标题 English title 2026"
        plain["owner"] = {"name": "Plain UP"}
        plain["desc"] = ("纯中文简介，没有 emoji。Mixed text 123.\n" * 50)[:2000]
        plain_output = render(plain, cover, avatar)
        self.assertEqual(Image.open(BytesIO(plain_output)).size, (1920, 1080))

    async def test_render_benchmark_and_bounded_truncation(self) -> None:
        info, cover, avatar = make_render_inputs()
        clear_render_caches()
        started = time.perf_counter()
        cold_output = render(info, cover.copy(), avatar.copy())
        cold_elapsed = time.perf_counter() - started
        self.assertTrue(cold_output.startswith(b"\xff\xd8"))

        started = time.perf_counter()
        render(info, cover.copy(), avatar.copy())
        single_elapsed = time.perf_counter() - started

        started = time.perf_counter()
        for _ in range(10):
            render(info, cover.copy(), avatar.copy())
        ten_elapsed = time.perf_counter() - started

        self.assertLess(cold_elapsed, 1.5, f"冷启动渲染耗时 {cold_elapsed:.3f}s")
        self.assertLess(single_elapsed, 0.8, f"单次渲染耗时 {single_elapsed:.3f}s")
        self.assertLess(ten_elapsed, 6.0, f"连续 10 次渲染耗时 {ten_elapsed:.3f}s")

    async def test_render_does_not_mutate_source_images(self) -> None:
        info, cover, avatar = make_render_inputs()
        cover_before = cover.tobytes()
        avatar_before = avatar.tobytes()
        render(info, cover, avatar)
        self.assertEqual(cover.tobytes(), cover_before)
        self.assertEqual(avatar.tobytes(), avatar_before)

    async def test_render_to_file_matches_in_memory_render(self) -> None:
        info, cover, avatar = make_render_inputs()
        expected = render(info, cover, avatar)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "card.jpg")
            result = renderer_module.render_to_file(info, cover, avatar, path)
            self.assertEqual(result, path)
            self.assertEqual(Path(path).read_bytes(), expected)

    async def test_new_masks_are_cached_and_bounded(self) -> None:
        clear_render_caches()
        first_start, first_mask = renderer_module._gradient_mask(320, 180)
        second_start, second_mask = renderer_module._gradient_mask(320, 180)
        self.assertEqual(first_start, second_start)
        self.assertIs(first_mask, second_mask)
        for width in range(300, 340):
            renderer_module._gradient_mask(width, 180)
        for size in range(16, 48):
            renderer_module._circle_mask(size)
            renderer_module._stat_bar_mask(size, 12)
        self.assertLessEqual(len(renderer_module._gradient_mask_cache), renderer_module._GRADIENT_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._avatar_mask_cache), renderer_module._AVATAR_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._bar_mask_cache), renderer_module._BAR_MASK_CACHE_LIMIT)

    async def test_emoji_regex_covers_legacy_bmp_set_and_skips_joiner_codepoints(self) -> None:
        self.assertEqual(len(renderer_module._BMP_EMOJI_SET), 173)
        self.assertTrue(renderer_module._has_emoji("😀"))
        self.assertTrue(renderer_module._has_emoji("⚠️"))
        self.assertFalse(renderer_module._has_emoji("中文 Mixed 2026"))
        codepoints = renderer_module._emoji_codepoints(["⚠️👩‍💻"])
        self.assertNotIn("fe0f", codepoints)
        self.assertNotIn("200d", codepoints)
        placeholder, width = renderer_module._emoji_image("fe0f", 32)
        self.assertEqual(width, 0)
        self.assertEqual(placeholder.size, (1, 1))

    async def test_fast_wrap_text_matches_exact_legacy_measurement(self) -> None:
        font = renderer_module._load_font(renderer_module.FONT_REGULAR, 30)
        samples = [
            "AVATAR To Wave fi AVATAR " * 30,
            "中英混排 Mixed English 2026，包含 kerning 与标点。" * 20,
            ("普通文本 abc def " + "很长的中文内容 " * 20) * 10,
        ]
        for text in samples:
            for max_width in (80, 120, 200, 300, 520):
                fast = renderer_module._wrap_text(text, font, max_width, max_lines=3)
                exact = renderer_module._wrap_by_units(text, font.getlength, max_width, max_lines=3)
                self.assertEqual(fast, exact)

    async def test_cjk_width_measures_glyph_once(self) -> None:
        font = renderer_module._load_font(renderer_module.FONT_REGULAR, 30)
        renderer_module._cjk_char_w.clear()
        with patch.object(font, "getbbox", wraps=font.getbbox) as bbox:
            renderer_module._cjk_width(font)
        self.assertEqual(bbox.call_count, 1)

    async def test_gradient_mask_matches_legacy_opaque_pixels(self) -> None:
        width, height = 320, 180
        base = Image.new("RGBA", (width, height))
        pixels = base.load()
        assert pixels is not None
        for y in range(height):
            for x in range(width):
                pixels[x, y] = (x % 255, y % 255, (x + y) % 255, 255)

        start = int(height * 0.5)
        grad_h = height - start
        ramp = Image.new("L", (1, grad_h))
        ramp.putdata([round(255 * min((y / (grad_h - 1)) ** 1.5, 1.0) * 0.9) for y in range(grad_h)])
        alpha = ramp.resize((width, grad_h), Image.Resampling.BILINEAR)
        legacy_gradient = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        legacy_gradient.paste((0, 0, 0, 255), (0, start, width, height), alpha)
        legacy = base.copy()
        legacy.paste(legacy_gradient, (0, 0), legacy_gradient)

        mask_start, mask = renderer_module._gradient_mask(width, height)
        assert mask is not None
        current = base.copy()
        current.paste((0, 0, 0, 255), (0, mask_start, width, height), mask)

        diff = ImageChops.difference(legacy.convert("RGB"), current.convert("RGB"))
        self.assertIsNone(diff.getbbox())

    async def test_website_bilibili_render_does_not_block_event_loop(self) -> None:
        info, cover, avatar = make_render_inputs()
        jpeg = render(info, cover, avatar)
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("https://www.bilibili.com/video/BV1xx411c7mD")
        module = website_module.Module(client, event)

        def slow_render(*_args: Any, **_kwargs: Any) -> bytes:
            time.sleep(0.12)
            return jpeg

        lags: list[float] = []

        async def heartbeat() -> None:
            loop = asyncio.get_running_loop()
            while True:
                started = loop.time()
                await asyncio.sleep(0.01)
                lags.append(loop.time() - started - 0.01)

        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(os.path.join(temp_dir, "temps"), exist_ok=True)
            with (
                contextlib.chdir(temp_dir),
                patch.object(website_module, "_cleanup_stale_temps", Mock()),
                patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD"])),
                patch.object(website_module, "video_info", AsyncMock(return_value=(info, True))),
                patch.object(website_module, "fetch_resources", AsyncMock(return_value=(cover, avatar))),
                patch.object(website_module, "render", side_effect=slow_render),
                patch.object(website_module, "_rate_limited", return_value=False),
                patch.object(website_module, "_mark_parsed", Mock()),
            ):
                heartbeat_task = asyncio.create_task(heartbeat())
                await asyncio.sleep(0.02)
                await module.handle()
                await asyncio.sleep(0.02)
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task

        max_lag = max(lags or [0.0])
        self.assertLess(max_lag, 0.05, f"渲染期间事件循环最大延迟 {max_lag * 1000:.1f}ms")

    async def test_irrelevant_message_filter_skips_temp_cleanup(self) -> None:
        irrelevant = make_event("普通水群消息，没有链接")
        relevant = make_event("看看 https://www.bilibili.com/video/BV1xx411c7mD")
        with (
            patch.object(website_module, "_cleanup_stale_temps") as cleanup,
            patch.object(website_module.os, "listdir") as listdir,
        ):
            self.assertFalse(website_module.Module.filter(irrelevant, [MessageReceivedEvent]))
            cleanup.assert_not_called()
            listdir.assert_not_called()
        self.assertTrue(website_module.Module.filter(relevant, [MessageReceivedEvent]))
        self.assertTrue(website_module.Module.filter(make_event("https://b23.tv/abc"), [MessageReceivedEvent]))
        self.assertTrue(
            website_module.Module.filter(make_event("https://github.com/owner/repo"), [MessageReceivedEvent])
        )

    async def test_temp_cleanup_is_throttled(self) -> None:
        with patch.object(website_module, "_last_temp_cleanup", None):
            self.assertTrue(website_module._claim_temp_cleanup(1000))
            self.assertFalse(website_module._claim_temp_cleanup(1100))
            self.assertTrue(website_module._claim_temp_cleanup(1301))

    async def test_temp_cleanup_claim_never_waits_for_scan_io(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        class EmptyScandir:
            def __enter__(self) -> "EmptyScandir":
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def __iter__(self) -> Any:
                return iter(())

        def blocking_scandir(_path: str) -> EmptyScandir:
            entered.set()
            release.wait(1)
            return EmptyScandir()

        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(os.path.join(temp_dir, "temps"), exist_ok=True)
            with (
                contextlib.chdir(temp_dir),
                patch.object(website_module.os, "scandir", side_effect=blocking_scandir),
                patch.object(website_module, "_temp_cleanup_running", False),
            ):
                worker = threading.Thread(target=website_module._cleanup_stale_temps)
                worker.start()
                self.assertTrue(entered.wait(1))
                started = time.perf_counter()
                claimed = website_module._claim_temp_cleanup(10_000)
                elapsed = time.perf_counter() - started
                release.set()
                worker.join(1)

        self.assertFalse(claimed)
        self.assertLess(elapsed, 0.005)

    async def test_json_card_parsing_is_lazy_and_cached(self) -> None:
        unrelated = make_json_event('{"app":"com.tencent.music","meta":{"title":"音乐"}}')
        with patch.object(website_module.json, "loads", wraps=json.loads) as loads:
            self.assertFalse(website_module.Module.filter(unrelated, [MessageReceivedEvent]))
            self.assertFalse(website_module.Module.filter(unrelated, [MessageReceivedEvent]))
        loads.assert_not_called()

        website_module._EVENT_TEXT_CACHE.clear()
        relevant = make_json_event(json.dumps({"meta": {"url": "https:\\/\\/b23.tv\\/abc"}}))
        with patch.object(website_module.json, "loads", wraps=json.loads) as loads:
            self.assertTrue(website_module.Module.filter(relevant, [MessageReceivedEvent]))
            self.assertTrue(website_module.Module.filter(relevant, [MessageReceivedEvent]))
        self.assertEqual(loads.call_count, 1)

    async def test_pure_bilibili_message_skips_github_url_scanner(self) -> None:
        api = Mock()
        client = Mock()
        client.api = api
        event = make_event("BV1xx411c7mD")
        module = website_module.Module(client, event)
        url_pattern = Mock()
        with (
            patch.object(website_module, "_schedule_cleanup_stale_temps"),
            patch.object(website_module, "get_bv", AsyncMock(return_value=None)),
            patch.object(website_module, "_HTTP_URL_RE", url_pattern),
        ):
            await module.handle()
        url_pattern.findall.assert_not_called()

    async def test_svg_icons_are_lazily_rasterized_as_l_masks(self) -> None:
        clear_render_caches()
        original = renderer_module._svg_def_to_image
        with patch.object(renderer_module, "_svg_def_to_image", wraps=original) as build:
            icon = renderer_module._scaled_icon("views", 24)
            second = renderer_module._scaled_icon("views", 24)
        self.assertEqual(icon.mode, "L")
        self.assertIs(icon, second)
        self.assertEqual(build.call_count, 1)

    async def test_prefetch_emojis_uses_shared_session_and_disk_cache(self) -> None:
        calls: list[str] = []

        class FakeResponse:
            status = 200

            async def __aenter__(self) -> "FakeResponse":
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            async def read(self) -> bytes:
                return b"<svg>emoji</svg>"

        class FakeSession:
            closed = False

            def get(self, url: str, **_kwargs: Any) -> FakeResponse:
                calls.append(url)
                return FakeResponse()

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(renderer_module, "_TWEMOJI_DIR", temp_dir),
            patch.object(renderer_module, "_get_session", AsyncMock(return_value=FakeSession())),
        ):
            await renderer_module.prefetch_emojis(["😀😀", "纯文本"])
            cached = Path(temp_dir, "1f600.svg").read_bytes()

        self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/svg/1f600.svg"])
        self.assertEqual(cached, b"<svg>emoji</svg>")

    async def test_twemoji_404_is_negatively_cached_and_inflight_is_coalesced(self) -> None:
        calls: list[str] = []

        class FakeResponse:
            status = 404

            async def __aenter__(self) -> "FakeResponse":
                await asyncio.sleep(0.02)
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class FakeSession:
            closed = False

            def get(self, url: str, **_kwargs: Any) -> FakeResponse:
                calls.append(url)
                return FakeResponse()

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(renderer_module, "_TWEMOJI_DIR", temp_dir),
            patch.object(renderer_module, "_get_session", AsyncMock(return_value=FakeSession())),
        ):
            await asyncio.gather(
                renderer_module.prefetch_emojis(["⚠️"]),
                renderer_module.prefetch_emojis(["⚠️"]),
            )
            await renderer_module.prefetch_emojis(["⚠️"])

        self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/svg/26a0.svg"])

    async def test_fetch_bytes_enforces_stream_size_limit(self) -> None:
        class FakeContent:
            async def iter_chunked(self, _size: int) -> Any:
                for chunk in (b"abc", b"def"):
                    yield chunk

        class FakeResponse:
            headers: dict[str, str] = {}
            content = FakeContent()

            async def __aenter__(self) -> "FakeResponse":
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            @staticmethod
            def raise_for_status() -> None:
                return None

        class FakeSession:
            closed = False

            def get(self, _url: str) -> FakeResponse:
                return FakeResponse()

        with (
            patch.object(renderer_module, "_get_session", AsyncMock(return_value=FakeSession())),
            self.assertRaises(ValueError),
        ):
            await renderer_module.fetch_bytes("https://example.com/file", max_bytes=5)
        self.assertEqual(
            renderer_module._normalize_bili_media_url("http://i0.hdslb.com/bfs/a.jpg"),
            "https://i0.hdslb.com/bfs/a.jpg",
        )

    async def test_b23_head_resolution_uses_ttl_cache(self) -> None:
        head_calls = 0

        class FakeResponse:
            status = 302
            headers = {"Location": "https://www.bilibili.com/video/BV1xx411c7mD"}

            async def __aenter__(self) -> "FakeResponse":
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class FakeSession:
            closed = False

            def head(self, _url: str, **_kwargs: Any) -> FakeResponse:
                nonlocal head_calls
                head_calls += 1
                return FakeResponse()

        with patch.object(renderer_module, "_get_session", AsyncMock(return_value=FakeSession())):
            first = await renderer_module.resolve_b23_bv("https://b23.tv/abc")
            second = await renderer_module.resolve_b23_bv("https://b23.tv/abc")

        self.assertEqual(first, "BV1xx411c7mD")
        self.assertEqual(second, first)
        self.assertEqual(head_calls, 1)

    async def test_avatar_bytes_cache_avoids_repeated_download(self) -> None:
        _, _, avatar = make_render_inputs()
        buffer = BytesIO()
        avatar.save(buffer, format="PNG")
        fetch = AsyncMock(return_value=buffer.getvalue())
        with patch.object(renderer_module, "fetch_bytes", fetch):
            first = await renderer_module._avatar_bytes("https://i0.hdslb.com/avatar.jpg")
            second = await renderer_module._avatar_bytes("https://i0.hdslb.com/avatar.jpg")
        self.assertEqual(first, second)
        fetch.assert_awaited_once()

    async def test_bili_card_cache_reused_across_groups(self) -> None:
        info, cover, avatar = make_render_inputs()
        jpeg = render(info, cover, avatar)
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        first_event = make_event("BV1xx411c7mD")
        first_event.scene_id = "100"
        second_event = make_event("BV1xx411c7mD")
        second_event.scene_id = "200"

        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(os.path.join(temp_dir, "temps"), exist_ok=True)
            with (
                contextlib.chdir(temp_dir),
                patch.object(website_module, "_schedule_cleanup_stale_temps"),
                patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD"])),
                patch.object(website_module, "video_info", AsyncMock(return_value=(info, True))) as video_info,
                patch.object(website_module, "fetch_resources", AsyncMock(return_value=(cover, avatar))),
                patch.object(website_module, "render", return_value=jpeg),
                patch.object(website_module, "_rate_limited", return_value=False),
                patch.object(website_module, "_mark_parsed", Mock()),
            ):
                await website_module.Module(client, first_event).handle()
                await website_module.Module(client, second_event).handle()

        video_info.assert_awaited_once()
        self.assertEqual(scene.send.await_count, 2)

    async def test_same_session_singleflight_prevents_duplicate_send(self) -> None:
        info, cover, avatar = make_render_inputs()
        jpeg = render(info, cover, avatar)
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("BV1xx411c7mD")
        calls = 0

        async def video_info(bv: str) -> tuple[dict[str, Any], bool]:
            nonlocal calls
            del bv
            calls += 1
            await asyncio.sleep(0.03)
            return info, True

        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(os.path.join(temp_dir, "temps"), exist_ok=True)
            with (
                contextlib.chdir(temp_dir),
                patch.object(website_module, "_schedule_cleanup_stale_temps"),
                patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD"])),
                patch.object(website_module, "video_info", side_effect=video_info),
                patch.object(website_module, "fetch_resources", AsyncMock(return_value=(cover, avatar))),
                patch.object(website_module, "render", return_value=jpeg),
                patch.object(website_module, "_rate_limited", return_value=False),
                patch.object(website_module, "_mark_parsed", Mock()),
            ):
                await asyncio.gather(
                    website_module.Module(client, event).handle(),
                    website_module.Module(client, event).handle(),
                )

        self.assertEqual(calls, 1)
        self.assertEqual(scene.send.await_count, 1)

    async def test_multiple_bv_send_is_streamed_by_completion(self) -> None:
        api = Mock()
        scene = Mock()
        send_times: list[float] = []

        async def send(_message: Any) -> None:
            send_times.append(time.perf_counter())

        scene.send = AsyncMock(side_effect=send)
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("BV1xx411c7mD BV1yy411c7mE")

        async def prepare(bv: str) -> tuple[str, dict[str, Any], str]:
            await asyncio.sleep(0.15 if bv.endswith("mD") else 0.02)
            return bv, {"title": bv}, f"/tmp/{bv}.jpg"

        started = time.perf_counter()
        with (
            patch.object(website_module, "_schedule_cleanup_stale_temps"),
            patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD", "BV1yy411c7mE"])),
            patch.object(website_module, "_prepare_bili_card", side_effect=prepare),
            patch.object(website_module, "_rate_limited", return_value=False),
            patch.object(website_module, "_mark_parsed", Mock()),
        ):
            await website_module.Module(client, event).handle()

        self.assertEqual(scene.send.await_count, 2)
        self.assertLess(send_times[0] - started, 0.08)

    async def test_wrap_cache_keys_and_bbox_are_thread_local_and_size_aware(self) -> None:
        large = renderer_module._load_font(renderer_module.FONT_REGULAR, 60)
        large_again = renderer_module._load_font(renderer_module.FONT_REGULAR, 60)
        small = renderer_module._load_font(renderer_module.FONT_REGULAR, 24)
        self.assertIs(large, large_again)
        self.assertNotEqual(
            renderer_module._cached_bbox(large, "测"),
            renderer_module._cached_bbox(small, "测"),
        )

        text = "测" * 2000 + "👑"
        with patch.object(renderer_module, "_mixed_width", wraps=renderer_module._mixed_width) as measure:
            lines = renderer_module._wrap_text_mixed(text, small, 240, 24, max_lines=3)
        self.assertLessEqual(len(lines), 3)
        self.assertLess(measure.call_count, 400)

    async def test_render_caches_are_thread_safe_and_bounded(self) -> None:
        info, cover, avatar = make_render_inputs()
        expected = render(info, cover, avatar)
        outputs = await asyncio.gather(
            *(asyncio.to_thread(render, info, cover.copy(), avatar.copy()) for _ in range(4))
        )

        expected_image = Image.open(BytesIO(expected)).convert("RGB")
        for output in outputs:
            image = Image.open(BytesIO(output)).convert("RGB")
            diff = ImageChops.difference(expected_image, image)
            self.assertIsNone(diff.getbbox())
        self.assertLessEqual(len(renderer_module._emoji_img_cache), renderer_module._EMOJI_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._bbox_cache), renderer_module._BBOX_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._gradient_ramp_cache), renderer_module._GRADIENT_CACHE_LIMIT)
        self.assertLessEqual(
            len(renderer_module._gradient_mask_cache),
            renderer_module._GRADIENT_MASK_CACHE_LIMIT,
        )
        self.assertLessEqual(len(renderer_module._avatar_mask_cache), renderer_module._AVATAR_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._bar_mask_cache), renderer_module._BAR_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._rounded_mask_cache), renderer_module._ROUNDED_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._rounded_corner_cache), renderer_module._ROUNDED_CORNER_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._glow_mask_cache), renderer_module._GLOW_MASK_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._glow_tile_cache), renderer_module._GLOW_TILE_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._length_cache), renderer_module._LENGTH_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._tonal_top_grad_cache), renderer_module._TONAL_GRAD_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._tonal_bot_grad_cache), renderer_module._TONAL_GRAD_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._tv_icon_cache), renderer_module._TV_ICON_CACHE_LIMIT)
        self.assertLessEqual(len(renderer_module._icon_cache), renderer_module._ICON_CACHE_LIMIT)

    async def test_redesign_metadata_helpers_and_edge_cases(self) -> None:
        self.assertEqual(renderer_module._video_zone({"tname_v2": "软件教程", "tname": "计算机技术"}), "软件教程")
        self.assertEqual(renderer_module._video_zone({"tname_v2": "", "tname": "计算机技术"}), "计算机技术")
        self.assertEqual(renderer_module._video_zone({}), "")
        self.assertEqual(renderer_module._fmt_num(248_300), "24.8万")
        self.assertEqual(renderer_module._fmt_num(6_280), "6,280")
        self.assertEqual(renderer_module._fmt_num(125_000_000), "1.2亿")
        self.assertEqual(renderer_module._fmt_num(-1), "-")
        self.assertEqual(renderer_module._fmt_duration(868), "14:28")
        self.assertEqual(renderer_module._fmt_duration(4215), "1:10:15")
        self.assertEqual(renderer_module._fmt_duration(0), "")
        self.assertEqual(renderer_module._clean_desc("-"), "")

        views_icon = renderer_module._base_icon("views")
        center_px = views_icon.getpixel((views_icon.width // 2, views_icon.height // 2))
        self.assertIsInstance(center_px, int)
        assert isinstance(center_px, int)
        self.assertGreater(center_px, 0)

        fallback_font = renderer_module._load_font("/nonexistent/NotoSansCJK-Medium.ttc", 30)
        self.assertIsInstance(fallback_font, renderer_module.ImageFont.FreeTypeFont)
        self.assertGreater(fallback_font.getlength("4.6万"), 60.0)

        info, cover, avatar = make_render_inputs()
        square_cover = cover.resize((640, 640))
        minimal_info: dict[str, Any] = {
            "bvid": "BV1TestMinimal",
            "title": "极简边界测试：窄画幅无分区无简介长名称",
            "owner": {"name": "这是一个非常非常长的测试UP主频道名字Official_2026"},
            "desc": "-",
            "tname_v2": "",
            "tname": "",
            "duration": 0,
            "pubdate": 0,
            "stat": {"view": 100, "like": 10, "coin": 5, "favorite": 2},
        }
        output = render(minimal_info, square_cover, avatar)
        self.assertEqual(Image.open(BytesIO(output)).size, (640, 640))

    async def test_http_session_has_timeout_and_unload_closes_it(self) -> None:
        fake_session = Mock()
        fake_session.closed = False
        fake_session.close = AsyncMock()
        old_session = renderer_module._http_session
        try:
            with (
                patch.object(renderer_module, "_http_session", None),
                patch.object(renderer_module.aiohttp, "ClientSession", return_value=fake_session) as factory,
                patch.object(renderer_module.aiohttp, "TCPConnector") as connector,
            ):
                first = await renderer_module._get_session()
                second = await renderer_module._get_session()
                self.assertIs(first, second)
                factory.assert_called_once()
                timeout = factory.call_args.kwargs["timeout"]
                self.assertEqual((timeout.total, timeout.connect), (15, 5))
                connector.assert_called_once_with(limit=16, limit_per_host=8, ttl_dns_cache=300)
                await renderer_module.aclose_session()
                fake_session.close.assert_awaited_once()

            with (
                patch.object(website_module, "aclose_session", AsyncMock()) as close_session,
                patch.object(website_module, "shutdown_renderer") as shutdown_renderer,
            ):
                website_module.unload()
                await asyncio.sleep(0)
            close_session.assert_awaited_once()
            shutdown_renderer.assert_called_once()
        finally:
            renderer_module._http_session = old_session

    async def test_shortlinks_resolve_concurrently_and_are_deduplicated(self) -> None:
        active = 0
        max_active = 0

        async def resolve(url: str) -> str:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            return "BV1xx411c7mD" if url.endswith("one") else "BV1yy411c7mE"

        text = "https://b23.tv/one https://b23.tv/two https://b23.tv/one"
        with patch.object(website_module, "resolve_b23_bv", side_effect=resolve) as resolver:
            result = await website_module.get_bv(text)

        self.assertEqual(result, ["BV1xx411c7mD", "BV1yy411c7mE"])
        self.assertEqual(resolver.await_count, 2)
        self.assertEqual(max_active, 2)

    async def test_multiple_bv_videos_prepare_concurrently(self) -> None:
        info, cover, avatar = make_render_inputs()
        jpeg = render(info, cover, avatar)
        api = Mock()
        scene = Mock()
        scene.send = AsyncMock()
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("BV1xx411c7mD BV1yy411c7mE")
        module = website_module.Module(client, event)
        active = 0
        max_active = 0

        async def video_info(bv: str) -> tuple[dict[str, Any], bool]:
            del bv
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            active -= 1
            return info, True

        def slow_render(*_args: Any, **_kwargs: Any) -> bytes:
            time.sleep(0.03)
            return jpeg

        with tempfile.TemporaryDirectory() as temp_dir:
            os.makedirs(os.path.join(temp_dir, "temps"), exist_ok=True)
            with (
                contextlib.chdir(temp_dir),
                patch.object(website_module, "_cleanup_stale_temps", Mock()),
                patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD", "BV1yy411c7mE"])),
                patch.object(website_module, "video_info", side_effect=video_info),
                patch.object(website_module, "fetch_resources", AsyncMock(return_value=(cover, avatar))),
                patch.object(website_module, "render", side_effect=slow_render),
                patch.object(website_module, "_rate_limited", return_value=False),
                patch.object(website_module, "_mark_parsed", Mock()),
            ):
                await module.handle()

        self.assertEqual(max_active, 2)
        self.assertEqual(scene.send.await_count, 2)

    async def test_b23_concurrent_resolution_is_coalesced(self) -> None:
        head_calls = 0

        class FakeResponse:
            status = 302
            headers = {"Location": "https://www.bilibili.com/video/BV1xx411c7mD"}

            async def __aenter__(self) -> "FakeResponse":
                await asyncio.sleep(0.02)
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class FakeSession:
            closed = False

            def head(self, _url: str, **_kwargs: Any) -> FakeResponse:
                nonlocal head_calls
                head_calls += 1
                return FakeResponse()

        with patch.object(renderer_module, "_get_session", AsyncMock(return_value=FakeSession())):
            first, second = await asyncio.gather(
                renderer_module.resolve_b23_bv("https://b23.tv/coalesce"),
                renderer_module.resolve_b23_bv("https://b23.tv/coalesce"),
            )

        self.assertEqual(first, "BV1xx411c7mD")
        self.assertEqual(second, first)
        self.assertEqual(head_calls, 1)

    async def test_open_avatar_reuses_decoded_image_and_returns_independent_copy(self) -> None:
        _, _, avatar = make_render_inputs()
        buffer = BytesIO()
        avatar.save(buffer, format="JPEG")
        decode_calls = 0
        original_decode = renderer_module._decode_image

        def counting_decode(raw: bytes, **kwargs: Any) -> Image.Image:
            nonlocal decode_calls
            decode_calls += 1
            return original_decode(raw, **kwargs)

        with (
            patch.object(renderer_module, "fetch_bytes", AsyncMock(return_value=buffer.getvalue())) as fetch,
            patch.object(renderer_module, "_decode_image", side_effect=counting_decode),
        ):
            first = await renderer_module._open_avatar_from_url("http://i0.hdslb.com/bfs/face/test.jpg")
            first.close()
            second = await renderer_module._open_avatar_from_url("https://i0.hdslb.com/bfs/face/test.jpg")
            self.assertEqual(second.size, avatar.size)
            second.close()

        fetch.assert_awaited_once()
        self.assertEqual(decode_calls, 1)

    async def test_multiple_bv_sends_run_concurrently(self) -> None:
        api = Mock()
        scene = Mock()
        active_sends = 0
        max_active_sends = 0

        async def send(_message: Any) -> None:
            nonlocal active_sends, max_active_sends
            active_sends += 1
            max_active_sends = max(max_active_sends, active_sends)
            await asyncio.sleep(0.03)
            active_sends -= 1

        scene.send = AsyncMock(side_effect=send)
        api.scene.return_value = scene
        client = Mock()
        client.api = api
        event = make_event("BV1xx411c7mD BV1yy411c7mE")

        async def prepare(bv: str) -> tuple[str, dict[str, Any], str]:
            return bv, {"title": bv}, f"/tmp/{bv}.jpg"

        with (
            patch.object(website_module, "_schedule_cleanup_stale_temps"),
            patch.object(website_module, "get_bv", AsyncMock(return_value=["BV1xx411c7mD", "BV1yy411c7mE"])),
            patch.object(website_module, "_prepare_bili_card", side_effect=prepare),
            patch.object(website_module, "_rate_limited", return_value=False),
            patch.object(website_module, "_mark_parsed", Mock()),
        ):
            await website_module.Module(client, event).handle()

        self.assertEqual(max_active_sends, 2)
        self.assertEqual(scene.send.await_count, 2)

    async def test_preview_http_client_is_reused_and_closed_on_unload(self) -> None:
        first = await website_module._get_preview_http_client()
        second = await website_module._get_preview_http_client()
        self.assertIs(first, second)
        await website_module._aclose_preview_http_client()
        self.assertTrue(first.is_closed)


if __name__ == "__main__":
    unittest.main()
