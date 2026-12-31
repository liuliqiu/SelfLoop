"""Yiche monthly NEV brand and company sales ranking.

The public web page only exposes a series ranking; the app endpoints are signed
with keys embedded in the public frontend bundle.  This module ports the logic
from the standalone blog script so the tech radar monthly task can use it.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .http import HttpClient, HttpError

BRAND_RANK_API = "https://mhapi.yiche.com/hcar/h_car/pc/api/v1/ranking/get_brand_sale_ranking"
SERIAL_RANK_API = "https://mhapi.yiche.com/hcar/h_car/pc/api/v1/ranking/get_serial_sales_ranking"
MONTH_API = "https://mapi.yiche.com/web_api/car_model_api/api/v1/ranking/get_year_month_rank_time"

DEFAULT_PC_SECRET = "19DDD1FBDFF065D3A4DA777D2D7A81EC"  # gitleaks:allow: public yiche web constant
DEFAULT_PC_CID = "508"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
REFERER = "https://car.yiche.com/newcar/salesrank/"
SOURCE_PAGE = "https://car.yiche.com/newcar/salesrank/"
DATA_DIR = Path(__file__).resolve().parent / "data"
GROUPS_FILE = DATA_DIR / "yiche_groups.json"
BYD_CHANNELS_FILE = DATA_DIR / "yiche_byd_channels.json"

SERIAL_ENERGY = {1: 6, 2: 1, 3: 2, 4: 3, 5: 7, -1: -1}

MAX_PAGES = 50


class YicheError(RuntimeError):
    """Base error for Yiche fetching or aggregation."""


class YicheApiError(YicheError):
    """A Yiche API request failed or returned an unusable payload."""


class YicheCompanyError(YicheError):
    """Company/sub-brand aggregation could not be produced."""


@dataclass(frozen=True, slots=True)
class YicheParams:
    sale_type: int = 1
    energy: int = 1
    city_id: int = 0
    page_size: int = 100


@dataclass(slots=True)
class YicheApi:
    client: HttpClient
    clock: Callable[[], float] = time.time
    secret: str = ""
    cid: str = ""

    def __post_init__(self) -> None:
        self.secret = self.secret or os.environ.get("YICHE_PC_SECRET", DEFAULT_PC_SECRET)
        self.cid = self.cid or os.environ.get("YICHE_PC_CID", DEFAULT_PC_CID)

    def months(self, num: int = 24) -> list[str]:
        data = self._get(MONTH_API, {"num": num}, platform="pc")
        values = data.get("month")
        if not isinstance(values, list):
            raise YicheApiError("月份列表缺少 month 数组")
        months = [str(value)[:7] for value in values if str(value)[:7]]
        if not months:
            raise YicheApiError("月份列表为空")
        return months

    def brand_rows(self, month: str, params: YicheParams) -> tuple[list[dict[str, Any]], int]:
        rows: list[dict[str, Any]] = []
        total = 0
        for page in range(1, MAX_PAGES + 1):
            data = self._get(
                BRAND_RANK_API,
                {
                    "date": f"{month}-01",
                    "priceRange": "-1",
                    "level": "-1",
                    "manu": "-1",
                    "saleType": str(params.sale_type),
                    "isNewEnergy": str(params.energy),
                    "size": str(params.page_size),
                    "pageIndex": str(page),
                    "cityId": str(params.city_id),
                },
                platform="pc",
                city_id=params.city_id,
            )
            total = int(data.get("count") or 0)
            batch = data.get("list")
            if not isinstance(batch, list) or not batch:
                break
            rows.extend(dict(item) for item in batch if isinstance(item, Mapping))
            if len(rows) >= total:
                break
        return rows, total

    def serial_rows(self, month: str, params: YicheParams) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        serial_energy = SERIAL_ENERGY.get(params.energy, 6)
        total = 0
        for page in range(1, MAX_PAGES + 1):
            data = self._get(
                SERIAL_RANK_API,
                {
                    "date": f"{month}-01",
                    "priceRange": "-1",
                    "level": "-1",
                    "manu": "-1",
                    "saleType": str(params.sale_type),
                    "energy": str(serial_energy),
                    "size": str(params.page_size),
                    "pageIndex": str(page),
                    "cityId": str(params.city_id),
                },
                platform="pc",
                city_id=params.city_id,
            )
            total = int(data.get("count") or 0)
            batch = data.get("list")
            if not isinstance(batch, list) or not batch:
                break
            rows.extend(dict(item) for item in batch if isinstance(item, Mapping))
            if len(rows) >= total:
                break
        return rows

    def _get(
        self,
        url: str,
        data: Mapping[str, Any],
        *,
        platform: str,
        city_id: int = 0,
    ) -> dict[str, Any]:
        timestamp = str(int(self.clock() * 1000))
        param = compact_json(dict(data))
        query = urlencode({"cid": self.cid, "param": param})
        headers = {
            "x-platform": platform,
            "x-timestamp": timestamp,
            "cid": self.cid,
            "x-sign": sign_param(self.secret, self.cid, param, timestamp),
            "x-city-id": str(city_id),
            "x-ip-address": "",
            "x-user-guid": "",
            "Content-Type": "application/json;charset=UTF-8",
            "User-Agent": USER_AGENT,
            "Referer": REFERER,
        }
        try:
            response = self.client.request("GET", f"{url}?{query}", headers=headers)
        except HttpError as exc:
            status = exc.response.status if exc.response else "?"
            raise YicheApiError(f"请求失败: HTTP {status}") from exc
        try:
            payload: Any = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise YicheApiError("API 返回非 JSON") from exc
        if not isinstance(payload, Mapping):
            raise YicheApiError("API 返回格式错误")
        status = str(payload.get("status", ""))
        if status != "1":
            message = str(payload.get("message") or "unknown")
            hint = ""
            if status == "11006":
                hint = "；请更新 YICHE_PC_SECRET / YICHE_PC_CID"
            raise YicheApiError(f"API status={status}: {message}{hint}")
        body = payload.get("data")
        if not isinstance(body, Mapping):
            raise YicheApiError("API 缺少 data")
        return dict(body)


def compact_json(data: Mapping[str, Any]) -> str:
    return json.dumps(dict(data), separators=(",", ":"), ensure_ascii=False)


def sign_param(secret: str, cid: str, param: str, timestamp: str) -> str:
    raw = f"cid={cid}&param={param}{secret}{timestamp}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def normalize_brand_rows(raw_rows: Sequence[Mapping[str, Any]], total: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in raw_rows:
        sales = _int(item.get("num"))
        rows.append(
            {
                "rank": _int_or_none(item.get("rank")),
                "brand": str(item.get("brandName") or ""),
                "sales": sales,
                "share": _share(sales, total),
                "rank_change": _int_or_none(item.get("diff")),
                "master_id": _int_or_none(item.get("masterId")),
                "brand_id": _int_or_none(item.get("brandId")),
                "brand_ids": str(item.get("brandIds") or ""),
            }
        )
    rows.sort(key=lambda row: (row["rank"] is None, row["rank"] or 0))
    return rows


def load_groups(path: Path = GROUPS_FILE) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise YicheCompanyError(f"无法读取分组配置 {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise YicheCompanyError(f"分组配置格式错误: {path}")
    return data


def load_byd_channels(path: Path = BYD_CHANNELS_FILE) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise YicheCompanyError(f"无法读取比亚迪渠道配置 {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("channels"), dict):
        raise YicheCompanyError(f"比亚迪渠道配置格式错误: {path}")
    return data


def build_company_rank(
    *,
    month: str,
    brand_rows: Sequence[Mapping[str, Any]],
    serial_rows: Sequence[Mapping[str, Any]],
    total: int,
    groups_data: Mapping[str, Any],
    byd_channels: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    groups = groups_data.get("groups")
    if not isinstance(groups, list):
        raise YicheCompanyError("分组配置缺少 groups")
    if not serial_rows:
        raise YicheCompanyError("车型明细为空，无法拆分车企子品牌")

    channels = byd_channels.get("channels") or {}
    fallback = str(byd_channels.get("fallback") or "其他")
    channel_masters = {
        _int(child.get("from_master"))
        for group in groups
        if isinstance(group, Mapping)
        for child in group.get("children") or []
        if isinstance(child, Mapping) and child.get("channel")
    }
    channel_sums, channel_unknown = _channel_sums(serial_rows, channels, fallback, channel_masters)
    tag_sums = _tag_sums(serial_rows)
    warnings: list[str] = []
    if channel_unknown:
        warnings.append("比亚迪未匹配车型已计入其他：" + "、".join(sorted(set(channel_unknown))))

    built: list[dict[str, Any]] = []
    mapped = 0
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        children_in = group.get("children")
        group_name = str(group.get("name") or "")
        children: list[dict[str, Any]] = []
        if isinstance(children_in, list) and children_in:
            for child in children_in:
                if not isinstance(child, Mapping):
                    continue
                child_name = str(child.get("name") or "")
                source = str(child.get("source") or "ranking")
                sales = _child_sales(
                    child,
                    group,
                    brand_rows,
                    serial_rows,
                    channel_sums,
                    tag_sums,
                    fallback,
                )
                if sales <= 0:
                    continue
                children.append(
                    {
                        "name": child_name,
                        "sales": sales,
                        "share": _share(sales, total),
                        "share_of_company": 0.0,
                        "source": source,
                    }
                )
            group_sales = sum(child["sales"] for child in children)
        else:
            group_sales = _brand_sales(
                brand_rows,
                _int_list(group.get("master_ids")),
                None,
            )
        if group_sales <= 0:
            continue
        for child in children:
            child["share_of_company"] = _share(child["sales"], group_sales)
        children.sort(key=lambda item: -int(item["sales"]))
        mapped += group_sales
        row: dict[str, Any] = {
            "id": str(group.get("id") or ""),
            "name": group_name,
            "kind": str(group.get("kind") or "company"),
            "sales": group_sales,
            "share": _share(group_sales, total),
            "children": children,
        }
        if group.get("company"):
            row["company"] = str(group["company"])
        built.append(row)

    built.sort(key=lambda item: (-int(item["sales"]), str(item["name"])))
    other_sales = total - mapped
    if other_sales < 0:
        warnings.append(f"分组销量超过榜单总量，其他已按 0 处理（差值 {other_sales}）")
        other_sales = 0
    other = {
        "name": str((groups_data.get("other") or {}).get("name") or "其他"),
        "sales": other_sales,
        "share": _share(other_sales, total),
        "note": str((groups_data.get("other") or {}).get("note") or ""),
    }
    warnings.extend(_unknown_brand_warnings(brand_rows, groups))
    warnings.extend(_unknown_tag_warnings(serial_rows, groups))
    del month
    return built, other, warnings


def _child_sales(
    child: Mapping[str, Any],
    group: Mapping[str, Any],
    brand_rows: Sequence[Mapping[str, Any]],
    serial_rows: Sequence[Mapping[str, Any]],
    channel_sums: Mapping[str, int],
    tag_sums: Mapping[str, int],
    fallback: str,
) -> int:
    source = str(child.get("source") or "ranking")
    if source == "serial":
        from_master = _int(child.get("from_master"))
        if child.get("channel"):
            channel = str(child["channel"])
            if channel == fallback:
                # The fallback bucket receives unmatched models once.
                return channel_sums.get(f"__fallback__{from_master}", 0)
            return channel_sums.get(f"{from_master}:{channel}", 0)
        if child.get("serial_tag"):
            return tag_sums.get(f"{from_master}:{child['serial_tag']}", 0)
        raise YicheCompanyError(f"serial 子项缺少 channel / serial_tag: {child.get('name')}")
    master_ids = _int_list(child.get("master_ids")) or _int_list(group.get("master_ids"))
    brand_ids = _int_list(child.get("brand_ids")) or None
    return _brand_sales(brand_rows, master_ids, brand_ids)


def _brand_sales(
    rows: Sequence[Mapping[str, Any]],
    master_ids: set[int],
    brand_ids: set[int] | None,
) -> int:
    total = 0
    for row in rows:
        master = _int_or_none(row.get("master_id"))
        if master not in master_ids:
            continue
        if brand_ids is not None and _int_or_none(row.get("brand_id")) not in brand_ids:
            continue
        total += _int(row.get("sales"))
    return total


def _channel_sums(
    serial_rows: Sequence[Mapping[str, Any]],
    channels: Mapping[str, Any],
    fallback: str,
    masters: set[int],
) -> tuple[dict[str, int], list[str]]:
    name_map: dict[str, str] = {}
    for channel, names in channels.items():
        if isinstance(names, list):
            for name in names:
                name_map[str(name)] = str(channel)
    result: dict[str, int] = {}
    unknown: list[str] = []
    for row in serial_rows:
        master = _int(row.get("masterId"))
        if master not in masters:
            continue
        name = str(row.get("serialName") or "")
        assigned = name_map.get(name, fallback)
        key = f"{master}:{assigned}"
        result[key] = result.get(key, 0) + _int(row.get("num"))
        if assigned == fallback and name not in name_map:
            unknown.append(name)
            result[f"__fallback__{master}"] = result.get(f"__fallback__{master}", 0) + _int(
                row.get("num")
            )
    return result, unknown


def _tag_sums(serial_rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    result: dict[str, int] = {}
    for row in serial_rows:
        master = _int(row.get("masterId"))
        tag = serial_tag(row)
        key = f"{master}:{tag}"
        result[key] = result.get(key, 0) + _int(row.get("num"))
    return result


def serial_tag(row: Mapping[str, Any]) -> str:
    return str(row.get("modelTagsStatic") or "").split("/")[0]


def _unknown_brand_warnings(
    brand_rows: Sequence[Mapping[str, Any]],
    groups: Sequence[Any],
) -> list[str]:
    known: set[int] = set()
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        known.update(_int_list(group.get("master_ids")))
        for child in group.get("children") or []:
            if isinstance(child, Mapping):
                known.add(_int(child.get("from_master")))
                known.update(_int_list(child.get("master_ids")))
    unknown = sorted(
        {
            str(row.get("brand") or "")
            for row in brand_rows
            if _int_or_none(row.get("master_id")) not in known
        }
    )
    if not unknown:
        return []
    return ["未匹配到车企分组的品牌已计入其他：" + "、".join(unknown)]


def _unknown_tag_warnings(
    serial_rows: Sequence[Mapping[str, Any]],
    groups: Sequence[Any],
) -> list[str]:
    known: set[tuple[int, str]] = set()
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        for child in group.get("children") or []:
            if isinstance(child, Mapping) and child.get("serial_tag"):
                known.add((_int(child.get("from_master")), str(child["serial_tag"])))
    unknown = sorted(
        {
            serial_tag(row)
            for row in serial_rows
            if (_int(row.get("masterId")), serial_tag(row)) not in known
            and _int(row.get("masterId")) in {master for master, _ in known}
        }
    )
    if not unknown:
        return []
    return ["未匹配到车企子品牌的鸿蒙智行车型已计入其他：" + "、".join(unknown)]


def _share(value: int, total: int) -> float:
    return round(value / total, 6) if total else 0.0


def _int(value: object) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _int_list(value: object) -> set[int]:
    if not isinstance(value, list):
        return set()
    result: set[int] = set()
    for item in value:
        parsed = _int_or_none(item)
        if parsed is not None:
            result.add(parsed)
    return result
