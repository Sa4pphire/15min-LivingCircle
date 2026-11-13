"""Server-owned, region-bound A-to-B navigation plans for the chat assistant.

Place candidates come from a region snapshot or the existing Baidu client, never
from model/browser coordinates. Plans do not create analyses or edit road graphs.
"""

import asyncio
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
import math
import re
import sqlite3
from time import monotonic
from uuid import uuid4

import httpx

from .agent_tools import ToolError
from .baidu.client import BaiduClient
from .baidu.errors import BaiduApiError
from .engine import EngineBusy, EngineError
from .manual_graph_edits import graph_revision
from .network import _local_point, _to_map_coordinate, _valid_xy
from .poi_routes import RouteUnavailable
from .region_package import load_region_by_id, validate_region_center
from .region_pois import project_bd09, read_region_pois
from .sampled_poi_routes import _result as sampled_route_result
from .schemas import CenterPoint


PLAN_CAPACITY = 100
PLAN_IDLE_SECONDS = 600
MAX_CANDIDATES = 5
PLACE_SEARCH_SECONDS = 20
ORIGIN_TOLERANCE_METERS = 1.0


def _text(value):
    return re.sub(r"\s+", "", value).casefold() if isinstance(value, str) else ""


def _geographic(point):
    return (_valid_xy(point) and -180 <= point[0] <= 180 and -85 < point[1] < 85)


def _center(place):
    return CenterPoint(lng=place["lng"], lat=place["lat"], coordType=place["coordType"])


async def _owned_read(function, *arguments):
    """Retain the caller's admission slot until its real read thread has ended."""
    task = asyncio.create_task(asyncio.to_thread(function, *arguments), name="agent-navigation-read")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Cancelling the await cannot stop filesystem/JSON work already running.
        # Repeated cancellation must not release the caller's shared budget early.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


@dataclass
class NavigationPlan:
    owner: str
    scope: dict
    revision: tuple[str, str]
    origin_query: str
    destination_query: str
    origins: list[dict] = field(default_factory=list)
    destinations: list[dict] = field(default_factory=list)
    origin_id: str | None = None
    destination_id: str | None = None
    touched: float = field(default_factory=monotonic)
    busy: bool = True
    frozen: bool = False
    cached_key: tuple | None = None
    cached_action: dict | None = None


class AgentNavigation:
    def __init__(self):
        self.plans: OrderedDict[str, NavigationPlan] = OrderedDict()
        self.closed = False

    @staticmethod
    def _scope(scope):
        if (not isinstance(scope, dict) or scope.get("mode") not in ("real", "synthetic")
                or not isinstance(scope.get("regionId"), str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", scope["regionId"])):
            raise ToolError("NAVIGATION_INVALID_SCOPE", "请先选择有效的区域和计算模式。")
        return {"regionId": scope["regionId"], "mode": scope["mode"]}

    def _prune(self):
        now = monotonic()
        for identity, plan in list(self.plans.items()):
            if not plan.busy and now - plan.touched >= PLAN_IDLE_SECONDS:
                del self.plans[identity]

    def _get(self, owner, identity, scope):
        if self.closed:
            raise ToolError("NAVIGATION_UNAVAILABLE", "导航助手正在关闭，请稍后重试。")
        self._prune()
        plan = self.plans.get(identity) if isinstance(identity, str) else None
        if plan is None or plan.owner != owner:
            raise ToolError("NAVIGATION_PLAN_EXPIRED", "导航计划不存在或已过期，请重新说明起点和终点。")
        if plan.scope != self._scope(scope):
            raise ToolError("NAVIGATION_SCOPE_CHANGED", "区域或计算模式已变化，请重新规划导航。")
        if plan.busy:
            raise ToolError("NAVIGATION_PLAN_BUSY", "这份导航计划仍在处理中，请等待完成。")
        return plan

    @staticmethod
    async def _load(scope):
        def read():
            region = load_region_by_id(scope["regionId"])
            description = region.graph_description()
            graph = description["header"]
            key = "originWgs84" if "originWgs84" in graph else "originBd09"
            origin = graph.get(key, {})
            if (not description["nodeCount"] or not description["edgeCount"]
                    or not _geographic([origin.get("lng"), origin.get("lat")])):
                raise ToolError("NAVIGATION_REGION_NOT_READY", "当前区域尚无可用路网，请先完成路网建模。")
            if scope["mode"] == "synthetic" and graph.get("synthetic") is not True:
                raise ToolError("NAVIGATION_REGION_UNSUPPORTED", "当前区域未提供可用于合成导航的路网。")
            from .region_access import revision_pair
            return region, description, revision_pair(region)
        try:
            return await _owned_read(read)
        except ToolError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ToolError("NAVIGATION_REGION_UNAVAILABLE", "区域数据暂时不可用，请重新加载区域后再试。") from exc

    async def _current(self, plan):
        region, description, revision = await self._load(plan.scope)
        if revision != plan.revision:
            raise ToolError("NAVIGATION_REGION_CHANGED", "区域路网或地点数据已更新，请重新规划并计算生活圈。")
        return region, description

    def _reserve(self, plan):
        self._prune()
        while len(self.plans) >= PLAN_CAPACITY:
            identity = next((key for key, value in self.plans.items() if not value.busy), None)
            if identity is None:
                raise ToolError("NAVIGATION_BUSY", "导航计划数量已达上限，请稍后重试。")
            del self.plans[identity]
        identity = uuid4().hex
        self.plans[identity] = plan
        return identity

    def _release(self, identity, plan):
        plan.busy = False
        plan.touched = monotonic()
        if identity in self.plans:
            self.plans.move_to_end(identity)

    @staticmethod
    def _rank(places, query, *, require_match):
        query = _text(query)
        exact, matches = [], []
        for place in places:
            name, address = _text(place["name"]), _text(place["address"])
            if query in (name, address, name + address, address + name):
                exact.append(place)
            if not require_match or any(query in value for value in (name, address, name + address)):
                matches.append(place)
        values = exact or matches
        values.sort(key=lambda place: (_text(place["name"]), _text(place["address"]), place["id"]))
        return values[:MAX_CANDIDATES], len(values) > MAX_CANDIDATES

    @staticmethod
    def _places(region, description, records, mode, source):
        graph, bounds = description["header"], description["boundsMeters"]
        key = "originWgs84" if "originWgs84" in graph else "originBd09"
        native_type = "wgs84ll" if key == "originWgs84" else "bd09ll"
        origin = graph[key]
        project = None
        values = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            identity, name, address = record.get("uid"), record.get("name"), record.get("address", "")
            geographic = [record.get("lng"), record.get("lat")]
            if (not isinstance(identity, str) or not identity or len(identity) > 255
                    or not isinstance(name, str) or not name.strip() or not isinstance(address, str)
                    or record.get("coordType", "bd09ll") != "bd09ll" or not _geographic(geographic)):
                continue
            local = record.get("localPointMeters")
            if not _valid_xy(local):
                if native_type == "bd09ll":
                    local = list(_local_point(CenterPoint(lng=geographic[0], lat=geographic[1], coordType="bd09ll"), origin))
                else:
                    if project is None:
                        project = project_bd09(region)
                    local = project(geographic)
            if (not _valid_xy(local) or not bounds["minX"] <= local[0] <= bounds["maxX"]
                    or not bounds["minY"] <= local[1] <= bounds["maxY"]):
                continue
            # Snapshot local coordinates are already tied to this graph's frame.
            # Reverse that frame for synthetic analysis instead of relabeling BD-09.
            coordinates = _to_map_coordinate(local, origin) if mode == "synthetic" else geographic
            values[identity] = {"id": identity, "name": name.strip()[:160], "address": address[:240],
                                "lng": coordinates[0], "lat": coordinates[1],
                                "coordType": native_type if mode == "synthetic" else "bd09ll", "source": source}
        return list(values.values())

    @staticmethod
    def _validate_places(region, places):
        for place in places:
            validate_region_center(_center(place), region)

    async def _find(self, region, description, scope, query):
        def local():
            document = read_region_pois(region)
            records = document.get("items", []) if document else []
            places = self._places(region, description, records, scope["mode"], "region_package")
            candidates, truncated = self._rank(places, query, require_match=True)
            self._validate_places(region, candidates)
            return candidates, truncated
        try:
            candidates, truncated = await _owned_read(local)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ToolError("NAVIGATION_COORDINATES_UNAVAILABLE", "当前区域缺少可用的地点坐标校准，请在地图手选地点或更新区域数据。") from exc
        if candidates:
            return candidates, truncated
        client = BaiduClient(cache_enabled=True)
        try:
            if not client.has_ak:
                raise ToolError("NAVIGATION_PLACE_NOT_FOUND", "本地区域地点快照中没有匹配记录；请配置地图服务，或在地图手选起点和终点。")
            client.limit_requests(2)
            graph, bounds = description["header"], description["boundsMeters"]
            key = "originWgs84" if "originWgs84" in graph else "originBd09"
            native_type = "wgs84ll" if key == "originWgs84" else "bd09ll"
            midpoint = [(bounds["minX"] + bounds["maxX"]) / 2, (bounds["minY"] + bounds["maxY"]) / 2]
            center = tuple(_to_map_coordinate(midpoint, graph[key]))
            radius = max(100, min(5000, math.ceil(math.hypot(bounds["maxX"] - bounds["minX"],
                                                            bounds["maxY"] - bounds["minY"]) / 2 + 50)))
            records, incomplete = [], False
            async with asyncio.timeout(PLACE_SEARCH_SECONDS):
                for page_number in range(2):
                    page = await client.search_poi_page(query, center, radius, page_num=page_number,
                                                       page_size=20, coord_type=native_type)
                    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                        raise ToolError("NAVIGATION_PLACE_UNAVAILABLE", "地图地点查询没有返回可用结果，请稍后重试。")
                    records.extend(page["items"])
                    total = page.get("total")
                    read_count = (page_number + 1) * 20
                    more = (isinstance(total, int) and not isinstance(total, bool) and total > read_count)
                    if total is None:
                        more = page.get("rawCount", len(page["items"])) >= 20
                    if not more:
                        break
                    incomplete = page_number == 1
            places = await _owned_read(self._places, region, description, records, scope["mode"], "baidu_place_v2")
            candidates, truncated = self._rank(places, query, require_match=False)
            await _owned_read(self._validate_places, region, candidates)
            if not candidates:
                raise ToolError("NAVIGATION_PLACE_NOT_FOUND", "本轮检索未找到当前路网范围内的匹配地点，请补充名称、地址或在地图手选。")
            # Baidu may return a single related place for a query that does not
            # occur in its name/address. Relevance alone is not unique identity:
            # retain the candidate, but require an explicit user selection.
            explainable, _ = self._rank(candidates, query, require_match=True)
            return candidates, truncated or incomplete or not explainable
        except ToolError:
            raise
        except (httpx.HTTPError, BaiduApiError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, TimeoutError) as exc:
            raise ToolError("NAVIGATION_PLACE_UNAVAILABLE", "地点查询失败或坐标无法校准，请稍后重试，也可在地图手选起点和终点。") from exc
        finally:
            await client.aclose()

    @staticmethod
    def _result(identity, plan):
        origin = next((place for place in plan.origins if place["id"] == plan.origin_id), None)
        destination = next((place for place in plan.destinations if place["id"] == plan.destination_id), None)
        ready = origin is not None and destination is not None
        if ready and origin["id"] == destination["id"]:
            raise ToolError("NAVIGATION_SAME_PLACE", "起点和终点指向同一地点，请确认目的地。")
        if ready:
            # A previously emitted start_journey action must never resolve to a
            # different destination when it reaches the browser/API later.
            plan.frozen = True
        navigation = {"planId": identity, "status": "ready" if ready else "needs_selection",
                      "scope": dict(plan.scope), "originCandidates": deepcopy(plan.origins),
                      "destinationCandidates": deepcopy(plan.destinations),
                      "selectedOriginId": plan.origin_id, "selectedDestinationId": plan.destination_id}
        action = {"type": "start_journey", "planId": identity, "scope": dict(plan.scope),
                  "origin": deepcopy(origin), "destination": deepcopy(destination)} if ready else None
        message = (f"已定位起点“{origin['name']}”和终点“{destination['name']}”，将先计算起点生活圈，再查询当前模式的步行参考路线。"
                   if ready else "地点有同名或相关候选，或检索清单尚不完整，请根据名称和地址确认起点与终点。")
        return {"navigation": navigation, "mapAction": action,
                "message": message + "地点来自区域快照或地图检索，入口与现实通行尚未核实。"}

    async def prepare(self, owner, scope, origin_query, destination_query):
        if self.closed:
            raise ToolError("NAVIGATION_UNAVAILABLE", "导航助手正在关闭，请稍后重试。")
        scope = self._scope(scope)
        if not isinstance(owner, str) or not owner or len(owner) > 100:
            raise ToolError("NAVIGATION_INVALID_OWNER", "对话已失效，请开启新对话。")
        queries = (origin_query, destination_query)
        if any(not isinstance(query, str) or not query.strip() or len(query) > 160 for query in queries):
            raise ToolError("NAVIGATION_INVALID_QUERY", "请分别提供不超过160字符的起点和终点名称或地址。")
        region, description, revision = await self._load(scope)
        plan = NavigationPlan(owner, scope, revision, origin_query.strip(), destination_query.strip())
        identity = self._reserve(plan)
        try:
            plan.origins, origin_partial = await self._find(region, description, scope, plan.origin_query)
            plan.destinations, destination_partial = await self._find(region, description, scope, plan.destination_query)
            if len(plan.origins) == 1 and not origin_partial:
                plan.origin_id = plan.origins[0]["id"]
            if len(plan.destinations) == 1 and not destination_partial:
                plan.destination_id = plan.destinations[0]["id"]
            await self._current(plan)
            return self._result(identity, plan)
        except BaseException:
            self.plans.pop(identity, None)
            raise
        finally:
            self._release(identity, plan)

    async def select(self, owner, plan_id, scope, origin_id, destination_id):
        plan = self._get(owner, plan_id, scope)
        plan.busy = True
        try:
            await self._current(plan)
            if (not isinstance(origin_id, str) or not isinstance(destination_id, str)
                    or not any(place["id"] == origin_id for place in plan.origins)
                    or not any(place["id"] == destination_id for place in plan.destinations)):
                raise ToolError("NAVIGATION_INVALID_SELECTION", "请选择这份导航计划中的起点和终点候选，不能使用外部坐标或地点。")
            if origin_id == destination_id:
                raise ToolError("NAVIGATION_SAME_PLACE", "起点和终点指向同一地点，请确认目的地。")
            if plan.frozen and (plan.origin_id != origin_id or plan.destination_id != destination_id):
                raise ToolError("NAVIGATION_SELECTION_FROZEN", "这份导航计划的起终点已确认；如需更换，请重新说明路线以创建新计划。")
            if plan.origin_id != origin_id or plan.destination_id != destination_id:
                plan.cached_key = plan.cached_action = None
            plan.origin_id, plan.destination_id = origin_id, destination_id
            return self._result(plan_id, plan)
        finally:
            self._release(plan_id, plan)

    @staticmethod
    async def _check_analysis_origin(plan, context, report, region, poi_routes):
        if not isinstance(report, dict):
            raise ToolError("NAVIGATION_ANALYSIS_INVALID", "当前分析没有可用结果，请重新计算。")
        origin = next(place for place in plan.origins if place["id"] == plan.origin_id)
        if plan.scope["mode"] == "real":
            center = report.get("analysisCenter", {})
            if (not isinstance(center, dict) or center.get("coordType") != origin["coordType"]
                    or not _geographic([center.get("lng"), center.get("lat")])):
                raise ToolError("NAVIGATION_ORIGIN_MISMATCH", "当前分析起点与导航计划不一致，请重新计算导航起点。")
            actual = list(_local_point(_center(center), {"lng": origin["lng"], "lat": origin["lat"]}))
        else:
            saved = poi_routes.contexts.get(context["analysisId"])
            if saved is None:
                raise ToolError("ROUTE_CONTEXT_EXPIRED", "当前分析的路线信息已过期，请重新计算。")
            payload, metadata, _ = saved
            revision = metadata.get("networkRevision")
            if (metadata.get("networkSource") != "synthetic"
                    or metadata.get("coordType") != origin["coordType"]
                    or (revision is not None and revision != plan.revision[0])):
                raise ToolError("NAVIGATION_REGION_CHANGED", "分析使用的路网已变化，请重新计算导航起点。")
            if revision is None:
                # Only legacy single-file analyses used a whole-graph hash.
                # Native chunk analyses must carry their catalog revision.
                if region.is_chunked:
                    raise ToolError("NAVIGATION_REGION_CHANGED", "分块路网分析缺少版本信息，请重新计算导航起点。")
                matches = await _owned_read(
                    lambda: graph_revision(payload) == graph_revision(region.graph()))
                if not matches:
                    raise ToolError("NAVIGATION_REGION_CHANGED", "分析使用的路网已变化，请重新计算导航起点。")
            key = "originWgs84" if origin["coordType"] == "wgs84ll" else "originBd09"
            expected = _local_point(_center(origin), metadata[key])
            center = payload.get("originMeters", {})
            point = [center.get("xMeters"), center.get("yMeters")]
            actual = [point[0] - expected[0], point[1] - expected[1]] if _valid_xy(point) else None
        if not _valid_xy(actual) or math.hypot(*actual) > ORIGIN_TOLERANCE_METERS:
            raise ToolError("NAVIGATION_ORIGIN_MISMATCH", "当前分析起点与导航计划不一致，请重新计算导航起点。")

    async def route(self, owner, plan_id, context, report, poi_routes):
        plan = self._get(owner, plan_id, context)
        plan.busy = True
        try:
            if (not plan.origin_id or not plan.destination_id or not isinstance(context.get("analysisId"), str)
                    or not context["analysisId"] or type(context.get("resultRevision")) is not int
                    or context["resultRevision"] < 0 or not isinstance(report, dict)):
                raise ToolError("NAVIGATION_NOT_READY", "请先确认起点和终点，再完成对应生活圈分析。")
            region, _ = await self._current(plan)
            metadata = report.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            region_id = report.get("regionId") or metadata.get("regionId")
            if region_id != plan.scope["regionId"]:
                raise ToolError("NAVIGATION_SCOPE_CHANGED", "分析所属区域与导航计划不一致。")
            package_version = report.get("packageVersionId") or metadata.get("packageVersionId")
            if package_version is not None and package_version != plan.revision[1]:
                raise ToolError("NAVIGATION_REGION_CHANGED", "分析与导航计划使用的区域版本不同，请重新选择区域并规划导航。")
            actual_mode = ("real" if report.get("sourceMode") == "baidu-sampled" else
                           "synthetic" if metadata.get("networkSource") == "synthetic" else None)
            if actual_mode != plan.scope["mode"]:
                raise ToolError("NAVIGATION_SCOPE_CHANGED", "分析计算模式与导航计划不一致。")
            await self._check_analysis_origin(plan, context, report, region, poi_routes)
            key = (context["analysisId"], context["resultRevision"], plan.origin_id, plan.destination_id)
            if key == plan.cached_key and plan.cached_action is not None:
                return deepcopy(plan.cached_action)
            origin = next(place for place in plan.origins if place["id"] == plan.origin_id)
            destination = next(place for place in plan.destinations if place["id"] == plan.destination_id)
            if plan.scope["mode"] == "synthetic":
                route = await poi_routes.route_destination(context["analysisId"], destination)
                if context["analysisId"] not in poi_routes.contexts:
                    raise ToolError("ROUTE_CONTEXT_EXPIRED", "当前分析的路线信息已过期，请重新计算。")
            else:
                client = BaiduClient(cache_enabled=True)
                try:
                    before = dict(client.cache_stats)
                    raw = await client.walking_route((origin["lng"], origin["lat"]),
                                                     (destination["lng"], destination["lat"]),
                                                     destination_uid=destination["id"])
                    stats = {name: value - before.get(name, 0) for name, value in client.cache_stats.items()}
                    route = sampled_route_result(context["analysisId"], destination["id"],
                                                  [origin["lng"], origin["lat"]], raw,
                                                  report.get("thresholdSeconds", 900),
                                                  "shared_cache" if stats.get("cacheHits", 0) else "api", stats)
                finally:
                    await client.aclose()
            if (not isinstance(route, dict) or route.get("status") != "ready"
                    or route.get("analysisId") != context["analysisId"] or route.get("poiId") != destination["id"]
                    or any(isinstance(route.get(name), bool) or not isinstance(route.get(name), (int, float))
                           or not math.isfinite(route[name]) or route[name] < 0
                           for name in ("lengthMeters", "travelTimeSeconds"))):
                raise ToolError("NAVIGATION_ROUTE_UNAVAILABLE", "当前路网未返回可用路线；这不代表现实中一定无法到达。")
            await self._current(plan)
            action = {"type": "show_journey_route", "planId": plan_id, "context": dict(context),
                      "origin": deepcopy(origin), "destination": deepcopy(destination), "route": route}
            plan.cached_key, plan.cached_action = key, deepcopy(action)
            return action
        except ToolError:
            raise
        except EngineBusy as exc:
            raise ToolError("ENGINE_BUSY", "路线计算资源繁忙，请稍后重试。") from exc
        except RouteUnavailable as exc:
            raise ToolError(exc.code, "路线信息已过期或坐标不可用，请重新定位并计算。") from exc
        except (httpx.HTTPError, BaiduApiError, EngineError, sqlite3.Error, OSError,
                ValueError, KeyError, TypeError, TimeoutError) as exc:
            raise ToolError("NAVIGATION_ROUTE_UNAVAILABLE", "本次路线查询未完成，请稍后重试；未生成估算回答。") from exc
        finally:
            self._release(plan_id, plan)

    async def close(self):
        self.closed = True
        self.plans.clear()
