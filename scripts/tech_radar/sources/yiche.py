"""Yiche monthly NEV brand/company sales ranking source."""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import yiche
from ..config import Settings
from ..http import HttpClient
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, render_table, source_header

META = SourceMeta(
    key="yiche",
    label="易车销量榜",
    url=yiche.SOURCE_PAGE,
    method="GET",
    notes="新能源零售量；月度；发布时间不固定，以上月数据是否已发布为准",
    fetch_type="content",
)

SHARE_BASIS = "榜单内合计（非市场总销量）"


class YicheSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        api = yiche.YicheApi(client)
        target_month = settings.yiche_month
        latest_month = ""
        try:
            if target_month == "latest":
                months = api.months()
                latest_month = max(months)
                target_month = _previous_month(now, settings.tz)
                if target_month not in months:
                    raise SourceError(
                        self.meta.key,
                        f"易车最新月份为 {latest_month}，"
                        f"目标月份 {target_month} 尚未发布，本次不抓取",
                    )
            month = target_month
            raw_rows, count = api.brand_rows(month, yiche.YicheParams())
        except yiche.YicheError as exc:
            raise SourceError(self.meta.key, str(exc)) from exc

        if count == 0 or not raw_rows:
            raise SourceError(self.meta.key, f"{month} 没有品牌销量数据（可能尚未发布）")
        total = sum(_int(item.get("num")) for item in raw_rows)
        if total <= 0:
            raise SourceError(self.meta.key, f"{month} 品牌销量合计为 0")
        brands = yiche.normalize_brand_rows(raw_rows, total)
        data_warnings: list[str] = []
        warnings: list[str] = []
        companies: list[dict[str, Any]] = []
        other: dict[str, Any] = {}
        complete = True
        try:
            groups = yiche.load_groups()
            channels = yiche.load_byd_channels()
        except yiche.YicheCompanyError as exc:
            raise SourceError(self.meta.key, str(exc)) from exc
        try:
            serial_rows = api.serial_rows(month, yiche.YicheParams())
            companies, other, company_warnings = yiche.build_company_rank(
                month=month,
                brand_rows=brands,
                serial_rows=serial_rows,
                total=total,
                groups_data=groups,
                byd_channels=channels,
            )
            data_warnings.extend(company_warnings)
        except (yiche.YicheApiError, yiche.YicheCompanyError) as exc:
            complete = False
            warnings.append(f"车企子品牌拆分不可用，仅输出品牌榜：{exc}")

        items: list[RawItem] = []
        if companies:
            items.append(
                _company_item(
                    month=month,
                    target_month=target_month,
                    latest_month=latest_month,
                    total=total,
                    companies=companies,
                    other=other,
                    count=len(companies),
                    warnings=data_warnings,
                )
            )
        items.append(
            _brand_item(
                month=month,
                target_month=target_month,
                latest_month=latest_month,
                total=total,
                brands=brands,
                count=len(brands),
                warnings=[*data_warnings, *warnings],
            )
        )
        return FetchResult(items=tuple(items), warnings=tuple(warnings), complete=complete)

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
        kinds = {str(item.extra.get("kind") or "") for item in result.items}
        if "company_rank" in kinds:
            item = next(item for item in result.items if item.extra.get("kind") == "company_rank")
            lines.extend(_company_section(item.extra))
        if "brand_rank" in kinds:
            item = next(item for item in result.items if item.extra.get("kind") == "brand_rank")
            lines.extend(_brand_section(item.extra))
        lines.extend(_caliber_section(result.items))
        return "\n".join(lines).rstrip() + "\n"


def _company_item(
    *,
    month: str,
    target_month: str,
    latest_month: str,
    total: int,
    companies: Sequence[Mapping[str, Any]],
    other: Mapping[str, Any],
    count: int,
    warnings: Sequence[str] = (),
) -> RawItem:
    label = _month_label(month)
    top = list(companies[:3])
    summary = f"{label}新能源车企零售榜，合计 {total:,} 辆。"
    if top:
        summary += (
            "；".join(
                f"{row['name']} {int(row['sales']):,} 辆（{_pct(row.get('share'))}）" for row in top
            )
            + "。"
        )
    return RawItem(
        source=META.key,
        external_id=f"yiche-company-{month}",
        title=f"{label}新能源车企销量与市场份额",
        url=f"{yiche.SOURCE_PAGE}?month={month}&view=company",
        summary=summary,
        author="易车",
        language="zh",
        tags=("易车", "汽车", "汽车销量", "新能源车", "车企"),
        score=None,
        score_label="月度零售量",
        extra={
            "kind": "company_rank",
            "month": month,
            "target_month": target_month,
            "latest_month": latest_month,
            "period": _period(month),
            "total": total,
            "count": count,
            "companies": list(companies),
            "other": dict(other),
            "share_basis": SHARE_BASIS,
            "warnings": list(warnings),
            "score_display": f"{label} · {count} 个车企/品牌分组 · 合计 {total:,} 辆",
        },
    )


def _brand_item(
    *,
    month: str,
    target_month: str,
    latest_month: str,
    total: int,
    brands: Sequence[Mapping[str, Any]],
    count: int,
    warnings: Sequence[str] = (),
) -> RawItem:
    label = _month_label(month)
    top = list(brands[:3])
    summary = f"{label}新能源品牌零售榜，共 {count} 个品牌、合计 {total:,} 辆。"
    if top:
        summary += (
            "；".join(
                f"{row['brand']} {int(row['sales']):,} 辆（{_pct(row.get('share'))}）"
                for row in top
            )
            + "。"
        )
    return RawItem(
        source=META.key,
        external_id=f"yiche-brand-{month}",
        title=f"{label}新能源品牌销量排行",
        url=f"{yiche.SOURCE_PAGE}?month={month}&view=brand",
        summary=summary,
        author="易车",
        language="zh",
        tags=("易车", "汽车", "汽车销量", "新能源车", "品牌"),
        score=None,
        score_label="月度零售量",
        extra={
            "kind": "brand_rank",
            "month": month,
            "target_month": target_month,
            "latest_month": latest_month,
            "period": _period(month),
            "total": total,
            "count": count,
            "brands": list(brands),
            "share_basis": SHARE_BASIS,
            "warnings": list(warnings),
            "score_display": f"{label} · {count} 个品牌 · 合计 {total:,} 辆",
        },
    )


def _company_section(extra: Mapping[str, Any]) -> list[str]:
    companies = extra.get("companies") or []
    other = extra.get("other") or {}
    total = int(extra.get("total") or 0)
    lines = ["## 车企排行", ""]
    rows: list[list[str]] = []
    for index, company in enumerate(companies, start=1):
        if not isinstance(company, Mapping):
            continue
        children = company.get("children") or []
        child_text = " / ".join(
            f"{escape_md(str(child.get('name') or ''))} {int(child.get('sales') or 0):,}"
            for child in children[:5]
            if isinstance(child, Mapping)
        )
        if len(children) > 5:
            child_text += " …"
        rows.append(
            [
                str(index),
                escape_md(str(company.get("name") or "")),
                _kind_label(company),
                f"{int(company.get('sales') or 0):,}",
                _pct(company.get("share")),
                child_text or "-",
            ]
        )
    lines.append(
        render_table(
            ["排名", "车企/品牌", "类型", "销量", "市场份额", "主要子品牌"],
            rows,
        ).rstrip()
    )
    lines.append("")

    child_rows: list[list[str]] = []
    for company in companies:
        if not isinstance(company, Mapping):
            continue
        for child in company.get("children") or []:
            if not isinstance(child, Mapping):
                continue
            child_rows.append(
                [
                    escape_md(str(company.get("name") or "")),
                    escape_md(str(child.get("name") or "")),
                    f"{int(child.get('sales') or 0):,}",
                    _pct(child.get("share")),
                    _pct(child.get("share_of_company")),
                    str(child.get("source") or "-"),
                ]
            )
    if child_rows:
        lines.extend(["## 子品牌明细", ""])
        lines.append(
            render_table(
                ["车企", "子品牌", "销量", "市场份额", "占车企", "来源"],
                child_rows,
            ).rstrip()
        )
        lines.append("")

    if other:
        lines.extend(
            [
                "## 其他",
                "",
                f"- {escape_md(str(other.get('name') or '其他'))}："
                f"{int(other.get('sales') or 0):,} 辆（{_pct(other.get('share'))}）"
                f"{('；' + escape_md(str(other.get('note')))) if other.get('note') else ''}",
                "",
            ]
        )
    mapped = sum(int(row.get("sales") or 0) for row in companies if isinstance(row, Mapping))
    lines.extend(
        [
            f"> 榜单合计：{total:,} 辆；车企已归类：{mapped:,} 辆。",
            "",
        ]
    )
    return lines


def _brand_section(extra: Mapping[str, Any]) -> list[str]:
    brands = extra.get("brands") or []
    total = int(extra.get("total") or 0)
    lines = ["## 品牌排行", ""]
    rows: list[list[str]] = []
    for index, brand in enumerate(brands, start=1):
        if not isinstance(brand, Mapping):
            continue
        rows.append(
            [
                str(brand.get("rank") or index),
                escape_md(str(brand.get("brand") or "")),
                f"{int(brand.get('sales') or 0):,}",
                _pct(brand.get("share")),
                _change(brand.get("rank_change")),
            ]
        )
    lines.append(
        render_table(
            ["排名", "品牌", "销量", "市场份额", "较上月"],
            rows,
        ).rstrip()
    )
    lines.extend(["", f"> 品牌合计：{total:,} 辆。", ""])
    return lines


def _caliber_section(items: Sequence[RawItem]) -> list[str]:
    extra = next(
        (item.extra for item in items if item.extra.get("kind") == "brand_rank"),
        next((item.extra for item in items if item.extra), {}),
    )
    total = int(extra.get("total") or 0)
    warnings = extra.get("warnings") or []
    target_month = str(extra.get("target_month") or extra.get("month") or "")
    latest_month = str(extra.get("latest_month") or "")
    lines = [
        "## 口径与校验",
        "",
        "- 数据来源：易车 App「销量排行榜 → 品牌销量」。",
        "- 口径：新能源 · 零售量 · 全国；单位：辆。",
        f"- 目标月份：{target_month or '-'}；实际抓取：{extra.get('month') or '-'}"
        + (f"；易车当前最新：{latest_month}" if latest_month else "")
        + "。",
        f"- 市场份额分母：{SHARE_BASIS}（{total:,} 辆），不是全市场总销量。",
        "- 品牌榜与车企榜是不同口径：品牌榜按品牌单列，车企榜按 master_id 及子品牌规则聚合。",
        "- 比亚迪王朝/海洋按车型名拆分，未匹配车型计入「其他」；鸿蒙智行按车型标签拆分。",
        "- 易车发布时间不固定；定时任务以月份 API 是否出现目标月份判定是否发布。",
        "",
    ]
    if warnings:
        lines.append("### 数据提示")
        lines.append("")
        for warning in warnings:
            lines.append(f"- {escape_md(str(warning))}")
        lines.append("")
    return lines


def _previous_month(now: datetime, tz: ZoneInfo) -> str:
    local = now.astimezone(tz)
    year = local.year
    month = local.month - 1
    if month == 0:
        year -= 1
        month = 12
    return f"{year:04d}-{month:02d}"


def _period(month: str) -> dict[str, str]:
    year, mon = (int(part) for part in month.split("-"))
    last = calendar.monthrange(year, mon)[1]
    return {
        "kind": "month",
        "label": _month_label(month),
        "start": f"{year:04d}-{mon:02d}-01",
        "end": f"{year:04d}-{mon:02d}-{last:02d}",
    }


def _month_label(month: str) -> str:
    year, mon = (int(part) for part in month.split("-"))
    return f"{year}年{mon}月"


def _kind_label(company: Mapping[str, Any]) -> str:
    if company.get("kind") == "foreign_brand":
        return "外资品牌"
    return "车企"


def _pct(value: object) -> str:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "-"
    return f"{number * 100:.2f}%"


def _change(value: object) -> str:
    if value is None:
        return "—"
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return "—"
    if number > 0:
        return f"↑{number}"
    if number < 0:
        return f"↓{abs(number)}"
    return "="


def _int(value: object) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0
