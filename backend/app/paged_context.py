"""Request preparation for SQL paging; never materializes a region graph."""
from copy import deepcopy
from dataclasses import dataclass
import math

from .network import UnsupportedAreaError, _contains_point, _local_point, build_engine_payload
from .routing_ref import RoutingRegionRef
from .settings import settings


@dataclass(frozen=True)
class PagedRegionContext:
    snapshot: object
    routing_ref: RoutingRegionRef

    @property
    def header(self):
        return self.snapshot.metadata['header']

    @property
    def source_metadata(self):
        return self.snapshot.source_metadata

    @property
    def region_id(self):
        return self.routing_ref.region_id

    @property
    def package_version_id(self):
        return self.routing_ref.version_id

    def get_poi(self, uid):
        return self.snapshot.get_poi(uid)

    def search_pois(self, center, radius, categories, bounds=None):
        return self.snapshot.search_pois(center, radius, categories, bounds=bounds)

    def poi_frame(self):
        return self.snapshot.poi_frame()

    def local_edges(self, point, radius):
        if (len(point) != 2 or not all(math.isfinite(v) for v in point) or
                not math.isfinite(radius) or radius < 0 or radius > 2000):
            raise ValueError('局部道路读取范围无效')
        x, y = point
        return self.snapshot.local_edges({'minX': x-radius, 'maxX': x+radius,
                                          'minY': y-radius, 'maxY': y+radius})


def load_paged_context(region_id=None, version_id=None):
    from .region_storage import stored_region
    # Preserve the release set pinned at service startup. A historical request
    # can select its explicit immutable version; it never follows "latest" later.
    snapshot = stored_region(region_id or settings.region_id, version_id)
    return PagedRegionContext(snapshot, RoutingRegionRef(*snapshot.identity))


def prepare_paged_request(context, center, origin_edge_id=None):
    header = context.header
    metadata = deepcopy(context.source_metadata)
    coord_type = metadata['coordType']
    if center.coordType != coord_type:
        raise UnsupportedAreaError(f'路网需要 {coord_type} 坐标，收到 {center.coordType}')
    if 'localExperiment' in header:
        raise UnsupportedAreaError('SQL 分页入口不接受局部实验区域')
    origin_key = 'originWgs84' if coord_type == 'wgs84ll' else 'originBd09'
    x, y = _local_point(center, metadata[origin_key])
    bounds = header['supportedCenterBoundsMeters']
    if not bounds['minX'] <= x <= bounds['maxX'] or not bounds['minY'] <= y <= bounds['maxY']:
        raise UnsupportedAreaError('该中心点不在当前区域路网内')
    synthetic = header.get('synthetic') is True
    if not synthetic and not any(_contains_point(ring, x, y)
                                 for ring in header.get('publicWalkableAreasMeters', [])):
        raise UnsupportedAreaError('中心点不在已核实的公共步行空间内')
    polygon = header.get('supportedCenterPolygonMeters')
    if (synthetic and header.get('selectionSource') != 'network-path-extent' and
            polygon and not _contains_point(polygon, x, y)):
        raise UnsupportedAreaError('中心点不在合成演示选区内')
    facilities = context.snapshot.list_facilities()
    payload = build_engine_payload({**deepcopy(header), 'nodes': [], 'edges': [],
                                    'facilities': facilities}, x, y, origin_edge_id)
    del payload['nodes'], payload['edges']
    metadata.update({'_pagedRegionContext': context, '_routingRegionRef': context.routing_ref,
                     '_regionReadContext': context, 'engineInputMode': 'sql_paged',
                     'routingModelVersion': context.routing_ref.routing_model_version,
                     'storageBackend': 'mysql', 'facilities': facilities,
                     'serviceCategories': payload['serviceCategories'],
                     'displayGridStepMeters': payload['displayGridStepMeters'],
                     'coverageBoundsMeters': bounds,
                     'displayGeometryParameters': {key: payload[key] for key in (
                         'thresholdSeconds', 'walkingSpeedMetersPerSecond',
                         'displayBufferMeters', 'displayAreaRadiusMeters',
                         'displayMinHoleAreaSquareMeters', 'displayGridStepMeters')}})
    return payload, metadata
