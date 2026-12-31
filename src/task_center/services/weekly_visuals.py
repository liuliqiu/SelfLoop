"""Data collection, imagekit rendering, and caching for the ``/visuals`` page."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.services import planner, planner_metrics
from task_center.services.auth import AuthUser
from task_center.services.redaction import redact_text
from task_center.services.visuals_scenes import (
    DEFAULT_WEEKS,
    MAX_WEEKS,
    MIN_WEEKS,
    VisualPlan,
    VisualSpec,
    WeekMetrics,
    build_visual_plan,
    display_delta,
    display_metric,
)
from task_center.storage.db import Database
from task_center.timeutil import now_iso
from task_center.weekutil import parse_week_label, week_end, week_label, week_start

logger = logging.getLogger(__name__)

RENDER_TIMEOUT_SECONDS = 45.0
MAX_RENDER_CONCURRENCY = 2
CACHE_FILE = ".cache.json"
_CACHE_LOCK = asyncio.Lock()


@dataclass(frozen=True)
class RenderResult:
    spec: VisualSpec
    cached: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def normalize_weeks(raw: str | None) -> tuple[int, str]:
    """Clamp ``weeks`` to 3–12, returning a warning for invalid values."""
    if raw is None or not raw.strip():
        return DEFAULT_WEEKS, ""
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_WEEKS, (
            f"周数必须是 {MIN_WEEKS}–{MAX_WEEKS} 的整数，已使用 {DEFAULT_WEEKS} 周。"
        )
    if value < MIN_WEEKS:
        return MIN_WEEKS, f"周数不能小于 {MIN_WEEKS}，已使用 {MIN_WEEKS} 周。"
    if value > MAX_WEEKS:
        return MAX_WEEKS, f"周数不能大于 {MAX_WEEKS}，已使用 {MAX_WEEKS} 周。"
    return value, ""


def default_end_week(config: Config, now: date | None = None) -> date:
    """Return the most recent complete ISO week start (previous week)."""
    today = now or planner.local_today(config)
    return week_start(today) - timedelta(days=7)


def resolve_end_week(raw: str | None, config: Config, now: date | None = None) -> tuple[date, str]:
    if raw is None or not raw.strip():
        return default_end_week(config, now), ""
    try:
        return parse_week_label(raw), ""
    except ValueError:
        fallback = default_end_week(config, now)
        return fallback, f"无法识别周 {raw!r}，已回退到 {week_label(fallback)}。"


def _as_optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _as_work_items(value: Any) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): int(item) for key, item in value.items() if isinstance(item, int)}


async def collect_week_series(
    db: Database,
    config: Config,
    *,
    end: date,
    weeks: int,
    actor: AuthUser | None = None,
) -> list[WeekMetrics]:
    """Read one window of weekly metrics without writing any application data."""
    clean_end = week_start(end)
    points: list[WeekMetrics] = []
    for offset in range(weeks - 1, -1, -1):
        start = clean_end - timedelta(weeks=offset)
        entries = await planner.list_week_entries(db, start, actor=actor)
        manual = await planner_metrics.resolve_week_metrics(db, start, actor=actor)
        collected = planner_metrics.collect_week_metrics_from_manual(entries, manual)
        points.append(
            WeekMetrics(
                week=week_label(start),
                start=start,
                end=week_end(start),
                weight_kg=_as_optional_float(collected.get("weight_kg")),
                previous_weight_kg=_as_optional_float(collected.get("previous_weight_kg")),
                weight_delta_kg=_as_optional_float(collected.get("weight_delta_kg")),
                run_km=_as_optional_float(collected.get("run_km")),
                run_count=_as_optional_int(collected.get("run_count")),
                strength_count=_as_optional_int(collected.get("strength_count")),
                commute_km=_as_optional_float(collected.get("commute_km")),
                work_days=_as_optional_int(collected.get("work_days")),
                work_items=_as_work_items(collected.get("work_items")),
            )
        )
    return points


def week_display(week: WeekMetrics) -> dict[str, str]:
    """Pre-format one row for Jinja (keeps templates free of None logic)."""
    return {
        "week": week.week,
        "start": week.start.isoformat(),
        "end": week.end.isoformat(),
        "weight": display_metric(week.weight_kg, "kg"),
        "delta": display_delta(week.weight_delta_kg),
        "run_km": display_metric(week.run_km, "km"),
        "run_count": display_metric(week.run_count, "次"),
        "strength_count": display_metric(week.strength_count, "次"),
        "commute_km": display_metric(week.commute_km, "km"),
        "work_days": display_metric(week.work_days, "天"),
        "missing": "、".join(week.missing_labels()),
    }


def find_node() -> str | None:
    return shutil.which("node")


def _imagekit_problem(config: Config) -> tuple[str | None, str]:
    base = config.visuals.imagekit_path
    if not base.is_dir():
        return None, f"imagekit 目录不存在：{base}"
    entry = base / "bin" / "imagekit.ts"
    if not entry.is_file():
        return None, f"未找到 imagekit 入口：{entry}"
    node = find_node()
    if not node:
        return None, "未找到 node 可执行文件，无法渲染图片。"
    return node, ""


def _cache_path(out_dir: Path) -> Path:
    return out_dir / CACHE_FILE


def _read_cache(out_dir: Path) -> dict[str, Any]:
    path = _cache_path(out_dir)
    if not path.is_file():
        return {"version": 1, "images": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "images": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("images"), dict):
        return {"version": 1, "images": {}}
    return payload


def _write_cache(out_dir: Path, payload: dict[str, Any]) -> None:
    path = _cache_path(out_dir)
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def _error_tail(value: bytes) -> str:
    text = value.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return text[-800:]


def _render_error_message(returncode: int, stderr: str, stdout: str) -> str:
    detail = stderr or stdout or "无输出"
    return f"imagekit 渲染失败（退出码 {returncode}）：{detail}"


async def _render_spec(
    config: Config,
    spec: VisualSpec,
    *,
    node: str,
    force: bool,
    semaphore: asyncio.Semaphore,
) -> RenderResult:
    out_dir = config.visuals.output_dir / spec.directory
    image_path = out_dir / f"{spec.image_id}.png"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        cache = _read_cache(out_dir)
    except OSError as exc:
        return RenderResult(spec=spec, error=f"无法写入输出目录：{exc}")
    images = cache.get("images")
    cached_entry = images.get(spec.image_id) if isinstance(images, dict) else None
    if (
        not force
        and isinstance(cached_entry, dict)
        and cached_entry.get("hash") == spec.cache_key
        and image_path.is_file()
    ):
        return RenderResult(spec=spec, cached=True)

    scene_path = out_dir / f"{spec.image_id}.scene.json"
    try:
        scene_path.write_text(
            json.dumps(spec.scene, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return RenderResult(spec=spec, error=f"无法写入场景 JSON：{exc}")

    entrypoint = config.visuals.imagekit_path / "bin" / "imagekit.ts"
    try:
        async with semaphore:
            process = await asyncio.create_subprocess_exec(
                node,
                str(entrypoint),
                "render",
                str(scene_path),
                "--out",
                str(out_dir),
                cwd=str(config.visuals.imagekit_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=RENDER_TIMEOUT_SECONDS
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                return RenderResult(
                    spec=spec,
                    error=f"imagekit 渲染超时（>{int(RENDER_TIMEOUT_SECONDS)} 秒）。",
                )
    except FileNotFoundError:
        return RenderResult(spec=spec, error="无法启动 imagekit：node 或入口文件不存在。")
    except OSError as exc:
        return RenderResult(spec=spec, error=f"无法启动 imagekit：{exc}")

    returncode = process.returncode if process.returncode is not None else -1
    if returncode != 0:
        return RenderResult(
            spec=spec,
            error=redact_text(
                _render_error_message(returncode, _error_tail(stderr), _error_tail(stdout))
            ),
        )
    if not image_path.is_file():
        return RenderResult(spec=spec, error="imagekit 已退出，但没有生成 PNG。")

    try:
        async with _CACHE_LOCK:
            latest = _read_cache(out_dir)
            latest_images = latest.get("images")
            if not isinstance(latest_images, dict):
                latest_images = {}
                latest["images"] = latest_images
            latest_images[spec.image_id] = {
                "hash": spec.cache_key,
                "rendered_at": now_iso(),
            }
            _write_cache(out_dir, latest)
    except OSError:
        logger.warning("写入可视化缓存失败: %s", out_dir, exc_info=True)
    return RenderResult(spec=spec)


async def render_specs(
    config: Config,
    specs: tuple[VisualSpec, ...] | list[VisualSpec],
    *,
    force: bool = False,
) -> list[RenderResult]:
    """Render selected scenes, returning errors instead of raising them."""
    node, problem = _imagekit_problem(config)
    if problem:
        return [RenderResult(spec=spec, error=problem) for spec in specs]
    assert node is not None
    semaphore = asyncio.Semaphore(MAX_RENDER_CONCURRENCY)
    tasks = [
        _render_spec(config, spec, node=node, force=force, semaphore=semaphore) for spec in specs
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    output: list[RenderResult] = []
    for spec, result in zip(specs, results, strict=True):
        if isinstance(result, BaseException):
            output.append(RenderResult(spec=spec, error=f"渲染异常：{result}"))
        else:
            output.append(result)
    return output


async def render_plan(
    config: Config,
    plan: VisualPlan,
    *,
    force: bool = False,
) -> list[RenderResult]:
    """Render every scene, returning errors instead of raising them."""
    return await render_specs(config, plan.specs, force=force)


def build_plan(weeks: list[WeekMetrics]) -> VisualPlan:
    return build_visual_plan(weeks)
