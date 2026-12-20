import asyncio
import colorsys
import contextlib
import datetime
import math
import os
import platform
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from typing import Any, cast
from urllib.parse import urljoin, urlparse

import aiohttp
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

_Font = ImageFont.ImageFont | ImageFont.FreeTypeFont


def _pick_existing_font(candidates: tuple[str, ...], fallback: str) -> str:
    for path in candidates:
        if os.path.isfile(path):
            return path
    return fallback


if platform.system() == "Windows":
    _WIN_FONT_DIR = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
    FONT_BOLD = os.path.join(_WIN_FONT_DIR, "msyhbd.ttc")
    FONT_REGULAR = os.path.join(_WIN_FONT_DIR, "msyh.ttc")
    FONT_MEDIUM = os.path.join(_WIN_FONT_DIR, "msyh.ttc")
    FONT_MONO = _pick_existing_font(
        (
            os.path.join(_WIN_FONT_DIR, "CascadiaMono.ttf"),
            os.path.join(_WIN_FONT_DIR, "consola.ttf"),
        ),
        FONT_MEDIUM,
    )
else:
    FONT_BOLD = _pick_existing_font(
        (
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        ),
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    )
    FONT_REGULAR = _pick_existing_font(
        (
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        ),
        FONT_BOLD,
    )
    FONT_MEDIUM = _pick_existing_font(
        (
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Medium.ttc",
        ),
        FONT_REGULAR,
    )
    FONT_MONO = _pick_existing_font(
        (
            "/usr/share/fonts/TTF/JetBrainsMono-Medium.ttf",
            "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Regular.ttf",
            "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
        ),
        FONT_REGULAR,
    )

_BILI_PINK = (251, 114, 153)
_BILI_COIN_GOLD = (255, 214, 102)
_BILI_FAV_BLUE = (120, 214, 255)
_NO_LINE_START_PUNCT = frozenset("、，。：；！？）》】」』.,:;!?)]}")
_OPTICAL_HANG_OPENERS = frozenset("【《（「『")

_TWEMOJI_DIR = os.path.join(os.path.dirname(__file__), "..", "assets", "twemoji")
_TWEMOJI_CDN = "https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/svg"
_http_session: aiohttp.ClientSession | None = None
_http_session_loop: asyncio.AbstractEventLoop | None = None
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15, connect=5)
_TWEMOJI_TIMEOUT = aiohttp.ClientTimeout(total=2.5, connect=1.5)
_BV_RE = re.compile(r"BV[a-zA-Z0-9]{10,12}")
_EMOJI_CACHE_LIMIT = 256
_BBOX_CACHE_LIMIT = 4096
_CJK_WIDTH_CACHE_LIMIT = 64
_FONT_CACHE_LIMIT = 32
_emoji_img_cache: OrderedDict[str, tuple[Image.Image, int]] = OrderedDict()
_cache_lock = threading.RLock()
_font_local = threading.local()
_gradient_ramp_cache: OrderedDict[int, Image.Image] = OrderedDict()
_icon_cache: OrderedDict[tuple[str, int], Image.Image] = OrderedDict()
_GRADIENT_CACHE_LIMIT = 16
_ICON_CACHE_LIMIT = 32
_BASE_ICON_CACHE_LIMIT = 4
_GRADIENT_MASK_CACHE_LIMIT = 6
_AVATAR_MASK_CACHE_LIMIT = 16
_BAR_MASK_CACHE_LIMIT = 16
_ROUNDED_MASK_CACHE_LIMIT = 32
_ROUNDED_CORNER_CACHE_LIMIT = 16
_GLOW_MASK_CACHE_LIMIT = 32
_GLOW_TILE_CACHE_LIMIT = 16
_TONAL_GRAD_CACHE_LIMIT = 8
_TV_ICON_CACHE_LIMIT = 16
_LENGTH_CACHE_LIMIT = 4096
_base_icons: dict[str, Image.Image] = {}
_gradient_mask_cache: OrderedDict[tuple[int, int], tuple[int, Image.Image | None]] = OrderedDict()
_avatar_mask_cache: OrderedDict[int, Image.Image] = OrderedDict()
_bar_mask_cache: OrderedDict[tuple[int, int], Image.Image] = OrderedDict()
_rounded_mask_cache: OrderedDict[tuple[int, int, int], Image.Image] = OrderedDict()
_rounded_corner_cache: OrderedDict[int, Image.Image] = OrderedDict()
_glow_mask_cache: OrderedDict[tuple[int, int, int, int, int], tuple[int, Image.Image]] = OrderedDict()
_glow_tile_cache: OrderedDict[tuple[int, int, int], tuple[int, int, Image.Image]] = OrderedDict()
_tonal_top_grad_cache: OrderedDict[tuple[int, int], Image.Image] = OrderedDict()
_tonal_bot_grad_cache: OrderedDict[tuple[int, int], tuple[int, Image.Image | None]] = OrderedDict()
_tv_icon_cache: OrderedDict[int, Image.Image] = OrderedDict()
_length_cache: OrderedDict[tuple[Any, str], float] = OrderedDict()
_emoji_missing_until: OrderedDict[str, float] = OrderedDict()
_emoji_inflight: dict[str, asyncio.Task[None]] = {}
_emoji_disk_present: set[str] = set()
_EMOJI_MISSING_CACHE_LIMIT = 512
_B23_CACHE_LIMIT = 512
_B23_SUCCESS_TTL = 3600.0
_B23_FAILURE_TTL = 60.0
_b23_cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
_b23_inflight: dict[str, asyncio.Task[str | None]] = {}
_AVATAR_BYTES_CACHE_LIMIT = 128
_AVATAR_IMG_CACHE_LIMIT = 64
_AVATAR_BYTES_TTL = 1800.0
_avatar_bytes_cache: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_avatar_img_cache: OrderedDict[str, tuple[float, Image.Image]] = OrderedDict()
_render_executor: ThreadPoolExecutor | None = None
_render_executor_lock = threading.Lock()
_SVG_TOKEN_RE = re.compile(r"[MmZzLlHhVvCcSsQqTtAa]|[\d.eE+-]+")
_SVG_NUM_RE = re.compile(r"^[\d.eE+-]+$")


# -- SVG icon data from bili.html --

_SVG_VIEWS = {
    "viewBox": (0, 0, 20, 20),
    "paths": [
        "M10 4.040041666666666C7.897383333333334 4.040041666666666 6.061606666666667 4.147 4.765636666666667 4.252088333333334C3.806826666666667 4.32984 3.061106666666667 5.0637316666666665 2.9755000000000003 6.015921666666667C2.8803183333333333 7.074671666666667 2.791666666666667 8.471183333333332 2.791666666666667 9.998333333333333C2.791666666666667 11.525566666666668 2.8803183333333333 12.922083333333333 2.9755000000000003 13.9808C3.061106666666667 14.932983333333334 3.806826666666667 15.666916666666667 4.765636666666667 15.744683333333336C6.061611666666668 15.849716666666666 7.897383333333334 15.956666666666667 10 15.956666666666667C12.10285 15.956666666666667 13.93871666666667 15.849716666666666 15.234766666666667 15.74461666666667C16.193416666666668 15.66685 16.939000000000004 14.933216666666667 17.024583333333336 13.981216666666668C17.11975 12.922916666666667 17.208333333333332 11.526666666666666 17.208333333333332 9.998333333333333C17.208333333333332 8.470083333333333 17.11975 7.073818333333334 17.024583333333336 6.015513333333334C16.939000000000004 5.063538333333333 16.193416666666668 4.329865000000001 15.234766666666667 4.252118333333334C13.93871666666667 4.147016666666667 12.10285 4.040041666666666 10 4.040041666666666zM4.684808333333334 3.255365C6.001155 3.14862 7.864583333333334 3.0400416666666668 10 3.0400416666666668C12.13565 3.0400416666666668 13.999199999999998 3.148636666666667 15.315566666666667 3.2553900000000002C16.753416666666666 3.3720016666666672 17.890833333333333 4.483195 18.020583333333335 5.925965000000001C18.11766666666667 7.005906666666667 18.208333333333336 8.433 18.208333333333336 9.998333333333333C18.208333333333336 11.56375 18.11766666666667 12.990833333333335 18.020583333333335 14.0708C17.890833333333333 15.513533333333331 16.753416666666666 16.624733333333335 15.315566666666667 16.74138333333333C13.999199999999998 16.848116666666666 12.13565 16.95666666666667 10 16.95666666666667C7.864583333333334 16.95666666666667 6.001155 16.848116666666666 4.684808333333334 16.74135C3.246925 16.624666666666667 2.1091833333333335 15.513483333333333 1.9795 14.0708C1.8824166666666665 12.990833333333335 1.7916666666666667 11.56375 1.7916666666666667 9.998333333333333C1.7916666666666667 8.433 1.8824166666666665 7.005906666666667 1.9795 5.925965000000001C2.1091833333333335 4.483195 3.246925 3.372031666666666 4.684808333333334 3.255365z",
        "M12.23275 9.1962C12.851516666666667 9.553483333333332 12.851516666666667 10.44665 12.232683333333332 10.803866666666666L9.57975 12.335600000000001C8.960983333333335 12.692816666666667 8.1875 12.246250000000002 8.187503333333334 11.531733333333333L8.187503333333334 8.4684C8.187503333333334 7.753871666666667 8.960983333333335 7.307296666666667 9.57975 7.66456L12.23275 9.1962z",
    ],
    "evenodd": [True, False],
}

_SVG_LIKES = {
    "viewBox": (0, 0, 36, 36),
    "paths": [
        "M9.77234 30.8573V11.7471H7.54573C5.50932 11.7471 3.85742 13.3931 3.85742 15.425V27.1794C3.85742 29.2112 5.50932 30.8573 7.54573 30.8573H9.77234ZM11.9902 30.8573V11.7054C14.9897 10.627 16.6942 7.8853 17.1055 3.33591C17.2666 1.55463 18.9633 0.814421 20.5803 1.59505C22.1847 2.36964 23.243 4.32583 23.243 6.93947C23.243 8.50265 23.0478 10.1054 22.6582 11.7471H29.7324C31.7739 11.7471 33.4289 13.402 33.4289 15.4435C33.4289 15.7416 33.3928 16.0386 33.3215 16.328L30.9883 25.7957C30.2558 28.7683 27.5894 30.8573 24.528 30.8573H11.9911H11.9902Z",
    ],
    "evenodd": [True],
}

_SVG_COINS = {
    "viewBox": (0, 0, 28, 28),
    "paths": [
        "M14.045 25.5454C7.69377 25.5454 2.54504 20.3967 2.54504 14.0454C2.54504 7.69413 7.69377 2.54541 14.045 2.54541C20.3963 2.54541 25.545 7.69413 25.545 14.0454C25.545 17.0954 24.3334 20.0205 22.1768 22.1771C20.0201 24.3338 17.095 25.5454 14.045 25.5454ZM9.66202 6.81624H18.2761C18.825 6.81624 19.27 7.22183 19.27 7.72216C19.27 8.22248 18.825 8.62807 18.2761 8.62807H14.95V10.2903C17.989 10.4444 20.3766 12.9487 20.3855 15.9916V17.1995C20.3854 17.6997 19.9799 18.1052 19.4796 18.1052C18.9793 18.1052 18.5738 17.6997 18.5737 17.1995V15.9916C18.5667 13.9478 16.9882 12.2535 14.95 12.1022V20.5574C14.95 21.0577 14.5444 21.4633 14.0441 21.4633C13.5437 21.4633 13.1382 21.0577 13.1382 20.5574V12.1022C11.1 12.2535 9.52148 13.9478 9.51448 15.9916V17.1995C9.5144 17.6997 9.10883 18.1052 8.60856 18.1052C8.1083 18.1052 7.70273 17.6997 7.70265 17.1995V15.9916C7.71158 12.9487 10.0992 10.4444 13.1382 10.2903V8.62807H9.66202C9.11309 8.62807 8.66809 8.22248 8.66809 7.72216C8.66809 7.22183 9.11309 6.81624 9.66202 6.81624Z",
    ],
    "evenodd": [True],
}

_SVG_FAVS = {
    "viewBox": (0, 0, 28, 28),
    "paths": [
        "M19.8071 9.26152C18.7438 9.09915 17.7624 8.36846 17.3534 7.39421L15.4723 3.4972C14.8998 2.1982 13.1004 2.1982 12.4461 3.4972L10.6468 7.39421C10.1561 8.36846 9.25639 9.09915 8.19315 9.26152L3.94016 9.91102C2.63155 10.0734 2.05904 11.6972 3.04049 12.6714L6.23023 15.9189C6.96632 16.6496 7.29348 17.705 7.1299 18.7605L6.39381 23.307C6.14844 24.6872 7.62063 25.6614 8.84745 25.0119L12.4461 23.0634C13.4276 22.4951 14.6544 22.4951 15.6359 23.0634L19.2345 25.0119C20.4614 25.6614 21.8518 24.6872 21.6882 23.307L20.8703 18.7605C20.7051 17.705 21.0339 16.6496 21.77 15.9189L24.9597 12.6714C25.9412 11.6972 25.3687 10.0734 24.06 9.91102L19.8071 9.26152Z",
    ],
    "evenodd": [True],
}


# -- SVG path parser --


def _parse_svg_d(d: str) -> list[list[tuple[str, list[float]]]]:
    tokens = _SVG_TOKEN_RE.findall(d)
    subpaths: list[list[tuple[str, list[float]]]] = []
    current: list[tuple[str, list[float]]] = []
    i = 0
    while i < len(tokens):
        cmd = tokens[i]
        i += 1
        args: list[float] = []
        while i < len(tokens) and _SVG_NUM_RE.match(tokens[i]):
            args.append(float(tokens[i]))
            i += 1
        current.append((cmd, args))
        if cmd.upper() == "Z":
            subpaths.append(current)
            current = []
    if current:
        subpaths.append(current)
    return subpaths


def _eval_cubic(
    cx: float, cy: float, x1: float, y1: float, x2: float, y2: float, ex: float, ey: float, steps: int = 12
):
    for s in range(1, steps + 1):
        t = s / steps
        u = 1 - t
        px = u**3 * cx + 3 * u**2 * t * x1 + 3 * u * t**2 * x2 + t**3 * ex
        py = u**3 * cy + 3 * u**2 * t * y1 + 3 * u * t**2 * y2 + t**3 * ey
        yield px, py


def _svg_path_to_polygons(path_d: str, scale: float, ox: float, oy: float) -> list[list[tuple[float, float]]]:
    polygons: list[list[tuple[float, float]]] = []
    for subpath in _parse_svg_d(path_d):
        current: list[tuple[float, float]] = []
        cx = cy = sx = sy = 0.0
        for cmd, args in subpath:
            cmd_u = cmd.upper()
            if cmd_u == "M":
                if current:
                    polygons.append(current)
                    current = []
                cx = args[0] * scale + ox
                cy = args[1] * scale + oy
                sx, sy = cx, cy
                current.append((cx, cy))
            elif cmd_u == "L":
                for j in range(0, len(args), 2):
                    cx = args[j] * scale + ox
                    cy = args[j + 1] * scale + oy
                    current.append((cx, cy))
            elif cmd_u == "H":
                cx = args[0] * scale + ox
                current.append((cx, cy))
            elif cmd_u == "V":
                cy = args[0] * scale + oy
                current.append((cx, cy))
            elif cmd_u == "C":
                x1 = args[0] * scale + ox
                y1 = args[1] * scale + oy
                x2 = args[2] * scale + ox
                y2 = args[3] * scale + oy
                ex = args[4] * scale + ox
                ey = args[5] * scale + oy
                for px, py in _eval_cubic(cx, cy, x1, y1, x2, y2, ex, ey):
                    current.append((px, py))
                cx, cy = ex, ey
            elif cmd_u == "Z":
                current.append((sx, sy))
        if current:
            polygons.append(current)
    return polygons


def _polygon_area(poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def _point_in_polygon(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _svg_def_to_image(defn: dict[str, Any], size: int) -> Image.Image:
    vbx, vby, vbw, vbh = defn["viewBox"]
    scale = size / max(vbw, vbh)
    ox = (size - vbw * scale) / 2
    oy = (size - vbh * scale) / 2
    img = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(img)
    for pi, path_d in enumerate(defn["paths"]):
        polygons = _svg_path_to_polygons(path_d, scale, ox, oy)
        evenodd = defn["evenodd"][pi] if pi < len(defn["evenodd"]) else False
        if evenodd and len(polygons) >= 2:
            polygons.sort(key=_polygon_area, reverse=True)
            outer = polygons[0]
            draw.polygon(outer, fill=255)
            for inner in polygons[1:]:
                if len(inner) < 3:
                    continue
                if _point_in_polygon(inner[0][0], inner[0][1], outer):
                    mask = Image.new("L", (size, size), 0)
                    ImageDraw.Draw(mask).polygon(inner, fill=255)
                    img = ImageChops.subtract(img, mask)
                    draw = ImageDraw.Draw(img)
                else:
                    draw.polygon(inner, fill=255)
        else:
            for poly in polygons:
                if len(poly) >= 3:
                    draw.polygon(poly, fill=255)
    return img


_ICON_SIZE = 128
_SVG_DEFS = {"views": _SVG_VIEWS, "likes": _SVG_LIKES, "coins": _SVG_COINS, "favs": _SVG_FAVS}


def _base_icon(name: str) -> Image.Image:
    with _cache_lock:
        cached = _base_icons.get(name)
        if cached is None:
            cached = _svg_def_to_image(_SVG_DEFS[name], _ICON_SIZE)
            _base_icons[name] = cached
            while len(_base_icons) > _BASE_ICON_CACHE_LIMIT:
                _base_icons.pop(next(iter(_base_icons)))
        return cached


def _scaled_icon(name: str, size: int) -> Image.Image:
    key = (name, size)
    with _cache_lock:
        cached = _icon_cache.get(key)
        if cached is not None:
            _icon_cache.move_to_end(key)
            return cached
    icon = _base_icon(name).resize((size, size), Image.Resampling.LANCZOS)
    with _cache_lock:
        _icon_cache[key] = icon
        _icon_cache.move_to_end(key)
        while len(_icon_cache) > _ICON_CACHE_LIMIT:
            _icon_cache.popitem(last=False)
    return icon


def _tv_icon(size: int) -> Image.Image:
    """高分辨率抗锯齿 B站小电视单通道 L 蒙版。"""
    with _cache_lock:
        cached = _tv_icon_cache.get(size)
        if cached is not None:
            _tv_icon_cache.move_to_end(size)
            return cached
    ss = 4
    s = size * ss
    mask = Image.new("L", (s, s), 0)
    draw = ImageDraw.Draw(mask)
    stroke = max(ss, round(s * 0.095))
    draw.line((round(s * 0.28), round(s * 0.13), round(s * 0.42), round(s * 0.28)), fill=255, width=stroke)
    draw.line((round(s * 0.72), round(s * 0.13), round(s * 0.58), round(s * 0.28)), fill=255, width=stroke)
    draw.rounded_rectangle(
        (round(s * 0.10), round(s * 0.27), round(s * 0.90), round(s * 0.86)),
        radius=round(s * 0.16),
        outline=255,
        width=stroke,
    )
    draw.line((round(s * 0.30), round(s * 0.56), round(s * 0.41), round(s * 0.49)), fill=255, width=stroke)
    draw.line((round(s * 0.70), round(s * 0.56), round(s * 0.59), round(s * 0.49)), fill=255, width=stroke)
    icon = mask.resize((size, size), Image.Resampling.LANCZOS)
    with _cache_lock:
        _tv_icon_cache[size] = icon
        _tv_icon_cache.move_to_end(size)
        while len(_tv_icon_cache) > _TV_ICON_CACHE_LIMIT:
            _tv_icon_cache.popitem(last=False)
    return icon


def _icon_ink_mid(mask: Image.Image) -> float:
    """返回图标实际非零墨迹的垂直中心，用于与字形中线像素级对齐。"""
    bb = mask.getbbox()
    if bb is None:
        return mask.height / 2.0
    return (bb[1] + bb[3]) / 2.0


# -- emoji rendering --


_NON_STANDALONE_EMOJI_CPS: frozenset[int] = frozenset({0x200D, 0x20E3, 0xFE0F})
_BMP_EMOJI_SET: frozenset[int] = frozenset(
    (
        0xA9,
        0xAE,
        0x200D,
        0x203C,
        0x2049,
        0x20E3,
        0x2122,
        0x2139,
        0x2328,
        0x23CF,
        0x24C2,
        0x25B6,
        0x25C0,
        0x260E,
        0x2611,
        0x2618,
        0x261D,
        0x2620,
        0x2626,
        0x262A,
        0x2640,
        0x2642,
        0x2663,
        0x2668,
        0x267B,
        0x2699,
        0x26A7,
        0x26C8,
        0x26D1,
        0x26FD,
        0x2702,
        0x2705,
        0x270F,
        0x2712,
        0x2714,
        0x2716,
        0x271D,
        0x2721,
        0x2728,
        0x2744,
        0x2747,
        0x274C,
        0x274E,
        0x2757,
        0x27A1,
        0x27B0,
        0x27BF,
        0x2B50,
        0x2B55,
        0x3030,
        0x303D,
        0x3297,
        0x3299,
        0xFE0F,
    )
) | frozenset(
    code
    for start, end in (
        (0x2194, 0x219A),
        (0x21A9, 0x21AB),
        (0x231A, 0x231C),
        (0x23E9, 0x23F4),
        (0x23F8, 0x23FB),
        (0x25AA, 0x25AC),
        (0x25FB, 0x25FF),
        (0x2600, 0x2605),
        (0x2614, 0x2616),
        (0x2622, 0x2624),
        (0x262E, 0x2630),
        (0x2638, 0x263B),
        (0x2648, 0x2654),
        (0x265F, 0x2661),
        (0x2665, 0x2667),
        (0x267E, 0x2680),
        (0x2692, 0x2698),
        (0x269B, 0x269D),
        (0x26A0, 0x26A2),
        (0x26AA, 0x26AC),
        (0x26B0, 0x26B2),
        (0x26BD, 0x26BF),
        (0x26C4, 0x26C6),
        (0x26CE, 0x26D0),
        (0x26D3, 0x26D5),
        (0x26E9, 0x26EB),
        (0x26F0, 0x26F6),
        (0x26F7, 0x26FB),
        (0x2708, 0x270E),
        (0x2733, 0x2735),
        (0x2753, 0x2756),
        (0x2763, 0x2765),
        (0x2795, 0x2798),
        (0x2934, 0x2936),
        (0x2B05, 0x2B08),
        (0x2B1B, 0x2B1D),
    )
    for code in range(start, end)
)
_EMOJI_CLASS = "".join(re.escape(chr(code)) for code in sorted(_BMP_EMOJI_SET))
_EMOJI_RE = re.compile(f"[\\U00010000-\\U0010FFFF{_EMOJI_CLASS}]")
_cairosvg_mod: Any = None
_cairosvg_checked = False
_empty_emoji_1x1 = Image.new("RGBA", (1, 1), (0, 0, 0, 0))


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    if cp < 0x00A9 or 0x4E00 <= cp <= 0x9FFF:
        return False
    if cp > 0xFFFF:
        return True
    return cp in _BMP_EMOJI_SET


def _twemoji_svg(codepoint: str) -> bytes:
    path = os.path.join(_TWEMOJI_DIR, f"{codepoint}.svg")
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _emoji_codepoints(texts: list[str]) -> list[str]:
    codepoints: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for ch in text:
            if not _is_emoji(ch):
                continue
            if ord(ch) in _NON_STANDALONE_EMOJI_CPS:
                continue
            codepoint = f"{ord(ch):x}"
            if codepoint not in seen:
                seen.add(codepoint)
                codepoints.append(codepoint)
    return codepoints


def _write_cached_emoji(path: str, data: bytes) -> None:
    os.makedirs(_TWEMOJI_DIR, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


async def prefetch_emojis(texts: list[str]) -> None:
    now = time.monotonic()
    missing: list[tuple[str, str]] = []
    for codepoint in _emoji_codepoints(texts):
        path = os.path.join(_TWEMOJI_DIR, f"{codepoint}.svg")
        if path in _emoji_disk_present:
            continue
        if os.path.isfile(path):
            _emoji_disk_present.add(path)
            continue
        with _cache_lock:
            missing_until = _emoji_missing_until.get(path)
        if missing_until is not None and now < missing_until:
            continue
        missing.append((codepoint, path))
    if not missing:
        return
    session = await _get_session()
    semaphore = asyncio.Semaphore(6)

    async def download(codepoint: str, path: str) -> None:
        async with semaphore:
            try:
                async with session.get(
                    f"{_TWEMOJI_CDN}/{codepoint}.svg",
                    timeout=_TWEMOJI_TIMEOUT,
                ) as response:
                    if response.status != 200:
                        ttl = 3600.0 if response.status in (404, 410) else 120.0
                        _remember_missing_emoji(path, time.monotonic() + ttl)
                        return
                    data = await response.read()
            except (TimeoutError, aiohttp.ClientError, OSError):
                _remember_missing_emoji(path, time.monotonic() + 120.0)
                return
            if data:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(_write_cached_emoji, path, data)
                    _emoji_disk_present.add(path)
                    with _cache_lock:
                        _emoji_missing_until.pop(path, None)

    async def shared_download(codepoint: str, path: str) -> None:
        task = _emoji_inflight.get(path)
        if task is None:
            task = asyncio.create_task(download(codepoint, path))
            _emoji_inflight[path] = task
            task.add_done_callback(lambda _done: _emoji_inflight.pop(path, None))
        await asyncio.shield(task)

    await asyncio.gather(*(shared_download(codepoint, path) for codepoint, path in missing))


def _remember_missing_emoji(path: str, until: float) -> None:
    with _cache_lock:
        _emoji_missing_until[path] = until
        _emoji_missing_until.move_to_end(path)
        while len(_emoji_missing_until) > _EMOJI_MISSING_CACHE_LIMIT:
            _emoji_missing_until.popitem(last=False)


def _emoji_image(codepoint: str, size: int) -> tuple[Image.Image, int]:
    if int(codepoint, 16) in _NON_STANDALONE_EMOJI_CPS:
        return _empty_emoji_1x1, 0
    key = f"{codepoint}_{size}"
    with _cache_lock:
        cached = _emoji_img_cache.get(key)
        if cached is not None:
            _emoji_img_cache.move_to_end(key)
            return cached
    svg_data = _twemoji_svg(codepoint)
    if not svg_data:
        empty = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        _store_emoji_image(key, empty, 0)
        return empty, 0
    global _cairosvg_mod, _cairosvg_checked
    if not _cairosvg_checked:
        with _cache_lock:
            if not _cairosvg_checked:
                with contextlib.suppress(ImportError):
                    import cairosvg

                    _cairosvg_mod = cairosvg
                _cairosvg_checked = True
    try:
        if _cairosvg_mod is None:
            raise ImportError
        png = _cairosvg_mod.svg2png(bytestring=svg_data, output_width=size, output_height=size)
    except (ImportError, OSError):
        empty = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        _store_emoji_image(key, empty, 0)
        return empty, 0
    if png is None:
        empty = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        _store_emoji_image(key, empty, 0)
        return empty, 0
    with Image.open(BytesIO(png)) as raw:
        img = raw.convert("RGBA")
    bbox = img.getbbox()
    content_w = bbox[2] - bbox[0] if bbox else size
    _store_emoji_image(key, img, content_w)
    return img, content_w


def _store_emoji_image(key: str, image: Image.Image, content_w: int) -> None:
    with _cache_lock:
        _emoji_img_cache[key] = (image, content_w)
        _emoji_img_cache.move_to_end(key)
        while len(_emoji_img_cache) > _EMOJI_CACHE_LIMIT:
            _emoji_img_cache.popitem(last=False)


# -- rendering helpers --


def _scale(h: int, ratio: float) -> int:
    return max(1, round(h * ratio))


def _load_font(path: str, size: int) -> _Font:
    cached_fonts = getattr(_font_local, "fonts", None)
    if cached_fonts is None:
        cache: OrderedDict[tuple[str, int], _Font] = OrderedDict()
        _font_local.fonts = cache
    else:
        cache = cast(OrderedDict[tuple[str, int], _Font], cached_fonts)
    key = (path, size)
    cached = cache.get(key)
    if cached is not None:
        cache.move_to_end(key)
        return cached
    font: _Font | None = None
    layout_basic = getattr(ImageFont, "Layout", None)
    basic_engine = getattr(layout_basic, "BASIC", None) if layout_basic is not None else None
    for candidate in dict.fromkeys((path, FONT_REGULAR, FONT_BOLD)):
        try:
            if basic_engine is not None:
                font = ImageFont.truetype(candidate, size, index=0, layout_engine=basic_engine)
            else:
                font = ImageFont.truetype(candidate, size, index=0)
            break
        except (OSError, TypeError):
            try:
                font = ImageFont.truetype(candidate, size, index=0)
                break
            except OSError:
                continue
    if font is None:
        font = ImageFont.load_default(size=size)
    cache[key] = font
    while len(cache) > _FONT_CACHE_LIMIT:
        cache.popitem(last=False)
    return font


_WRAP_UNIT_RE = re.compile(r"[A-Za-z0-9._'-]+|.", re.DOTALL)


def _wrap_units(text: str) -> Iterator[str]:
    """换行单元:连续 ASCII 字母/数字(含 ._'- 等)组成单词避免词中断行,其余(CJK、emoji、空格)逐字符。"""
    return (match.group(0) for match in _WRAP_UNIT_RE.finditer(text))


def _wrap_by_units(
    text: str,
    measure: Callable[[str], float],
    max_width: float,
    max_lines: int | None = None,
    unit_measure: Callable[[str], float] | None = None,
) -> list[str]:
    if max_lines is not None and max_lines <= 0:
        return []
    lines: list[str] = []
    current = ""
    current_w = 0.0

    def unit_width(unit: str) -> float:
        return unit_measure(unit) if unit_measure is not None else measure(unit)

    def candidate_width(unit: str) -> float:
        return current_w + unit_width(unit) if unit_measure is not None else measure(current + unit)

    def take_line() -> bool:
        nonlocal current, current_w
        if current:
            lines.append(current)
            current = ""
            current_w = 0.0
        return max_lines is not None and len(lines) >= max_lines

    for unit in _wrap_units(text):
        unit_w = unit_width(unit) if unit_measure is not None else 0.0
        candidate_w = current_w + unit_w if unit_measure is not None else measure(current + unit)
        if candidate_w <= max_width:
            current += unit
            current_w = candidate_w
            continue
        if take_line():
            return lines
        if unit == " ":
            continue
        if unit_measure is None:
            unit_w = unit_width(unit)
        if unit_w <= max_width:
            current = unit.lstrip(" ")
            current_w = unit_width(current)
            continue
        for ch in unit:  # 单元自身超宽(如无空格长串)时退回逐字符断行
            char_w = unit_width(ch)
            candidate_w = current_w + char_w if unit_measure is not None else measure(current + ch)
            if candidate_w <= max_width:
                current += ch
                current_w = candidate_w
            else:
                if take_line():
                    return lines
                current = ch
                current_w = char_w
    if current and (max_lines is None or len(lines) < max_lines):
        lines.append(current)
    return lines[:max_lines] if max_lines is not None else lines


def _cached_length(font: _Font, unit: str) -> float:
    key = (_font_key(font), unit)
    with _cache_lock:
        cached = _length_cache.get(key)
        if cached is not None:
            _length_cache.move_to_end(key)
            return cached
    width = float(font.getlength(unit))
    with _cache_lock:
        _length_cache[key] = width
        _length_cache.move_to_end(key)
        while len(_length_cache) > _LENGTH_CACHE_LIMIT:
            _length_cache.popitem(last=False)
    return width


def _wrap_text(text: str, font: _Font, max_width: float, max_lines: int | None = None) -> list[str]:
    if not text:
        return []
    return _wrap_by_units(
        text,
        font.getlength,
        max_width,
        max_lines=max_lines,
        unit_measure=lambda unit: _cached_length(font, unit),
    )


def _fmt_num(n: int) -> str:
    if n < 0:
        return "-"
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return f"{n:,}"


def _fmt_duration(seconds: Any) -> str:
    try:
        sec = int(seconds)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    minutes, rem = divmod(sec, 60)
    hours, minutes = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{rem:02d}"
    return f"{minutes:02d}:{rem:02d}"


def _fmt_date(pubdate: Any) -> str:
    try:
        ts = int(pubdate)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d")


def _video_zone(info: dict[str, Any]) -> str:
    for key in ("tname_v2", "tname"):
        value = str(info.get(key) or "").strip()
        if value:
            return value
    return ""


def _clean_desc(desc: Any) -> str:
    text = " ".join(str(desc or "").replace("\r\n", "\n").replace("\n", " ").split())
    if text in ("", "-"):
        return ""
    return text


# -- OKLCH Tonal Borderless palette & surfaces --


def _clamp_f(value: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, value))


def _srgb_to_linear(channel: float) -> float:
    v = channel / 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(value: float) -> float:
    return 12.92 * value if value <= 0.0031308 else 1.055 * (value ** (1.0 / 2.4)) - 0.055


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def _rgb_to_oklch(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    r = _srgb_to_linear(rgb[0])
    g = _srgb_to_linear(rgb[1])
    b = _srgb_to_linear(rgb[2])
    l_ = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m_ = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s_ = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    lightness = 0.2104542553 * l_ + 0.793617785 * m_ - 0.0040720468 * s_
    a_axis = 1.9779984951 * l_ - 2.428592205 * m_ + 0.4505937099 * s_
    b_axis = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.808675766 * s_
    hue = math.degrees(math.atan2(b_axis, a_axis))
    if hue < 0:
        hue += 360.0
    return lightness, math.hypot(a_axis, b_axis), hue


def _oklch_to_linear(lightness: float, chroma: float, hue: float) -> tuple[float, float, float]:
    rad = math.radians(hue)
    a_axis = chroma * math.cos(rad)
    b_axis = chroma * math.sin(rad)
    l_ = lightness + 0.3963377774 * a_axis + 0.2158037573 * b_axis
    m_ = lightness - 0.1055613458 * a_axis - 0.0638541728 * b_axis
    s_ = lightness - 0.0894841775 * a_axis - 1.291485548 * b_axis
    l3, m3, s3 = l_**3, m_**3, s_**3
    return (
        4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3,
        -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3,
        -0.0041960863 * l3 - 0.7034186147 * m3 + 1.707614701 * s3,
    )


def _oklch_to_rgb(lightness: float, chroma: float, hue: float) -> tuple[int, int, int]:
    def in_gamut(channels: tuple[float, float, float]) -> bool:
        return all(-0.0005 <= ch <= 1.0005 for ch in channels)

    linear = _oklch_to_linear(lightness, chroma, hue)
    if not in_gamut(linear):
        lo, hi = 0.0, chroma
        for _ in range(20):
            mid = (lo + hi) / 2.0
            if in_gamut(_oklch_to_linear(lightness, mid, hue)):
                lo = mid
            else:
                hi = mid
        linear = _oklch_to_linear(lightness, lo, hue)
    return (
        round(_clamp_f(_linear_to_srgb(_clamp_f(linear[0], 0.0, 1.0)) * 255.0, 0.0, 255.0)),
        round(_clamp_f(_linear_to_srgb(_clamp_f(linear[1], 0.0, 1.0)) * 255.0, 0.0, 255.0)),
        round(_clamp_f(_linear_to_srgb(_clamp_f(linear[2], 0.0, 1.0)) * 255.0, 0.0, 255.0)),
    )


def _extract_cover_seed(cover: Image.Image) -> tuple[int, int, int]:
    small = cover.resize((48, 27), Image.Resampling.NEAREST)
    if small.mode != "RGB":
        small = small.convert("RGB")
    raw = small.tobytes()
    buckets: dict[int, list[tuple[int, int, int, float]]] = {}
    for idx in range(0, len(raw), 3):
        r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
        hue, sat, val = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        if sat > 0.16 and 0.14 < val < 0.90:
            bucket = int(hue * 24) % 24
            buckets.setdefault(bucket, []).append((r, g, b, sat))
    if not buckets:
        return (25, 73, 133)

    def _bucket_score(pts: list[tuple[int, int, int, float]]) -> float:
        return len(pts) * (sum(p[3] for p in pts) / len(pts)) ** 0.5

    best = max(buckets.values(), key=_bucket_score)
    count = len(best)
    return (
        round(sum(p[0] for p in best) / count),
        round(sum(p[1] for p in best) / count),
        round(sum(p[2] for p in best) / count),
    )


def _make_tonal_palette(cover: Image.Image) -> dict[str, tuple[int, int, int]]:
    """基于封面种子色生成 Tonal Borderless 深色 OKLCH 色板。"""
    seed_l, chroma, hue = _rgb_to_oklch(_extract_cover_seed(cover))
    primary_chroma = _clamp_f(chroma, 0.02, 0.16)

    def limited(factor: float, cap: float) -> float:
        return min(chroma * factor, cap)

    def ok(lightness: float, ch: float) -> tuple[int, int, int]:
        return _oklch_to_rgb(lightness, ch, hue)

    accent_l = _clamp_f(seed_l, 0.64, 0.80)
    return {
        "bg": ok(0.16, limited(0.12, 0.014)),
        "surface1": ok(0.20, limited(0.16, 0.018)),
        "surface2": ok(0.24, limited(0.20, 0.022)),
        "on": ok(0.95, limited(0.04, 0.008)),
        "on2": ok(0.80, limited(0.12, 0.020)),
        "on3": ok(0.64, limited(0.12, 0.022)),
        "primary": ok(0.80, primary_chroma * 0.85),
        "primary_container": ok(0.38, primary_chroma * 0.80),
        "on_primary_container": ok(0.93, primary_chroma * 0.30),
        "accent": ok(accent_l, max(chroma, 0.08)),
    }


def _smoothstep_ramp(height: int, stops: tuple[tuple[float, float], ...]) -> Image.Image:
    ramp = Image.new("L", (1, height), 0)
    values: list[int] = []
    denom = max(1, height - 1)
    for y in range(height):
        t = y / denom
        alpha = stops[-1][1]
        for i in range(len(stops) - 1):
            t0, a0 = stops[i]
            t1, a1 = stops[i + 1]
            if t0 <= t <= t1:
                u = (t - t0) / max(1e-6, t1 - t0)
                u = u * u * (3.0 - 2.0 * u)
                alpha = a0 + (a1 - a0) * u
                break
        values.append(max(0, min(255, round(alpha * 255))))
    ramp.putdata(values)
    return ramp


def _tonal_top_grad_mask(w: int, top_h: int) -> Image.Image:
    key = (w, top_h)
    with _cache_lock:
        cached = _tonal_top_grad_cache.get(key)
        if cached is not None:
            _tonal_top_grad_cache.move_to_end(key)
            return cached
    ramp = _smoothstep_ramp(max(2, top_h), ((0.0, 0.56), (1.0, 0.0)))
    mask = ramp.resize((w, max(2, top_h)), Image.Resampling.BILINEAR)
    with _cache_lock:
        _tonal_top_grad_cache[key] = mask
        _tonal_top_grad_cache.move_to_end(key)
        while len(_tonal_top_grad_cache) > _TONAL_GRAD_CACHE_LIMIT:
            _tonal_top_grad_cache.popitem(last=False)
    return mask


def _tonal_bot_grad_mask(w: int, h: int) -> tuple[int, Image.Image | None]:
    key = (w, h)
    with _cache_lock:
        cached = _tonal_bot_grad_cache.get(key)
        if cached is not None:
            _tonal_bot_grad_cache.move_to_end(key)
            return cached
    start = int(h * 0.38)
    grad_h = h - start
    if grad_h <= 1:
        result: tuple[int, Image.Image | None] = (start, None)
    else:
        # 归一化到 [0.38, 1.0] 区间内的平滑四段曲线
        ramp = _smoothstep_ramp(grad_h, ((0.0, 0.0), (0.38, 0.52), (0.69, 0.89), (1.0, 0.96)))
        result = (start, ramp.resize((w, grad_h), Image.Resampling.BILINEAR))
    with _cache_lock:
        _tonal_bot_grad_cache[key] = result
        _tonal_bot_grad_cache.move_to_end(key)
        while len(_tonal_bot_grad_cache) > _TONAL_GRAD_CACHE_LIMIT:
            _tonal_bot_grad_cache.popitem(last=False)
    return result


def _rounded_corner_tile(r: int) -> Image.Image:
    with _cache_lock:
        cached = _rounded_corner_cache.get(r)
        if cached is not None:
            _rounded_corner_cache.move_to_end(r)
            return cached
    size = r * 2 + 1
    ss = 2
    hi = Image.new("L", (size * ss, size * ss), 0)
    ImageDraw.Draw(hi).rounded_rectangle((0, 0, size * ss - 1, size * ss - 1), radius=r * ss, fill=255)
    tile = hi.resize((size, size), Image.Resampling.LANCZOS)
    with _cache_lock:
        _rounded_corner_cache[r] = tile
        _rounded_corner_cache.move_to_end(r)
        while len(_rounded_corner_cache) > _ROUNDED_CORNER_CACHE_LIMIT:
            _rounded_corner_cache.popitem(last=False)
    return tile


def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    r = max(0, min(radius, w // 2, h // 2))
    key = (w, h, r)
    with _cache_lock:
        cached = _rounded_mask_cache.get(key)
        if cached is not None:
            _rounded_mask_cache.move_to_end(key)
            return cached
    if r == 0:
        mask = Image.new("L", (w, h), 255)
    elif w >= r * 2 and h >= r * 2:
        tile = _rounded_corner_tile(r)
        s = tile.width
        mask = Image.new("L", (w, h), 255)
        mask.paste(tile.crop((0, 0, r, r)), (0, 0))
        mask.paste(tile.crop((s - r, 0, s, r)), (w - r, 0))
        mask.paste(tile.crop((0, s - r, r, s)), (0, h - r))
        mask.paste(tile.crop((s - r, s - r, s, s)), (w - r, h - r))
    else:
        ss = 2
        hi = Image.new("L", (w * ss, h * ss), 0)
        ImageDraw.Draw(hi).rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), radius=r * ss, fill=255)
        mask = hi.resize((w, h), Image.Resampling.LANCZOS)
    with _cache_lock:
        _rounded_mask_cache[key] = mask
        _rounded_mask_cache.move_to_end(key)
        while len(_rounded_mask_cache) > _ROUNDED_MASK_CACHE_LIMIT:
            _rounded_mask_cache.popitem(last=False)
    return mask


def _glow_tile(r: int, tight_blur: int, ambient_blur: int) -> tuple[int, int, Image.Image]:
    """按 (radius, tight_blur, ambient_blur) 缓存九宫格发光小瓦片，支持任意宽高的毫秒级拼接。"""
    key = (r, tight_blur, ambient_blur)
    with _cache_lock:
        cached = _glow_tile_cache.get(key)
        if cached is not None:
            _glow_tile_cache.move_to_end(key)
            return cached
    pad = max(12, ambient_blur * 2)
    corner = r + pad + 1
    inner = r * 2 + 3
    tw = inner + pad * 2
    base = _rounded_mask(inner, inner, r)

    tight = Image.new("L", (tw, tw), 0)
    tight.paste(base.point(lambda p: (p * 138) // 255), (pad, pad))
    tight = tight.filter(ImageFilter.GaussianBlur(max(1, tight_blur)))

    sw = max(2, tw // 2)
    amb_small = Image.new("L", (sw, sw), 0)
    base_small = base.resize((max(1, inner // 2), max(1, inner // 2)), Image.Resampling.BILINEAR)
    amb_small.paste(base_small.point(lambda p: (p * 74) // 255), (pad // 2, pad // 2))
    amb_small = amb_small.filter(ImageFilter.GaussianBlur(max(1, ambient_blur // 2)))
    ambient = amb_small.resize((tw, tw), Image.Resampling.BILINEAR)

    tile = ImageChops.lighter(tight, ambient)
    result = (pad, corner, tile)
    with _cache_lock:
        _glow_tile_cache[key] = result
        _glow_tile_cache.move_to_end(key)
        while len(_glow_tile_cache) > _GLOW_TILE_CACHE_LIMIT:
            _glow_tile_cache.popitem(last=False)
    return result


def _glow_mask(w: int, h: int, radius: int, tight_blur: int, ambient_blur: int) -> tuple[int, Image.Image]:
    """生成 Tonal Borderless 双层同色弥散外发光的单通道 L 蒙版（优先九宫格拼接避免重复模糊）。"""
    r = max(0, min(radius, w // 2, h // 2))
    key = (w, h, r, tight_blur, ambient_blur)
    with _cache_lock:
        cached = _glow_mask_cache.get(key)
        if cached is not None:
            _glow_mask_cache.move_to_end(key)
            return cached

    pad, corner, tile = _glow_tile(r, tight_blur, ambient_blur)
    tw, th = w + pad * 2, h + pad * 2
    ts = tile.width
    mid_w = tw - corner * 2
    mid_h = th - corner * 2

    if mid_w >= 0 and mid_h >= 0:
        center_px = tile.getpixel((ts // 2, ts // 2))
        fill_val = center_px if isinstance(center_px, int) else 0
        combined = Image.new("L", (tw, th), fill_val)
        # 4 corners
        combined.paste(tile.crop((0, 0, corner, corner)), (0, 0))
        combined.paste(tile.crop((ts - corner, 0, ts, corner)), (tw - corner, 0))
        combined.paste(tile.crop((0, ts - corner, corner, ts)), (0, th - corner))
        combined.paste(tile.crop((ts - corner, ts - corner, ts, ts)), (tw - corner, th - corner))
        # top & bottom strips
        if mid_w > 0:
            mid_x = ts // 2
            top_strip = tile.crop((mid_x, 0, mid_x + 1, corner)).resize((mid_w, corner), Image.Resampling.NEAREST)
            bot_strip = tile.crop((mid_x, ts - corner, mid_x + 1, ts)).resize((mid_w, corner), Image.Resampling.NEAREST)
            combined.paste(top_strip, (corner, 0))
            combined.paste(bot_strip, (corner, th - corner))
        # left & right strips
        if mid_h > 0:
            mid_y = ts // 2
            left_strip = tile.crop((0, mid_y, corner, mid_y + 1)).resize((corner, mid_h), Image.Resampling.NEAREST)
            right_strip = tile.crop((ts - corner, mid_y, ts, mid_y + 1)).resize(
                (corner, mid_h), Image.Resampling.NEAREST
            )
            combined.paste(left_strip, (0, corner))
            combined.paste(right_strip, (tw - corner, corner))
    else:
        base = _rounded_mask(w, h, r)
        tight = Image.new("L", (tw, th), 0)
        tight.paste(base.point(lambda p: (p * 138) // 255), (pad, pad))
        tight = tight.filter(ImageFilter.GaussianBlur(max(1, tight_blur)))
        sw, sh = max(2, tw // 2), max(2, th // 2)
        amb_small = Image.new("L", (sw, sh), 0)
        base_small = base.resize((max(1, w // 2), max(1, h // 2)), Image.Resampling.BILINEAR)
        amb_small.paste(base_small.point(lambda p: (p * 74) // 255), (pad // 2, pad // 2))
        amb_small = amb_small.filter(ImageFilter.GaussianBlur(max(1, ambient_blur // 2)))
        ambient = amb_small.resize((tw, th), Image.Resampling.BILINEAR)
        combined = ImageChops.lighter(tight, ambient)

    result = (pad, combined)
    with _cache_lock:
        _glow_mask_cache[key] = result
        _glow_mask_cache.move_to_end(key)
        while len(_glow_mask_cache) > _GLOW_MASK_CACHE_LIMIT:
            _glow_mask_cache.popitem(last=False)
    return result


def _paste_tonal_surface(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    fill_rgb: tuple[int, int, int],
    *,
    fill_alpha: float = 0.78,
    blur_radius: int = 8,
    glow_scale: float = 1.0,
) -> None:
    """在 RGB 画布上原地合成无边框同色弥散表面（零硬描边 + 半分辨率轻模糊融合 + 双层同色发光）。"""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return

    if glow_scale > 0:
        tight_b = max(2, round(6 * glow_scale))
        amb_b = max(6, round(18 * glow_scale))
        pad, gmask = _glow_mask(w, h, radius, tight_b, amb_b)
        gx0, gy0 = x0 - pad, y0 - pad
        gx1, gy1 = gx0 + gmask.width, gy0 + gmask.height
        cx0, cy0 = max(0, gx0), max(0, gy0)
        cx1, cy1 = min(canvas.width, gx1), min(canvas.height, gy1)
        if cx1 > cx0 and cy1 > cy0:
            cropped = gmask.crop((cx0 - gx0, cy0 - gy0, cx1 - gx0, cy1 - gy0))
            canvas.paste(fill_rgb, (cx0, cy0), cropped)

    cx0, cy0 = max(0, x0), max(0, y0)
    cx1, cy1 = min(canvas.width, x1), min(canvas.height, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        return
    region = canvas.crop((cx0, cy0, cx1, cy1))
    rw, rh = region.size
    alpha = _clamp_f(fill_alpha, 0.0, 1.0)
    if blur_radius > 0 and rw >= 4 and rh >= 4:
        sw, sh = max(2, rw // 2), max(2, rh // 2)
        small = region.resize((sw, sh), Image.Resampling.BILINEAR)
        small = small.filter(ImageFilter.GaussianBlur(max(1.0, blur_radius / 2.0)))
        # 线性混合与双线性插值可交换：在半分辨率下混合减少 75% 像素计算
        small = Image.blend(small, Image.new("RGB", (sw, sh), fill_rgb), alpha)
        blended = small.resize((rw, rh), Image.Resampling.BILINEAR)
    else:
        blended = Image.blend(region, Image.new("RGB", (rw, rh), fill_rgb), alpha)
    mask = _rounded_mask(w, h, radius)
    if (cx0, cy0, cx1, cy1) != (x0, y0, x1, y1):
        mask = mask.crop((cx0 - x0, cy0 - y0, cx1 - x0, cy1 - y0))
    canvas.paste(blended, (cx0, cy0), mask)


def _paste_glowing_bar(
    canvas: Image.Image,
    xy: tuple[int, int],
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    if w <= 0 or h <= 0:
        return
    x, y = xy
    radius = max(1, min(w, h) // 2)
    mask = _rounded_mask(w, h, radius)
    pad = max(8, w * 3)
    glow = Image.new("L", (w + pad * 2, h + pad * 2), 0)
    glow.paste(mask.point(lambda p: (p * 125) // 255), (pad, pad))
    glow = glow.filter(ImageFilter.GaussianBlur(max(2, pad // 2)))
    gx0, gy0 = x - pad, y - pad
    cx0, cy0 = max(0, gx0), max(0, gy0)
    cx1, cy1 = min(canvas.width, gx0 + glow.width), min(canvas.height, gy0 + glow.height)
    if cx1 > cx0 and cy1 > cy0:
        canvas.paste(color, (cx0, cy0), glow.crop((cx0 - gx0, cy0 - gy0, cx1 - gx0, cy1 - gy0)))
    canvas.paste(color, (x, y), mask)


def _paste_avatar_halo(
    canvas: Image.Image,
    xy: tuple[int, int],
    size: int,
    halo_rgb: tuple[int, int, int],
) -> None:
    x, y = xy
    ring_size = size + 6
    pad = max(10, round(size * 0.25))
    halo = Image.new("L", (ring_size + pad * 2, ring_size + pad * 2), 0)
    ring_mask = _rounded_mask(ring_size, ring_size, ring_size // 2)
    halo.paste(ring_mask.point(lambda p: (p * 115) // 255), (pad, pad))
    halo = halo.filter(ImageFilter.GaussianBlur(max(3, round(size * 0.12))))
    gx0, gy0 = x - 3 - pad, y - 3 - pad
    cx0, cy0 = max(0, gx0), max(0, gy0)
    cx1, cy1 = min(canvas.width, gx0 + halo.width), min(canvas.height, gy0 + halo.height)
    if cx1 > cx0 and cy1 > cy0:
        canvas.paste(halo_rgb, (cx0, cy0), halo.crop((cx0 - gx0, cy0 - gy0, cx1 - gx0, cy1 - gy0)))


def _optical_x(x: float, text: str, font: _Font) -> float:
    """对行首全角开括号（如【《（「）做视觉悬挂对齐，避免左侧显缩进。"""
    if text and text[0] in _OPTICAL_HANG_OPENERS:
        bb = font.getbbox(text[0])
        return x - bb[0] * 0.78
    return x


def _wrap_mixed_ellipsis(
    text: str,
    font: _Font,
    max_width: float,
    emoji_size: int,
    max_lines: int,
) -> list[str]:
    """中英混排自动折行：带安全前窗截断、避头点禁则与超出省略号。"""
    clean = " ".join(text.replace("\r\n", "\n").replace("\n", " ").split())
    if not clean or max_lines <= 0:
        return []
    # 安全前窗：避免 2000 字长简介尾部 emoji 触发前几行的慢路径 emoji 折行
    char_budget = max(256, max_lines * 96)
    truncated_input = len(clean) > char_budget
    window = clean[:char_budget] if truncated_input else clean
    raw_lines = _wrap_text_mixed(window, font, max_width, emoji_size, max_lines=max_lines + 2)
    fixed: list[str] = []
    for line in raw_lines:
        if fixed and line and line[0] in _NO_LINE_START_PUNCT:
            fixed[-1] = fixed[-1] + line[0]
            rest = line[1:].lstrip()
            if rest:
                fixed.append(rest)
        else:
            fixed.append(line)
    if len(fixed) <= max_lines and not truncated_input:
        return fixed
    kept = fixed[:max_lines]
    last = kept[-1].rstrip()
    ellipsis = "…"
    while last and _mixed_width(last + ellipsis, font, emoji_size) > max_width:
        last = last[:-1].rstrip()
    kept[-1] = (last + ellipsis) if last else ellipsis
    return kept


def _truncate_mixed(text: str, font: _Font, max_width: float, emoji_size: int) -> str:
    if not text or max_width <= 0:
        return ""
    if _mixed_width(text, font, emoji_size) <= max_width:
        return text
    ellipsis = "…"
    trimmed = text.rstrip()
    while trimmed and _mixed_width(trimmed + ellipsis, font, emoji_size) > max_width:
        trimmed = trimmed[:-1].rstrip()
    return (trimmed + ellipsis) if trimmed else ellipsis


def _ref_ink_mid(font: _Font, sample: str) -> float:
    bb = font.getbbox(sample)
    return (bb[1] + bb[3]) / 2.0


def _ref_ink_height(font: _Font, sample: str) -> float:
    bb = font.getbbox(sample)
    return float(bb[3] - bb[1])


def _draw_tonal_pill(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font: _Font,
    *,
    fill_rgb: tuple[int, int, int],
    fg_rgb: tuple[int, int, int],
    fill_alpha: float,
    pad_x: int,
    pad_y: int,
    ref_sample: str,
    icon_mask: Image.Image | None = None,
    icon_rgb: tuple[int, int, int] | None = None,
    icon_gap: int = 0,
    icon_y_bias: float = 0.0,
    glow_scale: float = 1.0,
) -> tuple[int, int]:
    """绘制像素级视觉居中的无边框胶囊（图标墨迹中线与字形参考中线严格对齐）。"""
    x, y = xy
    text_w = font.getlength(text)
    ref_h = _ref_ink_height(font, ref_sample)
    icon_w = (icon_mask.width + icon_gap) if icon_mask is not None else 0
    pill_w = round(pad_x * 2 + icon_w + text_w)
    pill_h = round(pad_y * 2 + max(ref_h, float(icon_mask.height if icon_mask is not None else 0)))
    _paste_tonal_surface(
        canvas,
        (x, y, x + pill_w, y + pill_h),
        radius=pill_h // 2,
        fill_rgb=fill_rgb,
        fill_alpha=fill_alpha,
        blur_radius=8,
        glow_scale=glow_scale,
    )
    mid_y = y + pill_h / 2.0
    cursor_x = float(x + pad_x)
    if icon_mask is not None and icon_rgb is not None:
        icon_y = round(mid_y - _icon_ink_mid(icon_mask) + icon_y_bias)
        canvas.paste(icon_rgb, (round(cursor_x), icon_y), icon_mask)
        cursor_x += icon_mask.width + icon_gap
    text_y = round(mid_y - _ref_ink_mid(font, ref_sample))
    draw.text((round(cursor_x), text_y), text, font=font, fill=fg_rgb)
    return pill_w, pill_h


def _gradient_ramp(grad_h: int) -> Image.Image:
    with _cache_lock:
        cached = _gradient_ramp_cache.get(grad_h)
        if cached is not None:
            _gradient_ramp_cache.move_to_end(grad_h)
            return cached
    ramp = Image.new("L", (1, grad_h))
    ramp.putdata([round(255 * min((y / (grad_h - 1)) ** 1.5, 1.0) * 0.9) for y in range(grad_h)])
    with _cache_lock:
        _gradient_ramp_cache[grad_h] = ramp
        _gradient_ramp_cache.move_to_end(grad_h)
        while len(_gradient_ramp_cache) > _GRADIENT_CACHE_LIMIT:
            _gradient_ramp_cache.popitem(last=False)
    return ramp


def _gradient_mask(w: int, h: int) -> tuple[int, Image.Image | None]:
    key = (w, h)
    with _cache_lock:
        cached = _gradient_mask_cache.get(key)
        if cached is not None:
            _gradient_mask_cache.move_to_end(key)
            return cached
    start = int(h * 0.5)
    grad_h = h - start
    if grad_h <= 1:
        result = (start, None)
    else:
        result = (start, _gradient_ramp(grad_h).resize((w, grad_h), Image.Resampling.BILINEAR))
    with _cache_lock:
        _gradient_mask_cache[key] = result
        _gradient_mask_cache.move_to_end(key)
        while len(_gradient_mask_cache) > _GRADIENT_MASK_CACHE_LIMIT:
            _gradient_mask_cache.popitem(last=False)
    return result


def _gradient(w: int, h: int) -> Image.Image:
    """兼容入口；渲染热路径直接使用下半区 alpha mask。"""
    start, alpha = _gradient_mask(w, h)
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if alpha is not None:
        overlay.paste((0, 0, 0, 255), (0, start, w, h), alpha)
    return overlay


def _circle_mask(target_size: int) -> Image.Image:
    with _cache_lock:
        cached = _avatar_mask_cache.get(target_size)
        if cached is not None:
            _avatar_mask_cache.move_to_end(target_size)
            return cached
    mask = Image.new("L", (target_size, target_size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, target_size, target_size), fill=255)
    with _cache_lock:
        _avatar_mask_cache[target_size] = mask
        _avatar_mask_cache.move_to_end(target_size)
        while len(_avatar_mask_cache) > _AVATAR_MASK_CACHE_LIMIT:
            _avatar_mask_cache.popitem(last=False)
    return mask


def _paste_circle_avatar(
    canvas: Image.Image,
    avatar: Image.Image,
    xy: tuple[int, int],
    target_size: int,
) -> None:
    mask = _circle_mask(target_size)
    if avatar.mode == "RGB":
        resized = avatar.resize((target_size, target_size), Image.Resampling.LANCZOS)
        canvas.paste(resized, xy, mask)
        return
    rgba = avatar.convert("RGBA").resize((target_size, target_size), Image.Resampling.LANCZOS)
    combined = ImageChops.multiply(rgba.getchannel("A"), mask)
    canvas.paste(rgba, xy, combined)


def _circle_avatar(avatar: Image.Image, target_size: int) -> Image.Image:
    avatar = avatar.resize((target_size, target_size), Image.Resampling.LANCZOS)
    mask = _circle_mask(target_size)
    result = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    result.paste(avatar, (0, 0), mask)
    return result


def _stat_bar_mask(bar_w: int, bar_h: int) -> Image.Image:
    key = (bar_w, bar_h)
    with _cache_lock:
        cached = _bar_mask_cache.get(key)
        if cached is not None:
            _bar_mask_cache.move_to_end(key)
            return cached
    mask = Image.new("L", (bar_w, bar_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, bar_w - 1, bar_h - 1),
        radius=round(bar_h / 2),
        fill=30,
    )
    mask = mask.filter(ImageFilter.GaussianBlur(radius=1))
    with _cache_lock:
        _bar_mask_cache[key] = mask
        _bar_mask_cache.move_to_end(key)
        while len(_bar_mask_cache) > _BAR_MASK_CACHE_LIMIT:
            _bar_mask_cache.popitem(last=False)
    return mask


_SHADOW_ALPHA = 170
_SHADOW_BLUR_RATIO = 0.06


def _text_shadow(
    canvas: Image.Image,
    ink_box: tuple[float, float, float, float],
    paint: Callable[[ImageDraw.ImageDraw, int, int], None],
) -> None:
    """柔和文字投影:黑色字形画在覆盖墨迹的局部小图层上,高斯模糊后合成,避免整幅画布反复模糊。"""
    left, top, right, bottom = ink_box
    blur = max(1, round(max(bottom - top, 1.0) * _SHADOW_BLUR_RATIO))
    pad = blur * 2
    x0 = max(0, round(left) - pad)
    y0 = max(0, round(top) - pad)
    x1 = min(canvas.width, round(right) + pad)
    y1 = min(canvas.height, round(bottom) + pad)
    if x1 <= x0 or y1 <= y0:
        return
    mask = Image.new("L", (x1 - x0, y1 - y0), 0)
    paint(ImageDraw.Draw(mask), x0, y0)
    blurred = mask.filter(ImageFilter.GaussianBlur(blur))
    fill = (0, 0, 0, 255) if canvas.mode == "RGBA" else (0, 0, 0)
    canvas.paste(fill, (x0, y0), blurred)


def _draw_mixed(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    fill: Any,
    font: _Font,
    emoji_size: int,
    shadow: bool = True,
    has_emoji: bool | None = None,
):
    if not (_has_emoji(text) if has_emoji is None else has_emoji):
        if shadow and text:
            x, y = xy
            bb = font.getbbox(text)
            shadow_ink = (x + bb[0], y + bb[1], x + bb[2], y + bb[3])

            def paint_plain(d: ImageDraw.ImageDraw, ox: int, oy: int) -> None:
                d.text((x - ox, y - oy), text, font=font, fill=_SHADOW_ALPHA)

            _text_shadow(draw._image, shadow_ink, paint_plain)
        draw.text(xy, text, fill=fill, font=font)
        return

    canvas = draw._image
    x, y = xy
    ref_bb = font.getbbox("测Ag")
    ref_mid = y + (ref_bb[1] + ref_bb[3]) / 2.0

    # 将连续非 emoji 字符合并为整段 run，减少逐字符 draw.text 与投影开销
    runs: list[tuple[float, str, tuple[Any, ...]]] = []
    emojis: list[tuple[int, int, Image.Image]] = []
    cursor = x
    run_start = x
    run_chars: list[str] = []

    def flush_run() -> None:
        nonlocal cursor
        if not run_chars:
            return
        segment = "".join(run_chars)
        run_chars.clear()
        sbb = font.getbbox(segment)
        runs.append((run_start, segment, sbb))
        cursor = run_start + float(font.getlength(segment))

    for ch in text:
        if _is_emoji(ch):
            flush_run()
            emoji, content_w = _emoji_image(f"{ord(ch):x}", emoji_size)
            emoji_y = round(ref_mid - _icon_ink_mid(emoji))
            emojis.append((round(cursor), emoji_y, emoji))
            cursor += content_w + 1
            run_start = cursor
        else:
            if not run_chars:
                run_start = cursor
            run_chars.append(ch)
    flush_run()

    if shadow and runs:
        shadow_ink = (
            min(rx + sbb[0] for rx, _, sbb in runs),
            min(y + sbb[1] for rx, _, sbb in runs),
            max(rx + sbb[2] for rx, _, sbb in runs),
            max(y + sbb[3] for rx, _, sbb in runs),
        )

        def paint_runs(d: ImageDraw.ImageDraw, ox: int, oy: int) -> None:
            for rx, segment, _ in runs:
                d.text((rx - ox, y - oy), segment, font=font, fill=_SHADOW_ALPHA)

        _text_shadow(canvas, shadow_ink, paint_runs)

    for ex, ey, emoji in emojis:
        canvas.paste(emoji, (ex, ey), emoji)
    for rx, segment, _ in runs:
        draw.text((round(rx), y), segment, fill=fill, font=font)


_bbox_cache: OrderedDict[tuple[Any, str], tuple[Any, ...]] = OrderedDict()
_cjk_char_w: OrderedDict[Any, float] = OrderedDict()


def _font_key(font: _Font) -> Any:
    path = getattr(font, "path", None)
    size = getattr(font, "size", None)
    if path is not None and size is not None:
        return str(path), int(size)
    try:
        get_name = getattr(font, "getname", None)
        return "default", str(get_name() if callable(get_name) else type(font).__name__)
    except Exception:
        return "default", type(font).__name__


def _cached_bboxes(font: _Font, chars: list[str]) -> dict[str, tuple[Any, ...]]:
    if not chars:
        return {}
    font_key = _font_key(font)
    keys = {(font_key, ch) for ch in chars}
    with _cache_lock:
        cached = {key[1]: _bbox_cache[key] for key in keys if key in _bbox_cache}
        for key in keys:
            if key in _bbox_cache:
                _bbox_cache.move_to_end(key)
    missing = {ch for ch in chars if ch not in cached}
    for ch in missing:
        cached[ch] = font.getbbox(ch)
    with _cache_lock:
        for ch in missing:
            key = (font_key, ch)
            _bbox_cache[key] = cached[ch]
            _bbox_cache.move_to_end(key)
        while len(_bbox_cache) > _BBOX_CACHE_LIMIT:
            _bbox_cache.popitem(last=False)
    return cached


def _cached_bbox(font: _Font, ch: str) -> tuple[Any, ...]:
    return _cached_bboxes(font, [ch])[ch]


def _cjk_width(font: _Font) -> float:
    key = _font_key(font)
    with _cache_lock:
        cached = _cjk_char_w.get(key)
        if cached is not None:
            _cjk_char_w.move_to_end(key)
            return cached
    bb = font.getbbox("测")
    width = bb[2] - bb[0]
    with _cache_lock:
        _cjk_char_w[key] = width
        _cjk_char_w.move_to_end(key)
        while len(_cjk_char_w) > _CJK_WIDTH_CACHE_LIMIT:
            _cjk_char_w.popitem(last=False)
    return width


def _has_emoji(text: str) -> bool:
    return _EMOJI_RE.search(text) is not None


def _mixed_width(text: str, font: _Font, emoji_size: int, *, has_emoji: bool | None = None) -> float:
    if not (_has_emoji(text) if has_emoji is None else has_emoji):
        return font.getlength(text)
    w = 0.0
    bboxes = _cached_bboxes(font, [ch for ch in text if not _is_emoji(ch)])
    for ch in text:
        if _is_emoji(ch):
            _, content_w = _emoji_image(f"{ord(ch):x}", emoji_size)
            w += content_w + 1
        else:
            bb = bboxes[ch]
            w += (bb[2] - bb[0]) if bb else 0
    return w


def _wrap_text_mixed(
    text: str,
    font: _Font,
    max_width: float,
    emoji_size: int,
    max_lines: int | None = None,
) -> list[str]:
    if not text:
        return []
    if not _has_emoji(text):
        return _wrap_text(text, font, max_width, max_lines=max_lines)
    return _wrap_by_units(
        text,
        lambda s: _mixed_width(s, font, emoji_size, has_emoji=True),
        max_width,
        max_lines=max_lines,
        unit_measure=lambda s: _mixed_width(s, font, emoji_size, has_emoji=True),
    )


# -- public API --


class BVideoException(Exception):
    def __init__(self, info: Any):
        self.info = info


async def _get_session() -> aiohttp.ClientSession:
    global _http_session, _http_session_loop
    loop = asyncio.get_running_loop()
    if _http_session is not None and (
        _http_session.closed or (_http_session_loop is not None and _http_session_loop is not loop)
    ):
        old_session = _http_session
        _http_session = None
        _http_session_loop = None
        if not old_session.closed:
            await old_session.close()
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(
            timeout=_HTTP_TIMEOUT,
            connector=aiohttp.TCPConnector(limit=16, limit_per_host=8, ttl_dns_cache=300),
        )
        _http_session_loop = loop
    return _http_session


async def aclose_session() -> None:
    global _http_session, _http_session_loop
    session = _http_session
    _http_session = None
    _http_session_loop = None
    if session is not None and not session.closed:
        await session.close()


def _get_render_executor() -> ThreadPoolExecutor:
    global _render_executor
    with _render_executor_lock:
        if _render_executor is None:
            _render_executor = ThreadPoolExecutor(
                max_workers=min(4, max(2, os.cpu_count() or 2)),
                thread_name_prefix="bili-render",
            )
        return _render_executor


async def run_in_render_executor(fn: Callable[..., Any], *args: Any) -> Any:
    return await asyncio.get_running_loop().run_in_executor(_get_render_executor(), fn, *args)


def shutdown_renderer() -> None:
    global _render_executor
    for task in _emoji_inflight.values():
        task.cancel()
    _emoji_inflight.clear()
    for b23_task in _b23_inflight.values():
        b23_task.cancel()
    _b23_inflight.clear()
    _emoji_disk_present.clear()
    with _cache_lock:
        _b23_cache.clear()
        _avatar_bytes_cache.clear()
        for _, img in _avatar_img_cache.values():
            with contextlib.suppress(Exception):
                img.close()
        _avatar_img_cache.clear()
        _emoji_missing_until.clear()
    with _render_executor_lock:
        executor = _render_executor
        _render_executor = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=False)


def _normalize_bili_media_url(url: str) -> str:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and (hostname == "hdslb.com" or hostname.endswith(".hdslb.com")):
        return parsed._replace(scheme="https").geturl()
    return url


def _b23_cache_get(url: str) -> tuple[bool, str | None]:
    now = time.monotonic()
    with _cache_lock:
        cached = _b23_cache.get(url)
        if cached is None:
            return False, None
        expires_at, value = cached
        if now < expires_at:
            _b23_cache.move_to_end(url)
            return True, value
        _b23_cache.pop(url, None)
        return False, None


def _b23_cache_put(url: str, value: str | None) -> None:
    ttl = _B23_SUCCESS_TTL if value is not None else _B23_FAILURE_TTL
    with _cache_lock:
        _b23_cache[url] = (time.monotonic() + ttl, value)
        _b23_cache.move_to_end(url)
        while len(_b23_cache) > _B23_CACHE_LIMIT:
            _b23_cache.popitem(last=False)


async def _resolve_b23_bv_uncached(url: str) -> str | None:
    session = await _get_session()
    current = url
    headers = {"User-Agent": "Mozilla/5.0 (compatible; HypeRBot/1.0)"}
    result: str | None = None
    try:
        for _ in range(4):
            async with session.head(current, headers=headers, allow_redirects=False) as response:
                location = response.headers.get("Location")
                if 300 <= response.status < 400 and location:
                    current = urljoin(current, location)
                    match = _BV_RE.search(current)
                    if match is not None:
                        result = match.group()
                        break
                    continue
            if response.status not in (200, 403, 405, 501):
                break
            async with session.get(current, headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    break
                data = await response.content.read(65536)
                text = data.decode("utf-8", errors="ignore")
                match = _BV_RE.search(text)
                result = match.group() if match is not None else None
                break
    except (TimeoutError, aiohttp.ClientError, OSError):
        result = None
    _b23_cache_put(url, result)
    return result


async def resolve_b23_bv(url: str) -> str | None:
    cached, cached_value = _b23_cache_get(url)
    if cached:
        return cached_value
    task = _b23_inflight.get(url)
    if task is None:
        task = asyncio.create_task(_resolve_b23_bv_uncached(url))
        _b23_inflight[url] = task
        task.add_done_callback(
            lambda done, key=url: _b23_inflight.pop(key, None) if _b23_inflight.get(key) is done else None
        )
    return await asyncio.shield(task)


async def fetch_bytes(url: str, *, max_bytes: int = 20 * 1024 * 1024) -> bytes:
    session = await _get_session()
    async with session.get(url) as response:
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                declared_size = int(declared)
            except ValueError:
                declared_size = 0
            if declared_size > max_bytes:
                raise ValueError(f"响应超过上限 {max_bytes} 字节")
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.content.iter_chunked(65536):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"响应超过上限 {max_bytes} 字节")
            chunks.append(chunk)
        return b"".join(chunks)


async def fetch_json(url: str) -> dict[str, Any]:
    session = await _get_session()
    async with session.get(url, headers={"User-Agent": ""}) as response:
        response.raise_for_status()
        return await response.json()


def _decode_image(raw: bytes, *, draft_size: tuple[int, int] | None = None) -> Image.Image:
    image = Image.open(BytesIO(raw))
    try:
        if draft_size is not None and image.format == "JPEG" and image.width > draft_size[0]:
            image.draft("RGB", draft_size)
        image.load()
        if image.mode in ("RGB", "RGBA"):
            return image
        converted = image.convert("RGB")
        image.close()
        return converted
    except Exception:
        image.close()
        raise


async def open_from_url(url: str) -> Image.Image:
    raw = await fetch_bytes(_normalize_bili_media_url(url))
    return await asyncio.to_thread(_decode_image, raw, draft_size=(1920, 1080))


async def _avatar_bytes(url: str) -> bytes:
    now = time.monotonic()
    with _cache_lock:
        cached = _avatar_bytes_cache.get(url)
        if cached is not None:
            expires_at, raw = cached
            if now < expires_at:
                _avatar_bytes_cache.move_to_end(url)
                return raw
            _avatar_bytes_cache.pop(url, None)
    raw = await fetch_bytes(url)
    with _cache_lock:
        _avatar_bytes_cache[url] = (time.monotonic() + _AVATAR_BYTES_TTL, raw)
        _avatar_bytes_cache.move_to_end(url)
        while len(_avatar_bytes_cache) > _AVATAR_BYTES_CACHE_LIMIT:
            _avatar_bytes_cache.popitem(last=False)
    return raw


async def _open_avatar_from_url(url: str) -> Image.Image:
    normalized = _normalize_bili_media_url(url)
    now = time.monotonic()
    with _cache_lock:
        cached = _avatar_img_cache.get(normalized)
        if cached is not None:
            expires_at, img = cached
            if now < expires_at:
                _avatar_img_cache.move_to_end(normalized)
                return img.copy()
            _avatar_img_cache.pop(normalized, None)
            with contextlib.suppress(Exception):
                img.close()
    raw = await _avatar_bytes(normalized)
    decoded = await asyncio.to_thread(_decode_image, raw)
    with _cache_lock:
        _avatar_img_cache[normalized] = (time.monotonic() + _AVATAR_BYTES_TTL, decoded)
        _avatar_img_cache.move_to_end(normalized)
        while len(_avatar_img_cache) > _AVATAR_IMG_CACHE_LIMIT:
            _, (_, evicted) = _avatar_img_cache.popitem(last=False)
            with contextlib.suppress(Exception):
                evicted.close()
        return decoded.copy()


async def video_info(bv: str) -> tuple[dict[str, Any], bool]:
    try:
        info = await fetch_json(f"https://api.bilibili.com/x/web-interface/view?bvid={bv}")
        if info["code"] != 0:
            raise BVideoException(info.get("message"))
        return info["data"], True
    except BVideoException as err:
        return {
            "pic": "https://i0.hdslb.com/bfs/new_dyn/7afd4c057eba6152836a52fbb4b126e9686607596.png",
            "title": f"(╯°□°）╯︵ ┻━┻ {err.info or '?????'}",
            "owner": {"name": "", "face": "https://i0.hdslb.com/bfs/app/8920e6741fc2808cce5b81bc27abdbda291655d3.png"},
            "stat": {"view": -1, "reply": -1, "like": -1, "coin": -1, "favorite": -1},
            "desc": "",
        }, False
    except (TimeoutError, aiohttp.ClientError, OSError):
        return {
            "pic": "https://i0.hdslb.com/bfs/new_dyn/7afd4c057eba6152836a52fbb4b126e9686607596.png",
            "title": "(╯°□°）╯︵ ┻━┻ 网络请求失败",
            "owner": {"name": "", "face": "https://i0.hdslb.com/bfs/app/8920e6741fc2808cce5b81bc27abdbda291655d3.png"},
            "stat": {"view": -1, "reply": -1, "like": -1, "coin": -1, "favorite": -1},
            "desc": "",
        }, False


async def fetch_resources(data: dict[str, Any]) -> tuple[Image.Image, Image.Image]:
    # 封面取原图,不加 CDN 缩放后缀:渲染字号按封面高度等比缩放,低分辨率素材会导致整卡模糊
    owner = data.get("owner") or {}
    texts = [
        str(data.get("title") or "")[:256],
        str(owner.get("name") or "")[:128],
        str(data.get("desc") or "")[:512],
        _video_zone(data)[:64],
    ]
    cover, avatar, _ = await asyncio.gather(
        open_from_url(str(data["pic"])),
        _open_avatar_from_url(str(owner["face"]) + "@240w_240h_1c"),
        prefetch_emojis(texts),
    )
    return cover, avatar


def _render_canvas(info: dict[str, Any], cover: Image.Image, avatar: Image.Image) -> Image.Image:
    max_w = 1920
    if cover.width > max_w:
        ratio = max_w / cover.width
        base = cover.convert("RGB") if cover.mode != "RGB" else cover
        canvas = base.resize((max_w, round(cover.height * ratio)), Image.Resampling.LANCZOS)
    else:
        canvas = cover.copy() if cover.mode == "RGB" else cover.convert("RGB")

    w, h = canvas.size
    pal = _make_tonal_palette(canvas)

    # 顶部与底部 OKLCH 色调平滑暗幕（无生硬纯黑断层）
    top_grad_h = max(2, _scale(h, 0.19))
    canvas.paste(pal["bg"], (0, 0, w, top_grad_h), _tonal_top_grad_mask(w, top_grad_h))
    bot_start, bot_mask = _tonal_bot_grad_mask(w, h)
    if bot_mask is not None:
        canvas.paste(pal["bg"], (0, bot_start, w, h), bot_mask)

    draw = ImageDraw.Draw(canvas)
    glow_scale = _clamp_f(h / 1000.0, 0.55, 1.35)

    pad_x = _scale(h, 0.044)
    pad_top = _scale(h, 0.036)
    pad_bot = _scale(h, 0.040)

    # 1. 顶部左上胶囊：粉色小电视 + bilibili（可选单级分区名，无分区自动优雅降级）
    zone = _video_zone(info)
    left_pill_text = f"bilibili · {zone}" if zone else "bilibili"
    font_top = _load_font(FONT_MEDIUM, _scale(h, 0.032))
    tv_size = _scale(h, 0.036)
    tv_mask = _tv_icon(tv_size)
    # 小电视天线在上半部，视觉屏幕主体略偏下，轻微上提 0.045*size 与文字视觉中线完全平齐
    _draw_tonal_pill(
        canvas,
        draw,
        (pad_x, pad_top),
        left_pill_text,
        font_top,
        fill_rgb=pal["primary_container"],
        fg_rgb=pal["on_primary_container"],
        fill_alpha=0.72,
        pad_x=_scale(h, 0.024),
        pad_y=_scale(h, 0.015),
        ref_sample="bilibili中0",
        icon_mask=tv_mask,
        icon_rgb=_BILI_PINK,
        icon_gap=_scale(h, 0.012),
        icon_y_bias=-tv_size * 0.045,
        glow_scale=glow_scale,
    )

    # 2. 顶部右上胶囊：等宽时长 · BV 号（全空时省略）
    duration_text = _fmt_duration(info.get("duration"))
    bvid_text = str(info.get("bvid") or "").strip()
    right_parts = [part for part in (duration_text, bvid_text) if part]
    if right_parts:
        right_pill_text = " · ".join(right_parts)
        font_mono_top = _load_font(FONT_MONO, _scale(h, 0.030))
        r_pad_x = _scale(h, 0.024)
        r_pad_y = _scale(h, 0.015)
        est_rw = round(r_pad_x * 2 + font_mono_top.getlength(right_pill_text))
        _draw_tonal_pill(
            canvas,
            draw,
            (w - pad_x - est_rw, pad_top),
            right_pill_text,
            font_mono_top,
            fill_rgb=pal["surface2"],
            fg_rgb=pal["on2"],
            fill_alpha=0.76,
            pad_x=r_pad_x,
            pad_y=r_pad_y,
            ref_sample="0123456789:BV",
            glow_scale=glow_scale * 0.95,
        )

    # 3. 底部信息布局：有简介时采用 61% / 35% 黄金双栏，无简介时左栏自动舒展全宽
    desc_clean = _clean_desc(info.get("desc"))
    usable_w = w - pad_x * 2
    col_gap = _scale(h, 0.038)
    if desc_clean and usable_w >= _scale(h, 0.9):
        right_w = round(usable_w * 0.35)
        left_w = usable_w - right_w - col_gap
        right_x = w - pad_x - right_w
    else:
        right_w = 0
        left_w = usable_w
        right_x = w - pad_x

    # 4. 底部统计数据胶囊（固定统一参考基线 + 图标墨迹中线严格对齐 + 方案 B 彩色语义图标）
    stat = info.get("stat") or {}
    font_stat = _load_font(FONT_MEDIUM, _scale(h, 0.034))
    stat_icon_size = _scale(h, 0.034)
    stat_icon_gap = _scale(h, 0.010)
    stat_item_gap = _scale(h, 0.026)
    stat_pad_x = _scale(h, 0.028)
    stat_pill_h = _scale(h, 0.072)
    stat_ref_mid = _ref_ink_mid(font_stat, "0123456789万亿kM")

    stat_specs: list[tuple[str, str, tuple[int, int, int]]] = [
        ("views", _fmt_num(int(stat.get("view", 0))), pal["on"]),
        ("likes", _fmt_num(int(stat.get("like", 0))), _BILI_PINK),
        ("coins", _fmt_num(int(stat.get("coin", 0))), _BILI_COIN_GOLD),
        ("favs", _fmt_num(int(stat.get("favorite", 0))), _BILI_FAV_BLUE),
    ]
    stat_entries = [
        (_scaled_icon(name, stat_icon_size), val, col, font_stat.getlength(val)) for name, val, col in stat_specs
    ]
    stat_content_w = sum(ic.width + stat_icon_gap + vw for ic, _, _, vw in stat_entries) + stat_item_gap * (
        len(stat_entries) - 1
    )
    stat_pill_w = round(stat_pad_x * 2 + stat_content_w)

    # 5. UP 主头像 + 名称 + 可选发布日期 + 统计胶囊动态防碰撞排布
    owner = info.get("owner") or {}
    uploader = str(owner.get("name") or "").strip()
    pubdate_text = _fmt_date(info.get("pubdate"))

    avatar_size = _scale(h, 0.080)
    avatar_gap = _scale(h, 0.020)
    up_stat_gap = _scale(h, 0.024)
    font_up = _load_font(FONT_BOLD, _scale(h, 0.040))
    font_date = _load_font(FONT_MONO, _scale(h, 0.026))
    up_emoji_h = _scale(h, 0.040)

    min_up_w = _scale(h, 0.16)
    same_row_up_budget = left_w - avatar_size - avatar_gap - up_stat_gap - stat_pill_w
    stack_stats = same_row_up_budget < min_up_w

    meta_y = h - pad_bot - avatar_size
    stat_pill_x = pad_x
    if stack_stats:
        up_max_w = max(1, left_w - avatar_size - avatar_gap)
        stat_pill_y = meta_y - _scale(h, 0.022) - stat_pill_h
        title_anchor_y = stat_pill_y
    else:
        up_max_w = same_row_up_budget
        title_anchor_y = meta_y
        stat_pill_y = meta_y + (avatar_size - stat_pill_h) // 2

    uploader_shown = _truncate_mixed(uploader, font_up, up_max_w, up_emoji_h)
    up_has_emoji = _has_emoji(uploader_shown)
    up_w = _mixed_width(uploader_shown, font_up, up_emoji_h, has_emoji=up_has_emoji) if uploader_shown else 0.0
    date_w = font_date.getlength(pubdate_text) if pubdate_text else 0.0
    up_block_w = max(up_w, date_w)

    if not stack_stats:
        stat_pill_x = round(pad_x + avatar_size + avatar_gap + up_block_w + up_stat_gap)
        max_pill_x = pad_x + left_w - stat_pill_w
        if stat_pill_x > max_pill_x:
            stat_pill_x = max_pill_x

    # 头像（柔和同色光晕 + 圆形裁切）
    _paste_avatar_halo(canvas, (pad_x, meta_y), avatar_size, pal["primary"])
    _paste_circle_avatar(canvas, avatar, (pad_x, meta_y), avatar_size)

    # UP 主名与发布日期按头像垂直中线精确居中
    name_x = pad_x + avatar_size + avatar_gap
    avatar_mid_y = meta_y + avatar_size / 2.0
    up_ref_bb = font_up.getbbox("测Ag")
    up_ink_h = up_ref_bb[3] - up_ref_bb[1]
    if uploader_shown and pubdate_text:
        date_ref_bb = font_date.getbbox("0123456789-")
        date_ink_h = date_ref_bb[3] - date_ref_bb[1]
        line_gap = _scale(h, 0.011)
        total_h = up_ink_h + line_gap + date_ink_h
        block_top = avatar_mid_y - total_h / 2.0
        up_y = round(block_top - up_ref_bb[1])
        date_y = round(block_top + up_ink_h + line_gap - date_ref_bb[1])
        _draw_mixed(
            draw,
            (name_x, up_y),
            uploader_shown,
            fill=pal["on"],
            font=font_up,
            emoji_size=up_emoji_h,
            shadow=False,
            has_emoji=up_has_emoji,
        )
        draw.text((name_x, date_y), pubdate_text, fill=pal["on3"], font=font_date)
    elif uploader_shown:
        up_y = round(avatar_mid_y - (up_ref_bb[1] + up_ref_bb[3]) / 2.0)
        _draw_mixed(
            draw,
            (name_x, up_y),
            uploader_shown,
            fill=pal["on"],
            font=font_up,
            emoji_size=up_emoji_h,
            shadow=False,
            has_emoji=up_has_emoji,
        )
    elif pubdate_text:
        date_y = round(avatar_mid_y - _ref_ink_mid(font_date, "0123456789-"))
        draw.text((name_x, date_y), pubdate_text, fill=pal["on3"], font=font_date)

    # 绘制统计数据无边框胶囊 + 严格像素居中对齐的彩色图标与统一基线数字
    _paste_tonal_surface(
        canvas,
        (stat_pill_x, stat_pill_y, stat_pill_x + stat_pill_w, stat_pill_y + stat_pill_h),
        radius=stat_pill_h // 2,
        fill_rgb=pal["surface2"],
        fill_alpha=0.78,
        blur_radius=8,
        glow_scale=glow_scale * 0.95,
    )
    pill_mid_y = stat_pill_y + stat_pill_h / 2.0
    stat_text_y = round(pill_mid_y - stat_ref_mid)
    cursor_x = float(stat_pill_x + stat_pad_x)
    for icon_mask, val, icon_rgb, val_w in stat_entries:
        icon_y = round(pill_mid_y - _icon_ink_mid(icon_mask))
        canvas.paste(icon_rgb, (round(cursor_x), icon_y), icon_mask)
        cursor_x += icon_mask.width + stat_icon_gap
        draw.text((round(cursor_x), stat_text_y), val, fill=pal["on"], font=font_stat)
        cursor_x += val_w + stat_item_gap

    # 6. 主标题（2 行 + 视觉悬挂对齐 + 避头点 + 柔和投影）
    title = str(info.get("title") or "").strip()
    font_title = _load_font(FONT_BOLD, _scale(h, 0.066))
    title_emoji_h = _scale(h, 0.064)
    title_lines = _wrap_mixed_ellipsis(title, font_title, left_w, title_emoji_h, max_lines=2)
    title_step = _scale(h, 0.086)
    title_gap = _scale(h, 0.030)
    if title_lines:
        title_ref_bb = font_title.getbbox("测Ag")
        title_block_bottom = title_anchor_y - title_gap
        first_line_y = title_block_bottom - (len(title_lines) - 1) * title_step - title_ref_bb[3]
        for idx, line in enumerate(title_lines):
            ly = round(first_line_y + idx * title_step)
            lx = _optical_x(float(pad_x), line, font_title)
            _draw_mixed(
                draw,
                (lx, ly),
                line,
                fill=pal["on"],
                font=font_title,
                emoji_size=title_emoji_h,
                shadow=True,
                has_emoji=_has_emoji(line),
            )

    # 7. 右下角 Tonal Borderless 简介卡 + 发光强调竖条（按首末行真实墨迹上下对齐）
    if right_w > 0 and desc_clean:
        font_desc = _load_font(FONT_REGULAR, _scale(h, 0.031))
        desc_emoji_h = _scale(h, 0.031)
        desc_pad_x = _scale(h, 0.022)
        bar_w = max(4, _scale(h, 0.004))
        bar_gap = _scale(h, 0.016)
        desc_text_x = right_x + desc_pad_x + bar_w + bar_gap
        desc_max_w = right_w - (desc_pad_x * 2 + bar_w + bar_gap)
        desc_lines = _wrap_mixed_ellipsis(desc_clean, font_desc, desc_max_w, desc_emoji_h, max_lines=4)
        if desc_lines:
            desc_step = _scale(h, 0.047)
            desc_ref_bb = font_desc.getbbox("测Ag")
            desc_ink_h = desc_ref_bb[3] - desc_ref_bb[1]
            text_span_h = (len(desc_lines) - 1) * desc_step + desc_ink_h
            box_pad_y = _scale(h, 0.024)
            box_h = round(text_span_h + box_pad_y * 2)
            box_y1 = h - pad_bot
            box_y0 = box_y1 - box_h
            _paste_tonal_surface(
                canvas,
                (right_x, box_y0, right_x + right_w, box_y1),
                radius=_scale(h, 0.020),
                fill_rgb=pal["surface1"],
                fill_alpha=0.78,
                blur_radius=8,
                glow_scale=glow_scale,
            )
            ink_top = box_y0 + box_pad_y
            ink_bottom = round(ink_top + text_span_h)
            _paste_glowing_bar(
                canvas,
                (right_x + desc_pad_x, ink_top),
                bar_w,
                max(bar_w, ink_bottom - ink_top),
                pal["accent"],
            )
            first_desc_y = ink_top - desc_ref_bb[1]
            for idx, line in enumerate(desc_lines):
                _draw_mixed(
                    draw,
                    (desc_text_x, round(first_desc_y + idx * desc_step)),
                    line,
                    fill=pal["on2"],
                    font=font_desc,
                    emoji_size=desc_emoji_h,
                    shadow=False,
                    has_emoji=_has_emoji(line),
                )

    return canvas if canvas.mode == "RGB" else canvas.convert("RGB")


def render(info: dict[str, Any], cover: Image.Image, avatar: Image.Image) -> bytes:
    canvas = _render_canvas(info, cover, avatar)
    buf = BytesIO()
    canvas.save(buf, format="JPEG", quality=92, subsampling=0)
    return buf.getvalue()


def render_to_file(info: dict[str, Any], cover: Image.Image, avatar: Image.Image, path: str) -> str:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        canvas = _render_canvas(info, cover, avatar)
        with open(tmp, "wb") as file:
            canvas.save(file, format="JPEG", quality=92, subsampling=0)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    return path
