"""Uncached Baidu Place V3 calls for an explicit navigation search.

The application owns one limiter; each operation owns a separate client/budget.
Neither the limiter nor this adapter stores provider results or persists UIDs.
Legacy V2 sampling remains in BaiduClient with its existing cache contract.
"""

import asyncio
import math

import httpx

from ..settings import settings
from .client import BaiduClient
from .errors import BaiduApiError


class BaiduNavigationLimiter:
    """Navigation concurrency plus the shared Baidu client's pacing settings.

    Own this with the application event loop, not in a per-request dependency.
    Multiple server workers require an external/shared quota coordinator; this
    class does not claim to enforce an account-wide daily allowance.
    """

    def __init__(self, *, max_qps: float | None = None,
                 max_concurrency: int | None = None):
        self.max_qps = settings.baidu_max_qps if max_qps is None else max_qps
        self.explicit_qps = max_qps is not None
        if not math.isfinite(self.max_qps) or self.max_qps < 0:
            raise ValueError("百度导航请求频率必须是有限非负数")
        concurrency = settings.baidu_max_concurrency if max_concurrency is None else max_concurrency
        self.semaphore = asyncio.Semaphore(max(1, min(4, concurrency)))


def _text(value, *, maximum=240):
    return value.strip()[:maximum] if isinstance(value, str) else ""


def _point(value):
    if not isinstance(value, dict):
        return None
    raw = (value.get("lng"), value.get("lat"))
    if any(isinstance(number, bool) or not isinstance(number, (int, float)) for number in raw):
        return None
    lng, lat = raw
    if not math.isfinite(lng) or not math.isfinite(lat) or not (-180 <= lng <= 180 and -85 < lat < 85):
        return None
    return {"lng": float(lng), "lat": float(lat), "coordType": "bd09ll"}


def _candidate(item, result_type):
    if not isinstance(item, dict):
        return None
    name = _text(item.get("name"), maximum=160)
    if not name:
        return None
    # Do not truncate an identifier into a different, seemingly valid UID.
    raw_uid = item.get("uid")
    uid = raw_uid.strip() if isinstance(raw_uid, str) and len(raw_uid) <= 255 else ""
    if result_type in ("region_type", "city_type"):
        kind = "region"
    elif result_type == "address_type":
        kind = "address"
    else:
        kind = "poi" if uid else "query"
    detail = item.get("detail_info")
    return {
        "provider": "baidu_place_v3",
        "uid": uid,
        "kind": kind,
        "name": name,
        "address": _text(item.get("address")),
        "province": _text(item.get("province"), maximum=80),
        "city": _text(item.get("city"), maximum=80),
        "district": _text(item.get("district") or item.get("area"), maximum=80),
        "displayPoint": _point(item.get("location")),
        # This is a navigation hint, not a verified pedestrian entrance.
        "navigationPoint": _point(detail.get("navi_location")) if isinstance(detail, dict) else None,
    }


class BaiduNavigationClient(BaiduClient):
    """V3 parameter and response adapter; at most two attempts per operation."""

    def __init__(self, *, limiter: BaiduNavigationLimiter,
                 ak: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(ak=ak, transport=transport, cache_enabled=False,
                         max_qps=(limiter.max_qps if transport is None or limiter.explicit_qps else 0),
                         max_retries=min(1, max(0, settings.baidu_max_retries)))
        self._navigation_limiter = limiter

    def enable_cache(self, cache):
        raise BaiduApiError("导航地点查询不使用持久化结果缓存")

    async def _call(self, path, params):
        # Separate instances isolate authentication halt state and request
        # budgets; the shared limiter bounds the actual outbound attempts.
        async with self._navigation_limiter.semaphore:
            self.limit_requests(2)
            payload = await self._get_json(path, params)
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise BaiduApiError("百度地点服务响应缺少有效的 results")
        return payload

    @staticmethod
    def _query(value, label, maximum):
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise BaiduApiError(f"{label}不能为空且不能超过 {maximum} 个字符")
        return value.strip()

    @staticmethod
    def _page(payload, *, page_num, page_size, default_type="poi_type"):
        result_type = payload.get("result_type", default_type)
        if result_type not in ("poi_type", "region_type", "city_type", "address_type"):
            raise BaiduApiError("百度地点服务返回了未知的结果类型")
        raw = payload["results"]
        items = [candidate for item in raw[:page_size]
                 if (candidate := _candidate(item, result_type)) is not None]
        if raw and not items:
            raise BaiduApiError("百度地点服务未返回有效的候选内容")
        total = payload.get("total")
        total = total if type(total) is int and total >= 0 else None
        return {"items": items, "resultType": result_type, "total": total,
                "truncated": (total > (page_num + 1) * page_size if total is not None
                              else len(raw) >= page_size),
                "rawCount": len(raw), "discardedCount": min(len(raw), page_size) - len(items)}

    async def search_places(self, query: str, region: str, *,
                            page_num: int = 0, page_size: int = 10):
        query = self._query(query, "搜索关键词", 120)
        region = self._query(region, "搜索区域", 80)
        # The public V3 page size is 10..20; the provider caps total at 150.
        if (type(page_num) is not int or type(page_size) is not int or
                not 10 <= page_size <= 20 or not 0 <= page_num <= 149 // page_size):
            raise BaiduApiError("地点检索分页参数无效")
        payload = await self._call("/place/v3/region", {
            "query": query, "region": region, "region_limit": "true",
            "scope": 2, "output": "json", "page_num": page_num,
            "page_size": page_size, "address_result": "false",
        })
        return self._page(payload, page_num=page_num, page_size=page_size)

    async def suggest_places(self, query: str, city: str, *, location=None):
        params = {"query": self._query(query, "搜索关键词", 120),
                  "region": self._query(city, "搜索城市", 80),
                  "region_limit": "true", "output": "json"}
        if location is not None:
            point = _point(location)
            if point is None or location.get("coordType") != "bd09ll":
                raise BaiduApiError("输入提示参考位置必须是有效的 BD-09 坐标")
            params.update({"location": f"{point['lat']},{point['lng']}", "coord_type": 3})
        payload = await self._call("/place/v3/suggestion", params)
        return self._page(payload, page_num=0, page_size=10)

    async def place_detail(self, uid: str):
        uid = self._query(uid, "地点 UID", 255)
        payload = await self._call("/place/v3/detail", {
            "uid": uid, "scope": 2, "output": "json",
        })
        raw = payload["results"]
        if not raw:
            return None
        for item in raw:
            candidate = _candidate(item, "poi_type")
            if candidate is not None and candidate["uid"] == uid:
                if candidate["displayPoint"] is None:
                    raise BaiduApiError("百度地点详情缺少有效的地点坐标")
                return candidate
        raise BaiduApiError("百度地点详情与选中的地点不一致")
