"""Storage-neutral access to published region assets and viewport POIs."""
from copy import deepcopy
import hashlib
import json
import math

from .local_alignment import grid_frame_from_asset
from .poi_categories import CATEGORIES, poi_rank
from .region_package import load_region_by_id, load_region
from .settings import settings


class RegionVersionUnavailable(ValueError):
    pass


def resolve_region(identity=None, version=None):
    if settings.region_storage_backend == 'mysql':
        from .region_storage import stored_region
        return stored_region(identity or settings.region_id, version)
    region = load_region_by_id(identity) if identity else load_region(verify_chunks=False)
    if version is not None and version != region.data_version:
        raise RegionVersionUnavailable('该区域版本已不可用，请重新加载区域。')
    return region


def asset_document(region, role):
    return json.loads(region.read_asset(role))


def region_frame(region, metadata):
    if 'alignment' not in region.manifest['files']:
        return None
    return grid_frame_from_asset(metadata, asset_document(region, 'alignment'))


def revision_pair(region):
    if region.storage_version is not None:
        return region.revision, region.storage_version
    return region.revision, hashlib.sha256((region.root / 'manifest.json').read_bytes()).hexdigest()


def viewport_pois(region, bbox, *, max_rank=3, categories=(), limit=500, cursor=None):
    if len(bbox) != 4 or not all(math.isfinite(v) for v in bbox):
        raise ValueError('POI 查询范围需要四个有限坐标')
    west, south, east, north = bbox
    if west >= east or south >= north:
        raise ValueError('POI 查询范围无效')
    if not 1 <= max_rank <= 3 or not 1 <= limit <= 1000:
        raise ValueError('POI 分级或分页数量无效')
    if any(key not in CATEGORIES for key in categories):
        raise ValueError('未知 POI 分类')
    bounds = dict(minX=west, minY=south, maxX=east, maxY=north)
    if region.storage_backend == 'mysql':
        return region.query_pois(bounds, max_rank=max_rank, categories=categories or None,
                                 limit=limit, cursor=cursor)
    # The file adapter remains useful to the editor; SQL performs indexed reads.
    from .region_pois import read_region_pois
    document = read_region_pois(region)
    records = []
    for item in (document or {}).get('items', []):
        x, y = item['localPointMeters']
        if (west <= x <= east and south <= y <= north and poi_rank(item) <= max_rank
                and (not categories or set(categories).intersection(item['categories']))):
            records.append({**deepcopy(item), 'rank': poi_rank(item)})
    records.sort(key=lambda item: (item['rank'], item['uid']))
    try:
        offset = int(cursor) if cursor else 0
    except (ValueError, TypeError):
        raise ValueError('POI 分页游标无效') from None
    if offset < 0:
        raise ValueError('POI 分页游标无效')
    end = offset + limit
    more = end < len(records)
    return {'items': records[offset:end], 'packageVersionId': region.data_version,
            'nextCursor': str(end) if more else None, 'truncated': more,
            'metadata': {'inventoryVerified': False, 'accessVerified': False,
                         'dataSource': 'region_package', 'cacheBackend': 'region_pois_json'}}
