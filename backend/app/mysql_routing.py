"""Small, version-pinned SQL handles for request preparation and POI access.

The C++ GraphView reads topology. Python only reads bounded local geometry,
individual facilities, calibration and POI records. No legacy chunk catalog is
opened here. Payload bounds are enforced by SQL before the driver receives them.
"""
from copy import deepcopy
import base64
import json
import math

from .mysql_regions import RegionStoreError, _digest, _identity, _json
from .routing_read_model import CELL_METERS, MAX_PAGE_BYTES, MAX_PAGE_RECORDS, MAX_METADATA_BYTES, ROUTING_MODEL_VERSION, encode
from .mysql_read_models import MODEL_VERSION, CATEGORY_ORDER, category_mask
from .region_pois import METERS_PER_DEGREE, search_poi_snapshot


def _checked(row, *, limit, size='payload_bytes', payload='payload', checksum='sha256'):
    if row is None:
        raise RegionStoreError('已发布路由记录缺失')
    declared = row[size]
    if type(declared) is not int or not 0 < declared <= limit or row[payload] is None:
        raise RegionStoreError('路由读取超过字节预算或记录大小无效')
    raw = bytes(row[payload])
    if len(raw) != declared or _digest(raw) != row[checksum]:
        raise RegionStoreError('已发布路由记录大小或校验和不一致')
    try:
        return _json(raw)
    except (ValueError, UnicodeError, TypeError):
        raise RegionStoreError('已发布路由记录不是有效 JSON') from None


def _bounds(value):
    keys = ('minX', 'maxX', 'minY', 'maxY')
    if (not isinstance(value, dict) or any(type(value.get(k)) not in (int, float) or
            not math.isfinite(value[k]) for k in keys) or value['minX'] > value['maxX'] or
            value['minY'] > value['maxY']):
        raise ValueError('局部路由查询范围无效')
    return value


def open_routing_snapshot(repository, region_id, version_id=None):
    _identity(region_id, version_id)
    with repository._connection() as connection, connection.cursor() as cursor:
        if version_id is None:
            cursor.execute('SELECT current_version_id FROM regions WHERE region_id=%s', (region_id,))
            row = cursor.fetchone()
            if row is None or row['current_version_id'] is None:
                raise FileNotFoundError('区域尚无已发布版本')
            version_id = row['current_version_id']
        _identity(region_id, version_id)
        cursor.execute('SELECT ready,OCTET_LENGTH(metadata_bytes) AS payload_bytes,'
                       'metadata_sha256 AS sha256,CASE WHEN OCTET_LENGTH(metadata_bytes)<=%s '
                       'THEN metadata_bytes END AS payload FROM region_routing_models '
                       'WHERE region_id=%s AND version_id=%s AND model_version=%s',
                       (MAX_METADATA_BYTES, region_id, version_id, ROUTING_MODEL_VERSION))
        row = cursor.fetchone()
    if row is None or not row['ready']:
        raise RegionStoreError('该版本的 SQL 路由模型未就绪，请先执行 routing-backfill')
    metadata = _checked(row, limit=MAX_METADATA_BYTES)
    if (not isinstance(metadata, dict) or metadata.get('formatVersion') != 1 or
            metadata.get('modelVersion') != ROUTING_MODEL_VERSION or
            metadata.get('regionId') != region_id or metadata.get('packageVersionId') != version_id or
            metadata.get('maxPageBytes') != MAX_PAGE_BYTES or metadata.get('cellMeters') != CELL_METERS or
            not isinstance(metadata.get('header'), dict) or not isinstance(metadata.get('manifest'), dict) or
            any(type(metadata.get(key)) is not int or metadata[key] < minimum for key, minimum in
                (('nodeCount', 1), ('edgeCount', 1), ('facilityCount', 0), ('poiCount', 0),
                 ('topologyPageCount', 1), ('geometryPageCount', 1), ('spatialPageCount', 1)))):
        raise RegionStoreError('SQL 路由模型头无效或版本不一致')
    _bounds(metadata['boundsMeters'])
    _bounds(metadata['spatialBoundsMeters'])
    _bounds(metadata['header']['supportedCenterBoundsMeters'])
    return MySQLRoutingSnapshot(repository, region_id, version_id, metadata)


class MySQLRoutingSnapshot:
    storage_backend = 'mysql'

    def __init__(self, repository, region_id, version_id, metadata):
        self.repository = repository
        self.version_id = version_id
        self.identity = (region_id, version_id, ROUTING_MODEL_VERSION)
        self.metadata = metadata
        self.header = metadata['header']
        self.manifest = metadata['manifest']
        self.storage_version = version_id
        self._frame_loaded, self._frame = False, None

    @property
    def revision(self):
        return self.metadata['sourceGraphRevision']

    @property
    def is_chunked(self):
        return self.manifest['packageSchemaVersion'] == 2

    @property
    def graph_asset_key(self):
        return 'graphCatalog' if self.is_chunked else 'network'

    @property
    def source_label(self):
        return self.manifest['files'][self.graph_asset_key]

    def graph_header(self):
        return deepcopy(self.header)

    def graph_description(self):
        return {'header': self.graph_header(), 'boundsMeters': deepcopy(self.metadata['boundsMeters']),
                'nodeCount': self.metadata['nodeCount'], 'edgeCount': self.metadata['edgeCount'],
                'revision': self.revision}

    def graph(self):
        raise RegionStoreError('SQL 分页模式不提供整图读取，请使用独立文件编辑实例')

    def public_metadata(self, *, asset_base=None):
        h, m = self.header, self.metadata
        key = 'originWgs84' if h.get('synthetic') is True and 'originWgs84' in h else 'originBd09'
        base = f'/api/v1/regions/{self.identity[0]}/versions/{self.version_id}'
        return {'id': self.identity[0], 'name': self.manifest['name'], 'storageBackend': 'mysql',
                'packageVersionId': self.version_id, 'packageSchemaVersion': self.manifest['packageSchemaVersion'],
                'graphStorage': 'sql_pages', 'editable': False, 'readModelVersion': MODEL_VERSION,
                'routingModelVersion': ROUTING_MODEL_VERSION, 'source': deepcopy(self.manifest.get('source', {})),
                'version': self.manifest['version'], 'revision': self.revision,
                'synthetic': h.get('synthetic', False), key: [h[key]['lng'], h[key]['lat']],
                'geographicCoordType': 'wgs84ll' if key == 'originWgs84' else 'bd09ll',
                'status': self.manifest.get('status', 'ready'), 'authoringWorkspace': False,
                'workspaceBoundsMeters': None, 'engineAxis': 'east-north', 'displayAxis': 'east-south',
                'boundsMeters': deepcopy(m['boundsMeters']), 'selectionSource': h.get('selectionSource', 'network-path-extent'),
                'nodeCount': m['nodeCount'], 'edgeCount': m['edgeCount'], 'poiCount': m['poiCount'],
                'poiDataSource': 'region_package' if m['poiMetadata'] is not None else 'runtime_cache',
                'poiQueryUrl': base + '/pois',
                'assets': {role: f'{base}/assets/{role}' for role in ('context', 'alignment', 'pois')
                           if role in self.manifest['files']},
                'coverageNotice': '使用版本化分页路网；边缘结果仍受原始数据覆盖和通行关系影响。'}

    @property
    def source_metadata(self):
        h, m = self.header, self.metadata
        key = 'originWgs84' if h.get('synthetic') is True and 'originWgs84' in h else 'originBd09'
        return {'regionId': self.identity[0], 'packageVersionId': self.version_id,
                'coordType': 'wgs84ll' if key == 'originWgs84' else 'bd09ll', key: deepcopy(h[key]),
                'networkRevision': m['sourceGraphRevision'], 'networkFile': 'mysql-routing-v1',
                'networkSource': 'synthetic' if h.get('synthetic') is True else 'manual',
                'networkNodeCount': m['nodeCount'], 'networkEdgeCount': m['edgeCount']}

    def _page(self, cursor, kind, page_id, remaining):
        cap = min(MAX_PAGE_BYTES, remaining)
        if cap <= 0:
            raise RegionStoreError('局部道路读取已达字节预算')
        cursor.execute('SELECT payload_bytes,sha256,CASE WHEN payload_bytes<=%s '
                       'AND OCTET_LENGTH(payload)=payload_bytes THEN payload END AS payload '
                       'FROM region_routing_pages WHERE region_id=%s AND version_id=%s '
                       'AND model_version=%s AND kind=%s AND page_id=%s',
                       (cap, *self.identity, kind, page_id))
        row = cursor.fetchone()
        value = _checked(row, limit=cap)
        key = 'nodes' if kind == 'topology' else 'edges'
        if (not isinstance(value, dict) or value.get('formatVersion') != 1 or
                value.get('kind') != kind or value.get('pageId') != page_id or
                not isinstance(value.get(key), list) or not 0 < len(value[key]) <= MAX_PAGE_RECORDS):
            raise RegionStoreError('路由页内容或身份无效')
        return value, row['payload_bytes']

    def edge_by_source_id(self, source_id):
        encoded = source_id.encode('utf-8')
        if not encoded or len(encoded) > 1024:
            raise ValueError('路由边 ID 长度无效')
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT source_id,edge_id,page_id FROM region_routing_edges '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'AND source_id_sha256=%s', (*self.identity, _digest(encoded)))
            row = cursor.fetchone()
            if row is None:
                return None
            if bytes(row['source_id']) != encoded:
                raise RegionStoreError('路由边源 ID 校验失败')
            page, _ = self._page(cursor, 'geometry', row['page_id'], MAX_PAGE_BYTES)
        records = [edge['record'] for edge in page['edges'] if edge.get('id') == row['edge_id']]
        if len(records) != 1 or records[0].get('id') != source_id:
            raise RegionStoreError('路由边索引指向缺失或错误记录')
        return records[0]

    def local_edges(self, bounds, *, max_pages=64, max_bytes=8*1024*1024, max_edges=20000):
        bounds = _bounds(bounds)
        if not 0 < max_pages <= 4096 or not 0 < max_bytes <= 64*1024*1024 or not 0 < max_edges <= 20000:
            raise ValueError('局部路由读取预算无效')
        coverage = self.metadata['spatialBoundsMeters']
        if (bounds['maxX'] < coverage['minX'] or bounds['minX'] > coverage['maxX'] or
                bounds['maxY'] < coverage['minY'] or bounds['minY'] > coverage['maxY']):
            return []
        x0, x1 = (math.floor(max(bounds['minX'], coverage['minX'])/CELL_METERS),
                  math.floor(min(bounds['maxX'], coverage['maxX'])/CELL_METERS))
        y0, y1 = (math.floor(max(bounds['minY'], coverage['minY'])/CELL_METERS),
                  math.floor(min(bounds['maxY'], coverage['maxY'])/CELL_METERS))
        cells = (x1-x0+1)*(y1-y0+1)
        if cells > 4096:
            raise RegionStoreError('局部道路查询涉及过多网格')
        remaining, loaded, refs = max_bytes, 0, {}
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT cell_x,cell_y,page_count FROM region_routing_cell_headers '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'AND cell_x BETWEEN %s AND %s AND cell_y BETWEEN %s AND %s LIMIT %s',
                           (*self.identity, x0, x1, y0, y1, cells+1))
            headers = cursor.fetchall()
            if len(headers) != cells:
                raise RegionStoreError('路由空间网格目录不完整')
            count = sum(row['page_count'] for row in headers)
            if count > max_pages:
                raise RegionStoreError('局部道路空间页超过读取预算')
            for cell in headers:
                cursor.execute('SELECT page_no,page_id FROM region_routing_cells '
                               'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                               'AND cell_x=%s AND cell_y=%s ORDER BY page_no LIMIT %s',
                               (*self.identity, cell['cell_x'], cell['cell_y'], cell['page_count']+1))
                directory = cursor.fetchall()
                if [row['page_no'] for row in directory] != list(range(cell['page_count'])):
                    raise RegionStoreError('路由空间网格页目录不完整')
                for row in directory:
                    page, size = self._page(cursor, 'spatial', row['page_id'], remaining)
                    remaining -= size
                    loaded += 1
                    for ref in page['edges']:
                        if (not isinstance(ref, dict) or type(ref.get('id')) is not int or ref['id'] <= 0 or
                                type(ref.get('page')) is not int or not 0 < ref['page'] <= self.metadata['geometryPageCount']):
                            raise RegionStoreError('路由空间边引用无效')
                        if ref['id'] in refs and refs[ref['id']] != ref['page']:
                            raise RegionStoreError('重复路由边的归属页不一致')
                        refs[ref['id']] = ref['page']
                        if len(refs) > max_edges:
                            raise RegionStoreError('局部道路候选超过数量预算')
            pages = sorted(set(refs.values()))
            if loaded + len(pages) > max_pages:
                raise RegionStoreError('局部道路几何页超过读取预算')
            result, found = [], set()
            for page_id in pages:
                page, size = self._page(cursor, 'geometry', page_id, remaining)
                remaining -= size
                for edge in page['edges']:
                    edge_id = edge.get('id')
                    if edge_id not in refs or refs[edge_id] != page_id:
                        continue
                    if edge_id in found:
                        raise RegionStoreError('路由几何页包含重复边')
                    record = edge.get('record')
                    if not isinstance(record, dict) or not isinstance(record.get('pathMeters'), list):
                        raise RegionStoreError('路由几何记录无效')
                    found.add(edge_id)
                    result.append(record)
            if len(found) != len(refs):
                raise RegionStoreError('路由空间索引指向缺失边')
        return result

    def get_facility(self, source_id):
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT payload_bytes,sha256,CASE WHEN payload_bytes<=%s '
                           'AND OCTET_LENGTH(payload)=payload_bytes THEN payload END AS payload '
                           'FROM region_routing_facilities WHERE region_id=%s AND version_id=%s '
                           'AND model_version=%s AND source_id_sha256=%s',
                           (MAX_PAGE_BYTES, *self.identity, _digest(source_id.encode('utf-8'))))
            row = cursor.fetchone()
        if row is None:
            return None
        value = _checked(row, limit=MAX_PAGE_BYTES)
        if value.get('id') != source_id:
            raise RegionStoreError('设施 ID 校验失败')
        return value

    def list_facilities(self, limit=2000):
        if not 0 < limit <= 2000 or self.metadata['facilityCount'] > limit:
            raise RegionStoreError('设施集合超过单次计算预算')
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT source_id_sha256,payload_bytes FROM region_routing_facilities '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'ORDER BY source_id_sha256 LIMIT %s', (*self.identity, limit+1))
            rows = cursor.fetchall()
            if len(rows) != self.metadata['facilityCount'] or sum(r['payload_bytes'] for r in rows) > 8*1024*1024:
                raise RegionStoreError('设施集合缺失或超过字节预算')
            result = []
            for row in rows:
                cursor.execute('SELECT payload_bytes,sha256,CASE WHEN payload_bytes<=%s '
                               'AND OCTET_LENGTH(payload)=payload_bytes THEN payload END AS payload '
                               'FROM region_routing_facilities WHERE region_id=%s AND version_id=%s '
                               'AND model_version=%s AND source_id_sha256=%s',
                               (MAX_PAGE_BYTES, *self.identity, row['source_id_sha256']))
                value = _checked(cursor.fetchone(), limit=MAX_PAGE_BYTES)
                if _digest(value['id'].encode('utf-8')) != row['source_id_sha256']:
                    raise RegionStoreError('设施索引校验失败')
                result.append(value)
            return result

    def read_asset(self, role, max_bytes=4*1024*1024):
        manifest = self.metadata['manifest']
        relative = manifest['files'].get(role)
        if relative is None:
            raise FileNotFoundError('区域版本缺少指定资产')
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT OCTET_LENGTH(payload) AS payload_bytes,sha256,'
                           'CASE WHEN OCTET_LENGTH(payload)<=%s THEN payload END AS payload '
                           'FROM region_files WHERE region_id=%s AND version_id=%s AND relative_path=%s',
                           (max_bytes, *self.identity[:2], relative))
            row = cursor.fetchone()
        _checked(row, limit=max_bytes)
        if row['sha256'] != manifest['sha256'][role]:
            raise RegionStoreError('区域资产与路由版本不一致')
        return bytes(row['payload'])

    def poi_frame(self):
        if not self._frame_loaded:
            from .spatial_context import _poi_frame
            asset = _json(self.read_asset('alignment')) if 'alignment' in self.metadata['manifest']['files'] else None
            self._frame = _poi_frame(self.source_metadata, asset, packaged=True)
            self._frame_loaded = True
        return self._frame

    def get_poi(self, uid):
        if self.metadata['poiMetadata'] is None:
            return None
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT OCTET_LENGTH(payload) AS payload_bytes,sha256,'
                           'CASE WHEN OCTET_LENGTH(payload)<=%s THEN payload END AS payload FROM region_pois '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s AND uid_sha256=%s',
                           (MAX_PAGE_BYTES, *self.identity[:2], MODEL_VERSION, _digest(uid.encode('utf-8'))))
            row = cursor.fetchone()
        if row is None:
            return None
        record = _checked(row, limit=MAX_PAGE_BYTES)
        if record.get('uid') != uid:
            raise RegionStoreError('POI 记录标识不一致')
        return record

    def search_pois(self, center, radius, categories, bounds=None):
        if self.metadata['poiMetadata'] is None:
            return None
        if type(radius) not in (float, int) or not math.isfinite(radius) or not 0 <= radius <= 10000:
            raise ValueError('POI 查询半径无效')
        metadata = self.source_metadata
        key = 'originWgs84' if metadata['coordType'] == 'wgs84ll' else 'originBd09'
        origin = metadata[key]
        frame = self.poi_frame() if center.coordType == 'bd09ll' else None
        if frame is not None:
            point = frame[0]([center.lng, center.lat])
        elif center.coordType == metadata['coordType']:
            point = [(center.lng-origin['lng'])*METERS_PER_DEGREE*math.cos(math.radians(origin['lat'])),
                     (center.lat-origin['lat'])*METERS_PER_DEGREE]
        else:
            raise ValueError('POI 起点坐标与区域坐标不一致或缺少标定')
        if point is None or not all(math.isfinite(v) for v in point):
            raise ValueError('POI 起点超出已校准区域')
        x, y = point
        mask = category_mask(categories)
        records = []
        with self.repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT source_ordinal,OCTET_LENGTH(payload) AS payload_bytes FROM region_pois '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'AND cell_x BETWEEN %s AND %s AND cell_y BETWEEN %s AND %s '
                           'AND x_meters BETWEEN %s AND %s AND y_meters BETWEEN %s AND %s '
                           'AND (category_mask & %s) <> 0 ORDER BY source_ordinal LIMIT 2001',
                           (*self.identity[:2], MODEL_VERSION, math.floor((x-radius)/CELL_METERS),
                            math.floor((x+radius)/CELL_METERS), math.floor((y-radius)/CELL_METERS),
                            math.floor((y+radius)/CELL_METERS), x-radius, x+radius, y-radius, y+radius, mask))
            rows = cursor.fetchall()
            if len(rows) > 2000 or sum(row['payload_bytes'] for row in rows) > 8*1024*1024:
                raise RegionStoreError('POI 查询超过单次读取预算，未返回截断库存')
            for row in rows:
                cursor.execute('SELECT OCTET_LENGTH(payload) AS payload_bytes,sha256,'
                               'CASE WHEN OCTET_LENGTH(payload)<=%s THEN payload END AS payload FROM region_pois '
                               'WHERE region_id=%s AND version_id=%s AND model_version=%s AND source_ordinal=%s',
                               (MAX_PAGE_BYTES, *self.identity[:2], MODEL_VERSION, row['source_ordinal']))
                records.append(_checked(cursor.fetchone(), limit=MAX_PAGE_BYTES))
        document = {**deepcopy(self.metadata['poiMetadata']), 'items': records}
        result, info = search_poi_snapshot(document, metadata, center, radius, categories,
                                          bounds=bounds, project_bd09=frame[0] if frame else None)
        info.update({'snapshotCount': self.metadata['poiCount'], 'cacheBackend': 'mysql_region_pois',
                     'packageVersionId': self.version_id})
        return result, info

    def query_pois(self, bounds, max_rank=3, categories=None, limit=500, cursor=None):
        bounds = _bounds(bounds)
        categories = list(CATEGORY_ORDER) if categories is None else categories
        if (type(max_rank) is not int or not 1 <= max_rank <= 3 or type(limit) is not int or
                not 1 <= limit <= 1000 or not isinstance(categories, (list, tuple)) or
                any(key not in CATEGORY_ORDER for key in categories)):
            raise ValueError('POI 查询参数无效')
        fingerprint = _digest(encode([*self.identity, bounds, max_rank, sorted(set(categories))]))
        after = -1
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 512:
                    raise ValueError()
                marker = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
                after = marker['after']
                if marker['query'] != fingerprint or type(after) is not int or not 0 <= after < self.metadata['poiCount']:
                    raise ValueError()
            except (ValueError, KeyError, TypeError, UnicodeError):
                raise ValueError('POI 分页游标无效或属于其他查询') from None
        with self.repository._connection() as connection, connection.cursor() as query:
            query.execute('SELECT source_ordinal,OCTET_LENGTH(payload) AS payload_bytes FROM region_pois '
                          'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                          'AND cell_x BETWEEN %s AND %s AND cell_y BETWEEN %s AND %s '
                          'AND x_meters BETWEEN %s AND %s AND y_meters BETWEEN %s AND %s '
                          'AND (category_mask & %s) <> 0 AND poi_rank<=%s AND source_ordinal>%s '
                          'ORDER BY source_ordinal LIMIT %s',
                          (*self.identity[:2], MODEL_VERSION, math.floor(bounds['minX']/CELL_METERS),
                           math.floor(bounds['maxX']/CELL_METERS), math.floor(bounds['minY']/CELL_METERS),
                           math.floor(bounds['maxY']/CELL_METERS), bounds['minX'], bounds['maxX'],
                           bounds['minY'], bounds['maxY'], category_mask(categories), max_rank, after, limit+1))
            rows = query.fetchall()
            more, page = len(rows) > limit, rows[:limit]
            if sum(row['payload_bytes'] for row in page) > 8*1024*1024:
                raise RegionStoreError('POI 视口页超过字节预算')
            records = []
            for row in page:
                query.execute('SELECT OCTET_LENGTH(payload) AS payload_bytes,sha256,'
                              'CASE WHEN OCTET_LENGTH(payload)<=%s THEN payload END AS payload FROM region_pois '
                              'WHERE region_id=%s AND version_id=%s AND model_version=%s AND source_ordinal=%s',
                              (MAX_PAGE_BYTES, *self.identity[:2], MODEL_VERSION, row['source_ordinal']))
                records.append(_checked(query.fetchone(), limit=MAX_PAGE_BYTES))
        marker = (base64.urlsafe_b64encode(encode({'query': fingerprint, 'after': page[-1]['source_ordinal']}))
                  .decode('ascii').rstrip('=')) if more else None
        return {'items': records, 'nextCursor': marker, 'truncated': more,
                'packageVersionId': self.version_id, 'readModelVersion': MODEL_VERSION,
                'regionId': self.identity[0], 'snapshotCount': self.metadata['poiCount']}
