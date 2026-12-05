"""Segmented offline benchmarks for the Bilibili card rendering pipeline."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import statistics
import sys
import time
import tracemalloc
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with contextlib.redirect_stdout(io.StringIO()):
    from cfgr.manager import Serializers
    from hyperot import configurator

    try:
        configurator.BotConfig.get("hyper-bot")
    except KeyError:
        configurator.BotConfig.load_from("config.json", Serializers.JSON, "hyper-bot")

    from modules import bili_renderer as renderer
    from tests.test_bili_renderer_perf import FIXTURE_PATH, clear_render_caches, make_render_inputs


def _mean_diff(jpeg: bytes, reference: Image.Image) -> float:
    image = Image.open(BytesIO(jpeg)).convert("RGB")
    if image.size != reference.size:
        image = image.resize(reference.size, Image.Resampling.LANCZOS)
    diff = ImageChops.difference(reference, image)
    return sum(ImageStat.Stat(diff).mean) / 3


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * percentile)))
    return ordered[index]


def _render_timed(
    info: dict[str, Any],
    cover: Image.Image,
    avatar: Image.Image,
    reference: Image.Image,
) -> tuple[float, int, int, float]:
    tracemalloc.start()
    started = time.perf_counter()
    output = renderer.render(info, cover, avatar)
    elapsed = time.perf_counter() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return elapsed, peak // 1024, len(output), _mean_diff(output, reference)


def _scenario(
    name: str,
    info: dict[str, Any],
    cover: Image.Image,
    avatar: Image.Image,
    reference: Image.Image,
    *,
    repetitions: int,
    cold: bool = False,
) -> dict[str, Any]:
    samples: list[tuple[float, int, int, float]] = []
    for _ in range(repetitions):
        if cold:
            clear_render_caches()
        samples.append(_render_timed(info, cover.copy(), avatar.copy(), reference))
    elapsed = [sample[0] for sample in samples]
    return {
        "name": name,
        "count": len(samples),
        "p50_seconds": round(statistics.median(elapsed), 6),
        "p95_seconds": round(_percentile(elapsed, 0.95), 6),
        "mean_seconds": round(statistics.fmean(elapsed), 6),
        "peak_kib": max(sample[1] for sample in samples),
        "output_bytes": round(statistics.fmean(sample[2] for sample in samples)),
        "mean_diff": round(max(sample[3] for sample in samples), 6),
    }


def _stage_breakdown(info: dict[str, Any], cover: Image.Image, avatar: Image.Image) -> dict[str, Any]:
    durations: defaultdict[str, float] = defaultdict(float)
    counts: defaultdict[str, int] = defaultdict(int)
    patches: list[tuple[Any, str, Any]] = []

    def instrument(module: Any, name: str, label: str) -> None:
        original = getattr(module, name)

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                durations[label] += time.perf_counter() - started
                counts[label] += 1

        patches.append((module, name, original))
        setattr(module, name, wrapped)

    clear_render_caches()
    for name, label in (
        ("_gradient_mask", "gradient"),
        ("_paste_circle_avatar", "avatar"),
        ("_load_font", "font_load"),
        ("_wrap_text_mixed", "text_wrap"),
        ("_draw_mixed", "draw_mixed"),
    ):
        instrument(renderer, name, label)
    started = time.perf_counter()
    try:
        output = renderer.render(info, cover.copy(), avatar.copy())
    finally:
        total = time.perf_counter() - started
        for module, name, original in reversed(patches):
            setattr(module, name, original)
    attributed = sum(durations.values())
    stages = [
        {
            "stage": label,
            "calls": counts[label],
            "seconds": round(durations[label], 6),
        }
        for label in ("gradient", "avatar", "font_load", "text_wrap", "draw_mixed")
    ]
    stages.append({"stage": "unattributed_and_jpeg", "calls": 1, "seconds": round(max(0.0, total - attributed), 6)})
    return {
        "render_total_seconds": round(total, 6),
        "output_bytes": len(output),
        "stages": stages,
    }


def _micro_text(info: dict[str, Any]) -> dict[str, Any]:
    text = str(info["desc"]) * 2
    font = renderer._load_font(renderer.FONT_REGULAR, 30)
    emoji_samples: list[float] = []
    wrap_samples: list[float] = []
    for _ in range(200):
        started = time.perf_counter()
        renderer._has_emoji(text)
        emoji_samples.append(time.perf_counter() - started)
        started = time.perf_counter()
        renderer._wrap_text_mixed(text[:2000], font, 300, 30, max_lines=3)
        wrap_samples.append(time.perf_counter() - started)
    return {
        "has_emoji_p50_ms": round(statistics.median(emoji_samples) * 1000, 6),
        "has_emoji_p95_ms": round(_percentile(emoji_samples, 0.95) * 1000, 6),
        "wrap_mixed_p50_ms": round(statistics.median(wrap_samples) * 1000, 6),
        "wrap_mixed_p95_ms": round(_percentile(wrap_samples, 0.95) * 1000, 6),
    }


def _jpeg_sweep(
    info: dict[str, Any], cover: Image.Image, avatar: Image.Image, reference: Image.Image
) -> list[dict[str, Any]]:
    source = Image.open(BytesIO(renderer.render(info, cover, avatar))).convert("RGB")
    results: list[dict[str, Any]] = []
    for quality, subsampling in ((92, 0), (90, 1), (88, 2), (85, 2)):
        samples: list[float] = []
        output = b""
        for _ in range(10):
            buffer = BytesIO()
            started = time.perf_counter()
            source.save(buffer, format="JPEG", quality=quality, subsampling=subsampling)
            samples.append(time.perf_counter() - started)
            output = buffer.getvalue()
        results.append(
            {
                "quality": quality,
                "subsampling": subsampling,
                "p50_ms": round(statistics.median(samples) * 1000, 6),
                "bytes": len(output),
                "mean_diff": round(_mean_diff(output, reference), 6),
            }
        )
    return results


def _run() -> dict[str, Any]:
    info, cover, avatar = make_render_inputs()
    reference = Image.open(FIXTURE_PATH).convert("RGB")
    high_res_cover = cover.resize((3840, 2160), Image.Resampling.LANCZOS)

    cold = _scenario("cold_1080p_emoji", info, cover, avatar, reference, repetitions=3, cold=True)
    renderer.render(info, cover, avatar)
    warm_single = _scenario("warm_1080p_emoji_single", info, cover, avatar, reference, repetitions=1)

    warm_ten_samples: list[float] = []
    for _ in range(10):
        started = time.perf_counter()
        renderer.render(info, cover.copy(), avatar.copy())
        warm_ten_samples.append(time.perf_counter() - started)
    warm_ten = {
        "name": "warm_1080p_emoji_10x",
        "count": 10,
        "p50_seconds": round(statistics.median(warm_ten_samples), 6),
        "p95_seconds": round(_percentile(warm_ten_samples, 0.95), 6),
        "mean_seconds": round(statistics.fmean(warm_ten_samples), 6),
        "total_seconds": round(sum(warm_ten_samples), 6),
    }

    plain = dict(info)
    plain["title"] = "纯文本标题 English title 2026"
    plain["owner"] = {"name": "Plain UP"}
    plain["desc"] = ("纯中文简介，没有 emoji。Mixed text 123.\n" * 50)[:2000]
    warm_plain = _scenario("warm_1080p_plain", plain, cover, avatar, reference, repetitions=5)
    high_res = _scenario("warm_4k_downscale", info, high_res_cover, avatar, reference, repetitions=3)

    with ThreadPoolExecutor(max_workers=4) as executor:
        started = time.perf_counter()
        futures = [executor.submit(renderer.render, info, cover.copy(), avatar.copy()) for _ in range(4)]
        outputs = [future.result() for future in futures]
        concurrent_elapsed = time.perf_counter() - started
    concurrent = {
        "name": "concurrent_4_threads",
        "count": 4,
        "total_seconds": round(concurrent_elapsed, 6),
        "mean_seconds": round(concurrent_elapsed / 4, 6),
        "output_bytes": [len(output) for output in outputs],
    }

    return {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "scenarios": [cold, warm_single, warm_ten, warm_plain, high_res, concurrent],
        "stage_breakdown": _stage_breakdown(info, cover, avatar),
        "micro_text": _micro_text(info),
    }


def _load_json(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _print_comparison(baseline: dict[str, Any], current: dict[str, Any]) -> None:
    base_scenarios = {item["name"]: item for item in baseline.get("scenarios", [])}
    print("\nscenario                         baseline(s)   current(s)    change")
    print("-" * 72)
    for scenario in current.get("scenarios", []):
        name = str(scenario["name"])
        current_value = scenario.get("mean_seconds")
        previous = base_scenarios.get(name, {}).get("mean_seconds")
        if not isinstance(current_value, (int, float)) or not isinstance(previous, (int, float)):
            continue
        change = "-" if previous == 0 else f"{(current_value - previous) / previous * 100:+.1f}%"
        print(f"{name:32} {previous:>12.6f} {current_value:>12.6f} {change:>12}")

    print("\nstage                            baseline(s)   current(s)")
    print("-" * 56)
    base_stages = {
        str(item["stage"]): item.get("seconds", 0.0) for item in baseline.get("stage_breakdown", {}).get("stages", [])
    }
    for stage in current.get("stage_breakdown", {}).get("stages", []):
        name = str(stage["stage"])
        previous = base_stages.get(name, 0.0)
        print(f"{name:32} {float(previous):>12.6f} {float(stage.get('seconds', 0)):>12.6f}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="print only the JSON result")
    parser.add_argument("--save-baseline")
    parser.add_argument("--compare")
    parser.add_argument("--jpeg-sweep", action="store_true")
    args = parser.parse_args()

    result = _run()
    info, cover, avatar = make_render_inputs()
    reference = Image.open(FIXTURE_PATH).convert("RGB")
    if args.jpeg_sweep:
        result["jpeg_sweep"] = _jpeg_sweep(info, cover, avatar, reference)

    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.save_baseline:
        Path(args.save_baseline).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save_baseline).write_text(rendered + "\n", encoding="utf-8")
    if args.json:
        print(rendered)
    else:
        print(rendered)
        if args.compare:
            _print_comparison(_load_json(args.compare), result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
