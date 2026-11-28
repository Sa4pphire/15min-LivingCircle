"""Straight-line coverage for the same POIs shown on the region map.

All output is BD-09. Distances are straight-line metres, not walking times.
An incomplete query can only produce an explicitly requested estimate.
"""
import asyncio
from functools import partial
import math

from shapely.geometry import Point, mapping, shape
from shapely.ops import transform

from .blind_zone_coverage import build_blind_zone_coverage, local_geometry_to_bd09
from .local_alignment import grid_frame_from_asset
from .poi_categories import CATEGORIES, DEFAULT_SERVICE_RADIUS_METERS, coverage_category_completeness
from .poi_search import search_tiles
from .region_access import resolve_region, asset_document
from .region_pois import search_region_pois
from .sampled_geometry import METERS_PER_DEGREE
from .schemas import CenterPoint
from .settings import settings


def _package_inputs(report, fixed_context):
    """Use exactly the graph's companion or the region version named in the analysis."""
    if fixed_context is not None:
        return fixed_context.alignment_asset, fixed_context.search_pois
    meta = report.get('metadata', {})
    if meta.get('graphId'):
        raise ValueError('固定图上下文已过期，请重新计算步行范围')
    identity = meta.get('regionId') or report.get('regionId')
    version = meta.get('packageVersionId') or report.get('packageVersionId')
    identified = bool(identity or version)
    geometry_coord = report['isochrone'].get('properties', {}).get('coordType', report.get('coordinateSystem'))
    if not identified and geometry_coord != 'wgs84ll':
        return None, None
    # Older WGS reports used the default region's calibration and a geographic
    # tile search. Their missing package identity cannot select a POI snapshot.
    region = resolve_region(identity or settings.region_id, version)
    files = region.manifest['files']
    asset = None
    if 'alignment' in files:
        raw = asset_document(region, 'alignment')
        origin = region.graph_header().get('originWgs84')
        if origin is not None:
            if grid_frame_from_asset({'coordType': 'wgs84ll', 'originWgs84': origin}, raw) is None:
                raise ValueError('当前区域地图标定与路网坐标不一致')
            asset = raw
    return asset, partial(search_region_pois, region) if identified and 'pois' in files else None


def analysis_geometry_bd09(report, asset):
    raw = report['isochrone']
    geometry = raw.get('geometry', raw)
    coord = raw.get('properties', {}).get('coordType', report.get('coordinateSystem'))
    if coord == 'bd09ll':
        return geometry
    if coord != 'wgs84ll':
        raise ValueError('当前结果的坐标系不可用于服务覆盖分析')
    if asset is None:
        raise ValueError('当前区域缺少经过校验的地图坐标校准数据')
    grid = asset['alignment']
    columns, rows = grid['columns'], grid['rows']
    origin_lng, origin_lat = asset['input']['originWgs84']
    scale = METERS_PER_DEGREE * math.cos(math.radians(origin_lat))

    def convert(lng, lat, z=None):
        # Same east-south bilinear mesh as the frontend; never relabel WGS as BD.
        u = ((lng - origin_lng) * scale - grid['minLocalMeters'][0]) / grid['stepMeters']
        v = (-(lat - origin_lat) * METERS_PER_DEGREE - grid['minLocalMeters'][1]) / grid['stepMeters']
        if not (-1e-7 <= u <= columns-1+1e-7 and -1e-7 <= v <= rows-1+1e-7):
            raise ValueError('等时圈超出当前区域坐标校准范围')
        u, v = max(0, min(columns-1, u)), max(0, min(rows-1, v))
        col, row = min(columns-2, int(u)), min(rows-2, int(v))
        u, v = u-col, v-row
        a, b, c, d = [grid['pointsBd09'][i] for i in
                      (row*columns+col, row*columns+col+1, (row+1)*columns+col, (row+1)*columns+col+1)]
        return tuple((1-v)*((1-u)*a[i]+u*b[i])+v*((1-u)*c[i]+u*d[i]) for i in (0, 1))

    return mapping(transform(convert, shape(geometry)))


def _bundled_search(search, asset, bounds):
    west, south, east, north = bounds
    coord = 'bd09ll'
    if asset is not None and 'originWgs84' in asset['input']:
        # WGS-BD displacement is bilinear within a grid cell, so its extrema
        # occur at grid nodes. This conservative envelope also works where a
        # padded corner or the query midpoint lies outside the alignment grid.
        coord = 'wgs84ll'
        grid = asset['alignment']
        lon, lat = asset['input']['originWgs84']
        scale = METERS_PER_DEGREE * math.cos(math.radians(lat))
        x0, y0 = grid['minLocalMeters']
        step = grid['stepMeters']
        offsets = []
        for index, (lng_bd, lat_bd) in enumerate(grid['pointsBd09']):
            row, col = divmod(index, grid['columns'])
            offsets.append((lon + (x0 + col*step)/scale - lng_bd,
                            lat - (y0 + row*step)/METERS_PER_DEGREE - lat_bd))
        dx, dy = zip(*offsets)
        west, east = west + min(dx), east + max(dx)
        south, north = south + min(dy), north + max(dy)
    center = CenterPoint(lng=(west+east)/2, lat=(south+north)/2, coordType=coord)
    # Longitude metres per degree never exceed the latitude scale. The search
    # circle encloses the box in the graph's frame, including rounding at edges.
    radius = math.ceil(math.hypot(east - west, north - south) * METERS_PER_DEGREE / 2) + 1
    return search(center, radius, CATEGORIES)


async def collect_service_coverage(client, report, *, online=False, fixed_context=None):
    asset, search = await asyncio.to_thread(_package_inputs, report, fixed_context)
    geometry = await asyncio.to_thread(analysis_geometry_bd09, report, asset)
    area = shape(geometry)
    if area.is_empty or area.geom_type not in ('Polygon', 'MultiPolygon'):
        raise ValueError('请先生成有效的等时圈')
    west, south, east, north = area.bounds
    origin = ((west+east)/2, (south+north)/2)
    scale = METERS_PER_DEGREE * math.cos(math.radians(origin[1]))
    local_area = transform(lambda x, y, z=None: ((x-origin[0])*scale,
                           (y-origin[1])*METERS_PER_DEGREE), area)
    radius = DEFAULT_SERVICE_RADIUS_METERS
    bounds = [west-radius/scale, south-radius/METERS_PER_DEGREE,
              east+radius/scale, north+radius/METERS_PER_DEGREE]
    # Include facilities outside the isochrone that cover its edge. This is a
    # coverage inventory query; it does not expand the user's walking routes.
    bundled = await asyncio.to_thread(_bundled_search, search, asset, bounds) if search else None
    if bundled is not None:
        records, info = bundled
    else:
        records, info = await search_tiles(client, CATEGORIES,
            CenterPoint(lng=origin[0], lat=origin[1], coordType='bd09ll'), radius,
            settings, bounds=bounds, cache_only=not online)
    return await asyncio.to_thread(_coverage_layers, geometry, local_area, origin, records, info)


def _coverage_layers(geometry, local_area, origin, records, info):
    scale = METERS_PER_DEGREE * math.cos(math.radians(origin[1]))
    counts = dict.fromkeys(CATEGORIES, 0)
    facilities = []
    for item in records:
        lng, lat = item['lng'], item['lat']
        point = Point((lng-origin[0])*scale, (lat-origin[1])*METERS_PER_DEGREE)
        if local_area.distance(point) > DEFAULT_SERVICE_RADIUS_METERS:
            continue
        for key in item['categories']:
            counts[key] += 1
        facilities.append({'type': 'Feature', 'geometry': {'type': 'Point',
                           'coordinates': [lng, lat]}, 'properties': item})
    complete = coverage_category_completeness(info)
    known = all(complete.values())
    # A bundled snapshot can document a category elsewhere in the region.
    # Zero nearby places can then show a snapshot-relative gap in estimate mode.
    inventory = info.get('snapshotCategoryCounts') or {}
    available = {key: complete[key] or counts[key] > 0 or inventory.get(key, 0) > 0 for key in CATEGORIES}
    can_estimate = available != complete
    local = mapping(local_area)

    def calculate(eligible, confidence):
        layer = build_blind_zone_coverage(local, facilities, origin, category_ids=CATEGORIES,
            inventory_complete=known, category_completeness=eligible)
        for feature in layer['features']:
            feature['geometry'] = local_geometry_to_bd09(feature['geometry'], origin)
            feature['properties']['confidence'] = confidence
        return layer

    assessed = calculate(complete, 'query_complete')
    estimated = calculate(available, 'estimate') if can_estimate else assessed
    return {'coordinateSystem': 'bd09ll', 'domain': geometry,
            'assessed': assessed, 'estimated': estimated, 'complete': known,
            'canEstimate': can_estimate,
            'categoryLabels': {key: config['label'] for key, config in CATEGORIES.items()},
            'categoryCompleteness': complete,
            'coverageMetric': 'straight_line_radius', 'serviceRadiusMeters': DEFAULT_SERVICE_RADIUS_METERS,
            'inventoryVerified': False, 'positionalAccuracyMeters': None,
            'categoryCounts': counts,
            'metadata': info}
