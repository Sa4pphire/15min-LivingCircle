"""Explicit place search and version-bound routes, independent of analyses/chat.

Baidu candidates live only in a small, expiring interaction store. They never
become region assets or a persistent POI cache. Graphs/calibration are borrowed
read-only; destination entrances belong to one route request.
"""
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
import math
from time import monotonic
from uuid import uuid4

from .baidu.navigation import BaiduNavigationClient, BaiduNavigationLimiter
from .chunk_route_graph import ChunkRouteGraph
from .engine import run_engine
from .engine_errors import EngineError
from .network import _contains_point, _facility_entrances, _local_point, _to_map_coordinate, _valid_xy
from .poi_routes import estimate_poi_access
from .region_pois import poi_facility_id
from .schemas import CenterPoint
from .settings import settings
from .route_components import fixed_component_labels
from .simulation_snap import project, select_simulation_projection
from .spatial_context import load_spatial_analysis_context


CANDIDATE_TTL_SECONDS = 600
CANDIDATE_CAPACITY = 1000
SEARCH_TIMEOUT_SECONDS = 25
NAVIGATION_WALK_SPEED = 1.3


class NavigationError(ValueError):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.status = code, status


async def owned_read(function, *args):
    """Do not release admission while cancelled to_thread work is still alive."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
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


def _inside(point, bounds):
    return (_valid_xy(point) and bounds['minX'] <= point[0] <= bounds['maxX']
            and bounds['minY'] <= point[1] <= bounds['maxY'])


@dataclass(frozen=True)
class NavigationRegion:
    identity: str
    version: str
    revision: str
    header: dict
    metadata: dict
    bounds: dict
    context: object
    fixed: bool = False

    @property
    def coord_type(self):
        return self.metadata['coordType']

    @property
    def origin(self):
        return self.metadata['originWgs84' if self.coord_type == 'wgs84ll' else 'originBd09']

    def project(self, point):
        if not isinstance(point, dict):
            return None
        geographic = [point.get('lng'), point.get('lat')]
        if (not _valid_xy(geographic) or not -180 <= geographic[0] <= 180
                or not -85 < geographic[1] < 85):
            return None
        if point.get('coordType') == self.coord_type:
            return list(_local_point(CenterPoint(**point), self.origin))
        if point.get('coordType') == 'bd09ll':
            frame = self.context.poi_frame()
            return frame[0](geographic) if frame else None
        return None

    def bound_facility(self, uid, source='baidu'):
        facilities = (self.context._defaults.get('facilities', []) if self.fixed
                      else self.header.get('facilities', []))
        facility_id = poi_facility_id(uid, source)
        return next((value for value in facilities if value.get('id') == facility_id), None)

    def contains(self, point):
        if not _inside(point, self.bounds):
            return False
        polygon = self.header.get('supportedCenterPolygonMeters')
        # Match the region's authored selection boundary. Graph-extent packages
        # explicitly replace that old selection with their road-derived extent.
        if self.header.get('selectionSource') != 'network-path-extent' and polygon:
            return _contains_point(polygon, *point)
        return True


def candidate_coverage(region, item):
    bound = region.bound_facility(item.get('uid', ''), item.get('source', 'baidu'))
    if bound and any(region.contains(entrance['streetAccessPointMeters'])
                     for entrance in _facility_entrances(bound)):
        return 'inside', '当前区域已有绑定入口'
    point = item.get('navigationPoint') or item.get('displayPoint')
    if point is None:
        return 'unavailable', '地点位置待详情补全'
    local = region.project(point)
    if local is None:
        return 'unavailable', '地点不在当前坐标校准覆盖范围内'
    if not region.contains(local):
        return 'outside', '超出当前路网覆盖范围'
    return 'inside', ''


def _projection_info(original, position):
    return {'originalPointMeters': list(original),
            'projectedPointMeters': position.point if position else None,
            'edgeId': position.edge_id if position else None,
            'distanceMeters': math.dist(original, position.point) if position else None}


def _simulation_endpoints(region, reader, start, end, facility, origin_edge_id):
    limit = settings.navigation_max_access_meters
    bound = facility['entrances'] if facility else None
    if reader is None:
        starts = ends = region.context._network['edges']
        def components(edges):
            return fixed_component_labels(region.context, edges)
    else:
        starts = reader.nearby_edges(start, limit)
        components = reader.component_labels
        if bound:
            ends = reader.entrance_edges(bound)
        else:
            ends = reader.nearby_edges(end, limit)
    pair = select_simulation_projection(start, end, starts, ends, limit, components,
                                        origin_edge_id=origin_edge_id, entrances=bound)
    projection = {'limitMeters': limit, 'adjusted': pair.adjusted,
                  'origin': _projection_info(start, pair.origin),
                  'destination': _projection_info(end, pair.destination)}
    if bound and pair.destination:
        by_id = {e['id']: e for e in ends}
        by_entrance = {}
        for entry in bound:
            road_point = entry['streetAccessPointMeters']
            anchor = project(road_point, by_id[entry['accessEdgeId']])
            end_point = (entry.get('accessPathMeters') or [road_point])[-1]
            by_entrance[entry['id']] = _projection_info(end_point, anchor)
        projection['destination'] = by_entrance[pair.destination.entrance['id']]
        facility['_endpointProjections'] = by_entrance
    return pair, projection


def prepare_route(region, item, origin, origin_edge_id):
    """Resolve the endpoints and prepare a route on their pinned graph version."""
    start = region.project(origin)
    if not region.contains(start):
        raise NavigationError('NAVIGATION_ORIGIN_OUTSIDE', '起点无法投影到当前路网，请在地图范围内重新选择。')
    if region.header.get('synthetic') is not True:
        areas = region.header.get('publicWalkableAreasMeters', [])
        if not any(_contains_point(ring, *start) for ring in areas):
            raise NavigationError('NAVIGATION_ORIGIN_UNMAPPED', '起点不在已建模的公共步行空间内。')
    # Reuse only an explicit UID binding, never a name-based facility match.
    source = item.get('source', 'baidu')
    bound = region.bound_facility(item['uid'], source)
    facility = ({**deepcopy(bound), 'entrances': deepcopy(_facility_entrances(bound))}
                if bound else None)
    target = item.get('navigationPoint') or item.get('displayPoint')
    local = region.project(target)
    if facility:
        facility['entrances'] = [entrance for entrance in facility['entrances']
                                if region.contains(entrance['streetAccessPointMeters'])]
        if not facility['entrances']:
            raise NavigationError('NAVIGATION_DESTINATION_OUTSIDE', '绑定入口超出当前区域的导航范围。')
        if not region.contains(local):
            local = list(facility['entrances'][0]['streetAccessPointMeters'])
    elif local is None:
        raise NavigationError('NAVIGATION_COORDINATES_UNAVAILABLE', '目的地位置无法通过当前区域的坐标校准。')
    elif not region.contains(local):
        raise NavigationError('NAVIGATION_DESTINATION_OUTSIDE', '目的地超出当前路网覆盖范围，尚不能计算路线。')

    reader = None if region.fixed else ChunkRouteGraph(region.context.store)
    pair = None
    if region.header.get('synthetic') is True:
        pair, projection = _simulation_endpoints(region, reader, start, local, facility, origin_edge_id)
        if pair.status == 'ready':
            if facility is None:
                facility = {'id': f"estimated-poi:{item['uid']}"}
            facility['entrances'] = pair.entrances
    elif facility is None:
        # A permitted connector and any sidewalk it could cross lie inside
        # this destination-centred box, including roads spanning several cells.
        nearby = (reader.nearby_edges(local, settings.navigation_max_access_meters)
                  if reader is not None else region.context._network['edges'])
        facility, _ = estimate_poi_access(item['uid'], local, nearby)
        if facility:
            facility['entrances'] = [entrance for entrance in facility['entrances']
                if sum(math.dist(a, b) for a, b in zip(entrance.get('accessPathMeters', []),
                         entrance.get('accessPathMeters', [])[1:])) <= settings.navigation_max_access_meters]
            if not facility['entrances']:
                facility = None
    details = {'id': item['id'], 'name': item['name'], 'address': item['address'],
               'displayPoint': item.get('displayPoint'), 'navigationPoint': item.get('navigationPoint'),
               'displayLocalPointMeters': region.project(item.get('displayPoint')),
               'localPointMeters': local,
               'accessReference': ('bound_entrance' if bound else
                                   source + '_navigation_point' if item.get('navigationPoint') else 'poi_location')}
    base = {'schemaVersion': 1, 'regionId': region.identity, 'regionVersion': region.version,
            'candidateId': item['id'], 'coordType': region.coord_type,
            'destination': details, 'accessVerified': bool(bound and bound.get('accessVerified') is True),
            'destinationAccessMode': 'bound_entrance' if bound else 'estimated_straight_line',
            'destinationAccessDistanceMeters': 0, 'geometry': None, 'segments': [],
            'warnings': []}
    if pair is not None:
        base['projection'] = projection
        if pair.status != 'ready':
            limit = projection['limitMeters']
            messages = {'unmapped_origin': f'起点在 {limit:g} 米内没有可用的步行道投影。',
                        'unmapped_destination': f'终点在 {limit:g} 米内没有可用的步行道投影。',
                        'unreachable': '两端已找到步行道，但附近候选道路之间没有连通的模拟路线。'}
            if origin_edge_id and pair.origin is None:
                messages['unmapped_origin'] = f'选定的起点步道不在 {limit:g} 米接入范围内，请重新选择起点。'
            elif pair.origin is None and pair.destination is None:
                messages['unmapped_origin'] = f'起点和终点在各自 {limit:g} 米范围内都没有可用的步行道投影。'
            status = 'unreachable' if pair.status == 'unreachable' else 'unmapped'
            return None, {**base, 'status': status, 'algorithm': None, 'message': messages[pair.status]}, None
        start, origin_edge_id = pair.origin.point, pair.origin.edge_id
    if facility is None:
        return None, {**base, 'status': 'unmapped', 'algorithm': None,
                      'message': f'目的地附近没有可用接入，或接入距离超过 {settings.navigation_max_access_meters:g} 米。'}, None
    # Navigation has no 15-minute budget or analysis/display/category fields.
    payload = {'schemaVersion': 2, 'requestType': 'route',
               'originMeters': {'xMeters': start[0], 'yMeters': start[1]},
               'maxOriginSnapMeters': settings.navigation_max_access_meters,
               'allowOffNetworkOrigin': region.header.get('synthetic') is True,
               'walkingSpeedMetersPerSecond': NAVIGATION_WALK_SPEED, 'crossingWaitSeconds': 20,
               'destination': {'id': facility['id'], 'entrances': facility['entrances']}}
    if origin_edge_id is not None:
        payload['originEdgeId'] = origin_edge_id
    graph = reader.route_graph(payload) if reader is not None else region.context._network
    return {**payload, 'nodes': graph['nodes'], 'edges': graph['edges']}, base, facility


def route_result(result, region, base, facility):
    route = result.get('route')
    if (result.get('resultType') != 'route' or not isinstance(route, dict)
            or route.get('facilityId') != facility['id'] or route.get('algorithm') != 'astar'
            or type(route.get('connected')) is not bool):
        raise EngineError('C++ 引擎尚未提供独立 A* 路线协议，请更新引擎。', code='ENGINE_PROTOCOL_ERROR')
    base = {**base, 'algorithm': 'astar',
            'warnings': list(result.get('diagnostics', {}).get('warnings', []))}
    if not route['connected']:
        return {**base, 'status': 'unreachable', 'message': '起点与目的地的接入道路在当前区域步行路网中不连通。'}

    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0

    def path(value):
        if not isinstance(value, list) or len(value) < 2 or not all(_valid_xy(point) for point in value):
            raise EngineError('C++ 路线坐标无效。', code='ENGINE_PROTOCOL_ERROR')
        return [_to_map_coordinate(point, region.origin) for point in value]

    for key in ('travelTimeSeconds', 'lengthMeters', 'crossingWaitSeconds'):
        if not number(route.get(key)):
            raise EngineError('C++ 路线费用无效。', code='ENGINE_PROTOCOL_ERROR')
    selected = next((entrance for entrance in facility['entrances']
                     if entrance['id'] == route.get('entranceId')), None)
    if selected is None or not isinstance(route.get('segments'), list):
        raise EngineError('C++ 路线入口或路段无效。', code='ENGINE_PROTOCOL_ERROR')
    coordinates = path(route.get('pathMeters'))
    segments = []
    extra_distance = extra_seconds = 0.0
    if 'projection' in base:
        projection = dict(base['projection'])
        if '_endpointProjections' in facility:
            projection['destination'] = facility['_endpointProjections'][selected['id']]
        base = {**base, 'projection': projection}
        origin = projection['origin']
        if origin['distanceMeters'] > 1e-8:
            extra_distance = origin['distanceMeters']
            extra_seconds = extra_distance / NAVIGATION_WALK_SPEED
            access = path([origin['originalPointMeters'], origin['projectedPointMeters']])
            coordinates = [access[0], *coordinates]
            segments.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': access},
                             'properties': {'id': 0, 'edgeId': '', 'kind': 'origin_access',
                                            'travelTimeSeconds': extra_seconds}})
            base['warnings'] = [*base['warnings'], 'UNVERIFIED_STRAIGHT_LINE_ORIGIN_ACCESS']
    for segment in route['segments']:
        if not isinstance(segment, dict) or not number(segment.get('travelTimeSeconds')):
            raise EngineError('C++ 路段费用无效。', code='ENGINE_PROTOCOL_ERROR')
        segments.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': path(segment.get('pathMeters'))},
                         'properties': {'id': len(segments), 'edgeId': segment.get('edgeId'), 'kind': segment.get('kind'),
                                        'travelTimeSeconds': segment['travelTimeSeconds']}})
    access_path = selected.get('accessPathMeters', [])
    estimated = base['destinationAccessMode'] == 'estimated_straight_line'
    return {**base, 'status': 'ready', 'geometry': {'type': 'LineString', 'coordinates': coordinates},
            'segments': segments, 'travelTimeSeconds': route['travelTimeSeconds'] + extra_seconds,
            'lengthMeters': route['lengthMeters'] + extra_distance,
            'crossingWaitSeconds': route['crossingWaitSeconds'], 'entranceId': route['entranceId'],
            'destinationCoordinates': coordinates[-1],
            'destination': {**base['destination'], 'accessPointMeters': selected['streetAccessPointMeters']},
            'destinationAccessDistanceMeters': sum(math.dist(a, b) for a, b in zip(access_path, access_path[1:])),
            'message': ('末段为估算接入，已计入耗时；尚未核实围墙、水域和通行权限。' if estimated else
                        '路线通往区域包绑定入口，请结合实际通行条件使用。'),
            'warnings': [*base['warnings'], *(['UNVERIFIED_STRAIGHT_LINE_POI_ACCESS'] if estimated else [])]}


class NavigationService:
    def __init__(self, *, fixed_selector=None, client_factory=BaiduNavigationClient):
        self.fixed_selector = fixed_selector
        self.client_factory = client_factory
        self.limiter = BaiduNavigationLimiter()
        self.candidates = OrderedDict()
        self.gate = asyncio.Semaphore(2)
        self.active = set()
        self.closed = False

    @asynccontextmanager
    async def admission(self):
        if self.closed or self.gate.locked():
            raise NavigationError('NAVIGATION_BUSY', '搜索或导航服务繁忙，请稍后重试。', 503)
        await self.gate.acquire()
        task = asyncio.current_task()
        self.active.add(task)
        try:
            yield
        finally:
            self.active.discard(task)
            self.gate.release()

    async def close(self):
        self.closed = True
        tasks = list(self.active)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.candidates.clear()

    def _region(self, identity, version=None):
        fixed = self.fixed_selector(identity, version) if self.fixed_selector else None
        if fixed is not None:
            metadata, graph = fixed._metadata, fixed._network
            pinned = metadata.get('packageVersionId')
            if pinned:
                return NavigationRegion(identity, pinned, metadata['networkRevision'], graph, metadata,
                                        graph['supportedCenterBoundsMeters'], fixed, True)
        context = load_spatial_analysis_context(identity, None, version)
        return NavigationRegion(identity, context.package_version_id, context.store.revision,
                                context.store.header, context.source_metadata, context.store.bounds_meters, context)

    def _prune(self):
        now = monotonic()
        for identity, record in list(self.candidates.items()):
            if now - record['created'] >= CANDIDATE_TTL_SECONDS:
                del self.candidates[identity]
        while len(self.candidates) > CANDIDATE_CAPACITY:
            self.candidates.popitem(last=False)

    async def search(self, query, region_id, version=None):
        async with self.admission():
            region = await owned_read(self._region, region_id, version)
            client = self.client_factory(limiter=self.limiter)
            try:
                async with asyncio.timeout(SEARCH_TIMEOUT_SECONDS):
                    page = await client.search_places(query, settings.navigation_search_region)
            finally:
                await client.aclose()
            coverages = await owned_read(lambda: [candidate_coverage(region, item) for item in page['items']])
            self._prune()
            candidates = []
            for item, (coverage, reason) in zip(page['items'], coverages):
                identity = uuid4().hex
                concrete = item.get('kind') == 'poi' and bool(item.get('uid'))
                # A large POI's display center can lie outside while its entrance
                # is inside. Missing navigation hints may be resolved on selection;
                # only prepare_route makes the final coverage/access decision.
                eligible = concrete and (coverage == 'inside' or item.get('navigationPoint') is None)
                if eligible and coverage != 'inside':
                    reason = '地点位置尚不能接入当前路网，可查询详情核对入口'
                public = {'id': identity, 'provider': 'baidu', 'name': item['name'], 'address': item['address'],
                          'kind': item['kind'], 'displayPoint': item.get('displayPoint'),
                          'navigationPoint': item.get('navigationPoint'), 'coverage': coverage,
                          'routeEligible': eligible, 'reason': reason}
                candidates.append(public)
                if concrete:
                    self.candidates[identity] = {'created': monotonic(), 'regionId': region_id,
                        'version': region.version, 'revision': region.revision,
                        'item': {**item, 'id': identity}, 'detailChecked': bool(item.get('navigationPoint'))}
            self._prune()
            return {'regionId': region_id, 'regionVersion': region.version, 'query': query,
                    'candidates': candidates, 'hasMore': page.get('truncated', False)}

    async def route(self, request):
        async with self.admission():
            self._prune()
            record = self.candidates.get(request.candidateId)
            if record is None:
                raise NavigationError('NAVIGATION_CANDIDATE_EXPIRED', '候选地点已过期，请重新搜索。', 410)
            if record['regionId'] != request.regionId or record['version'] != request.regionVersion:
                raise NavigationError('NAVIGATION_REGION_CHANGED', '候选地点与当前区域版本不一致，请重新搜索。', 409)
            region = await owned_read(self._region, request.regionId, request.regionVersion)
            if region.revision != record['revision']:
                raise NavigationError('NAVIGATION_REGION_CHANGED', '路网已更新，请重新搜索目的地。', 409)
            item = deepcopy(record['item'])
            if not record['detailChecked'] and await owned_read(region.bound_facility, item['uid']) is None:
                client = self.client_factory(limiter=self.limiter)
                try:
                    async with asyncio.timeout(SEARCH_TIMEOUT_SECONDS):
                        detail = await client.place_detail(item['uid'])
                finally:
                    await client.aclose()
                if detail is None:
                    self.candidates.pop(request.candidateId, None)
                    raise NavigationError('NAVIGATION_PLACE_EXPIRED', '该地点已无法查询，请重新搜索目的地。', 410)
                item = {**item, **{key: value for key, value in detail.items() if value is not None},
                        'id': request.candidateId}
                record.update(item=item, detailChecked=True)
            return await self._compute_route(region, item, request)

    async def route_to_poi(self, request):
        async with self.admission():
            region = await owned_read(self._region, request.regionId, request.regionVersion)
            record = await owned_read(region.context.get_poi, request.poiUid)
            if record is not None:
                navigation_point = record.get('navigationPoint')
                item = {'id': request.poiUid, 'uid': record['uid'],
                        'source': record.get('source', 'baidu'),
                        'name': record['name'], 'address': record['address'],
                        'displayPoint': {'lng': record['lng'], 'lat': record['lat'], 'coordType': 'bd09ll'},
                        'navigationPoint': {'lng': navigation_point[0], 'lat': navigation_point[1],
                                            'coordType': 'bd09ll'} if navigation_point is not None else None}
            else:
                # Analysis may expose a live POI absent from the pinned snapshot.
                # Resolve its exact UID without trusting destination coordinates from the browser.
                client = self.client_factory(limiter=self.limiter)
                try:
                    async with asyncio.timeout(SEARCH_TIMEOUT_SECONDS):
                        detail = await client.place_detail(request.poiUid)
                finally:
                    await client.aclose()
                if detail is None:
                    raise NavigationError('NAVIGATION_POI_UNAVAILABLE', '该地图地点已无法查询，请选择其他地点。', 404)
                item = {**detail, 'id': request.poiUid}
            return await self._compute_route(region, item, request)

    async def _compute_route(self, region, item, request):
        payload, base, facility = await owned_read(prepare_route, region, item,
                                                   request.origin.model_dump(), request.originEdgeId)
        if payload is None:
            return base
        graph_id = region.metadata.get('graphId') if region.fixed else None
        result = await run_engine(payload, **({'graph_id': graph_id} if graph_id else {}))
        return route_result(result, region, base, facility)
