"""China Index Academy monthly new/second-hand house price indices."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Settings
from ..http import HttpClient, HttpError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, render_table, source_header

PAGE_URL = "https://www.cih-index.com/data/index/newHouse.html"
ESF_PAGE_URL = "https://www.cih-index.com/data/index/esfHouse.html"
INITIAL_STATE_MARKER = "window.__INITIAL_STATE__"

META = SourceMeta(
    key="cih_index",
    label="中指云",
    url=PAGE_URL,
    method="GET",
    notes="百城新建/二手住宅价格指数；月度；解析页面 SSR 数据；每月 2 条",
    fetch_type="content",
)


@dataclass(frozen=True, slots=True)
class PageSpec:
    kind: str
    label: str
    id_prefix: str
    url: str


PAGE_SPECS: dict[str, PageSpec] = {
    "newHouse": PageSpec(
        kind="newHouse",
        label="新建住宅",
        id_prefix="newhouse",
        url=PAGE_URL,
    ),
    "esfHouse": PageSpec(
        kind="esfHouse",
        label="二手住宅",
        id_prefix="esfhouse",
        url=ESF_PAGE_URL,
    ),
}

_MONTH_RE = re.compile(r"^(\d{4})[.\-](\d{1,2})$")


class CihIndexSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now
        items: list[RawItem] = []
        warnings: list[str] = []
        for spec in PAGE_SPECS.values():
            try:
                response = client.request(
                    "GET",
                    spec.url,
                    headers={
                        "Accept": "text/html,application/xhtml+xml",
                        "Referer": "https://www.cih-index.com/",
                    },
                )
                item = parse_page(response.text, kind=spec.kind, tz=settings.tz)
            except HttpError as exc:
                warnings.append(f"{spec.label}抓取失败：{_http_message(exc)}")
                continue
            except (TypeError, ValueError) as exc:
                warnings.append(f"{spec.label}解析失败：{exc}")
                continue
            items.append(item)
            if not item.extra.get("cities"):
                warnings.append(f"{spec.label}城市明细为空")
        if not items:
            message = "；".join(warnings) or "没有解析到房价指数"
            raise SourceError(self.meta.key, message)
        return FetchResult(items=tuple(items), warnings=tuple(warnings))

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        lines = [
            source_header(
                self.meta,
                fetched_at=fetched_at,
                raw_paths=raw_paths,
                item_count=len(result.items),
                warnings=result.warnings,
            )
        ]
        for index, item in enumerate(result.items, start=1):
            extra = item.extra
            lines.extend([f"## {index}. {md_link(item.title, item.url)}", ""])
            lines.append(f"- 月份：{extra.get('month_label') or '-'}")
            lines.append(
                f"- 百城均价：{_number_text(extra.get('average'))} {extra.get('unit') or ''}"
            )
            lines.append(f"- 中位数：{_number_text(extra.get('median'))} {extra.get('unit') or ''}")
            lines.append(f"- 环比：{_pct_text(extra.get('mom_pct'))}")
            lines.append(f"- 同比：{_pct_text(extra.get('yoy_pct'))}")
            if extra.get("up_cities") is not None:
                lines.append(
                    f"- 环比上涨/下跌/持平：{_number_text(extra.get('up_cities'))} / "
                    f"{_number_text(extra.get('down_cities'))} / "
                    f"{_number_text(extra.get('flat_cities'))} 城"
                )
            for label, key in (("环比涨幅最大", "top_city"), ("环比跌幅最大", "bottom_city")):
                city = extra.get(key)
                if isinstance(city, Mapping) and city.get("name"):
                    lines.append(
                        f"- {label}：{escape_md(str(city['name']))} "
                        f"{_pct_text(city.get('mom_pct'))}（{_number_text(city.get('price'))} "
                        f"{extra.get('unit') or ''}）"
                    )
            if item.published_at is not None:
                lines.append(
                    f"- 发布：{extra.get('publish_date') or item.published_at.date().isoformat()}"
                )
            if item.tags:
                lines.append(f"- 标签：{escape_md('、'.join(item.tags))}")
            if item.summary:
                lines.append(f"- 摘要：{escape_md(item.summary)}")
            lines.append("")

            cities = extra.get("cities")
            if isinstance(cities, list) and cities:
                lines.extend(["### 城市指数", ""])
                rows: list[list[str]] = []
                for city in cities:
                    if not isinstance(city, Mapping):
                        continue
                    rows.append(
                        [
                            escape_md(str(city.get("city") or "-")),
                            _number_text(city.get("average")),
                            _pct_text(city.get("mom_pct")),
                            _pct_text(city.get("yoy_pct")),
                            _number_text(city.get("median")),
                        ]
                    )
                lines.append(
                    render_table(
                        ["城市", "均价", "环比", "同比", "中位数"],
                        rows,
                    ).rstrip()
                )
            else:
                lines.append("_暂无城市明细。_")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def parse_page(content: str, *, kind: str, tz: ZoneInfo) -> RawItem:
    spec = PAGE_SPECS[kind]
    payload = _initial_state(content)
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("INITIAL_STATE 缺少 data")
    if data.get("type") not in (None, spec.kind):
        raise ValueError(f"页面类型不是 {spec.kind}")
    top_info = data.get("topInfo")
    if not isinstance(top_info, Mapping):
        raise ValueError("页面缺少 topInfo")
    month, year, month_number = _normalize_month(data.get("topInfoDate"))
    average = _int_or_none(top_info.get("average"))
    if average is None:
        raise ValueError("页面缺少百城均价")
    unit = str(top_info.get("averageUnit") or "元/平方米")
    median = _int_or_none(top_info.get("median"))
    mom = _float_or_none(top_info.get("averageHuanBi"))
    yoy = _chart_yoy(data.get("chartData"), month, top_info)
    up_cities = _first_int(top_info, "simpleUpCityNum", "upCityNum")
    down_cities = _int_or_none(top_info.get("downCityNum"))
    flat_cities = _int_or_none(top_info.get("flatCityNum"))
    cities = _cities(data.get("cityIndexInfo"))
    month_label = f"{year}年{month_number}月"
    title = f"{month_label}百城{spec.label}价格指数"
    published_at = _published_at(top_info.get("publishDate"), year, month_number, tz)
    summary = _summary(average, unit, mom, yoy, up_cities, down_cities, flat_cities)
    score_display = f"{month_label} · 百城均价 {average:,} {unit}"
    if mom is not None:
        score_display += f"（环比 {_pct_text(mom)}）"
    return RawItem(
        source=META.key,
        external_id=f"{spec.id_prefix}-{month}",
        title=title,
        url=f"{spec.url}?month={month}",
        summary=summary,
        author="中指研究院",
        language="zh",
        tags=("中指云", "百城价格指数", spec.label, "房地产"),
        score=None,
        score_label="月度指数",
        published_at=published_at,
        extra={
            "kind": spec.kind,
            "month": month,
            "month_label": month_label,
            "period": {
                "kind": "month",
                "label": month_label,
                "start": f"{month}-01",
                "end": date(
                    year, month_number, calendar.monthrange(year, month_number)[1]
                ).isoformat(),
            },
            "publish_date": str(top_info.get("publishDate") or ""),
            "average": average,
            "unit": unit,
            "median": median,
            "mom_pct": mom,
            "yoy_pct": yoy,
            "up_cities": up_cities,
            "down_cities": down_cities,
            "flat_cities": flat_cities,
            "top_city": _city_extreme(top_info, "up"),
            "bottom_city": _city_extreme(top_info, "down"),
            "cities": cities,
            "score_display": score_display,
        },
    )


def _initial_state(content: str) -> Mapping[str, Any]:
    marker = content.find(INITIAL_STATE_MARKER)
    if marker < 0:
        raise ValueError("页面缺少 window.__INITIAL_STATE__")
    start = marker + len(INITIAL_STATE_MARKER)
    while start < len(content) and content[start] in " \t\r\n=":
        start += 1
    try:
        payload, _ = json.JSONDecoder().raw_decode(content, start)
    except json.JSONDecodeError as exc:
        raise ValueError(f"INITIAL_STATE JSON 解析失败: {exc.msg}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("INITIAL_STATE 不是对象")
    return payload


def _normalize_month(value: object) -> tuple[str, int, int]:
    text = str(value or "").strip()
    match = _MONTH_RE.match(text)
    if match is None:
        raise ValueError(f"月份格式无效: {text or '-'}")
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"月份超出范围: {text}")
    return f"{year:04d}-{month:02d}", year, month


def _chart_yoy(chart_data: object, month: str, top_info: Mapping[str, Any]) -> float | None:
    if isinstance(chart_data, list):
        for row in chart_data:
            if not isinstance(row, Mapping):
                continue
            if str(row.get("city") or "") != "全国(百城)":
                continue
            if str(row.get("date") or "") != month:
                continue
            value = _float_or_none(row.get("averageTongBi"))
            if value is not None:
                return value
    return _float_or_none(top_info.get("averageTongBi"))


def _cities(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for row in value:
        if not isinstance(row, Mapping):
            continue
        city = str(row.get("city") or "").strip()
        if not city:
            continue
        result.append(
            {
                "city": city,
                "average": _int_or_none(row.get("average")),
                "median": _int_or_none(row.get("median")),
                "mom_pct": _float_or_none(row.get("averageHuanBi")),
                "yoy_pct": _float_or_none(row.get("averageTongBi")),
            }
        )
    return result


def _city_extreme(top_info: Mapping[str, Any], prefix: str) -> dict[str, Any]:
    name = str(top_info.get(f"{prefix}City") or "").strip()
    if not name:
        return {}
    return {
        "name": name,
        "price": _int_or_none(top_info.get(f"{prefix}CityPrice")),
        "mom_pct": _float_or_none(top_info.get(f"{prefix}CityHuanBi")),
    }


def _published_at(value: object, year: int, month: int, tz: ZoneInfo) -> datetime:
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError:
            parsed = None
        if parsed is not None:
            return datetime.combine(parsed, time.min, tzinfo=tz).astimezone(UTC)
    return datetime(year, month, 1, tzinfo=tz).astimezone(UTC)


def _summary(
    average: int,
    unit: str,
    mom: float | None,
    yoy: float | None,
    up_cities: int | None,
    down_cities: int | None,
    flat_cities: int | None,
) -> str:
    parts = [f"百城均价 {average:,} {unit}"]
    if mom is not None:
        parts.append(f"环比 {_pct_text(mom)}")
    if yoy is not None:
        parts.append(f"同比 {_pct_text(yoy)}")
    if up_cities is not None and down_cities is not None and flat_cities is not None:
        parts.append(f"环比上涨 {up_cities} 城、下跌 {down_cities} 城、持平 {flat_cities} 城")
    return "；".join(parts) + "。"


def _http_message(exc: HttpError) -> str:
    if exc.response is not None:
        return f"HTTP {exc.response.status}"
    return str(exc)


def _first_int(value: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        parsed = _int_or_none(value.get(key))
        if parsed is not None:
            return parsed
    return None


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _number_text(value: object) -> str:
    number = _int_or_none(value)
    return f"{number:,}" if number is not None else "-"


def _pct_text(value: object) -> str:
    number = _float_or_none(value)
    if number is None:
        return "-"
    if abs(number) < 0.005:
        return "0.00%"
    return f"{number:+.2f}%"
