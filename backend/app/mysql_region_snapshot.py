"""Version-pinned SQL graph/POI readers. No temporary package or request-time export."""
import base64
from copy import deepcopy
import json
import math

from .mysql_read_models import CATEGORY_ORDER, MODEL_VERSION, category_mask
from .mysql_regions import RegionStoreError, _digest, _identity, _json
from .region_pois import METERS_PER_DEGREE, search_poi_snapshot
from .spatial_graph import (CELL_METERS, FORMAT_VERSION, _bounds, _encode,
                           decode_graph_chunk, GraphAssembler, validate_catalog)
from .graph_limits import CHUNK_GRAPH_LIMITS, ENGINE_GRAPH_LIMITS, check_read_budget, check_graph_counts


def open_snapshot(repository, region_id, version_id):
    _identity(region_id, version_id)
    with repository._connection() as connection, connection.cursor() as cursor:
        cursor.execute('SELECT manifest_bytes,manifest_sha256 FROM region_versions '
                       'WHERE region_id=%s AND version_id=%s', (region_id, version_id))
        archive = cursor.fetchone()
        if archive is None:
            raise FileNotFoundError('指定区域版本不存在')
        cursor.execute('SELECT ready,model_bytes,model_sha256 FROM region_read_models '
                       'WHERE region_id=%s AND version_id=%s AND model_version=%s',
                       (region_id, version_id, MODEL_VERSION))
        row = cursor.fetchone()
    if row is None or not row['ready']:
        raise RegionStoreError('区域读取模型未就绪，请先执行 backfill')
    manifest_bytes, model_bytes = bytes(archive['manifest_bytes']), bytes(row['model_bytes'])
    if (_digest(manifest_bytes) != archive['manifest_sha256'] or
            _digest(model_bytes) != row['model_sha256']):
        raise RegionStoreError('区域读取模型或清单校验和不一致')
    manifest, model = _json(manifest_bytes), _json(model_bytes)
    graph_role = 'graphCatalog' if manifest.get('packageSchemaVersion') == 2 else 'network'
    graph_revision = model.get('graphRevision', model.get('sourceRevision'))
    if (manifest.get('id') != region_id or model.get('modelVersion') != MODEL_VERSION
            or model.get('formatVersion') != FORMAT_VERSION or model.get('cellMeters') != CELL_METERS
            or graph_revision != manifest.get('sha256', {}).get(graph_role)
            or model.get('categoryOrder') != list(CATEGORY_ORDER)
            or not isinstance(model.get('chunks'), dict) or not model['chunks']
            or not isinstance(model.get('header'), dict)
            or any(type(model.get(key)) is not int or model[key] < minimum
                   for key, minimum in (('nodeCount', 1), ('edgeCount', 1), ('poiCount', 0)))):
        raise RegionStoreError('区域读取模型版本或内容无效')
    validate_catalog(model, require_files=False)
    return MySQLRegionSnapshot(repository, manifest, version_id, model)


class MySQLGraphStore:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.model = snapshot._model
        self.source_revision = self.model['sourceRevision']
        self.revision = self.model.get('graphRevision', self.source_revision)
        self.node_count = self.model['nodeCount']
        self.edge_count = self.model['edgeCount']
        self.edge_components = self.model.get('edgeComponents')
        self.max_shared_width_meters = self.model['maxSharedWidthMeters']

    @property
    def header(self):
        return deepcopy(self.model['header'])

    @property
    def bounds_meters(self):
        return deepcopy(self.model['sourceBoundsMeters'])

    def load_bounds(self, bounds, *, limits=ENGINE_GRAPH_LIMITS):
        return self._load(_bounds(bounds), limits)

    def load_all(self, *, limits=None):
        return self._load(None, limits)

    def read_cell(self, cell):
        """Keep every read on the same published region, version and read model."""
        entry = self.model['chunks'].get(cell)
        if entry is None:
            return None
        check_read_budget(entry['bytes'], CHUNK_GRAPH_LIMITS)
        x, y = map(int, cell.split('_'))
        with self.snapshot._repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT cell_x,cell_y,sha256,payload FROM region_graph_chunks '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'AND cell_x=%s AND cell_y=%s', (*self.snapshot._identity, x, y))
            row = cursor.fetchone()
        if row is None:
            raise RegionStoreError('数据库缺少已发布图块，不能返回截断路网')
        return self._decode_row(row, cell)[0]

    def _decode_row(self, row, cell):
        entry = self.model['chunks'][cell]
        payload = bytes(row['payload'])
        if (row['sha256'] != entry['sha256'] or len(payload) != entry['bytes']
                or _digest(payload) != row['sha256']):
            raise RegionStoreError('数据库图块校验失败')
        return decode_graph_chunk(payload, cell, self.source_revision, entry), len(payload)

    def _load(self, bounds, limits):
        where, params = '', list(self.snapshot._identity)
        expected = set(self.model['chunks'])
        if bounds is not None:
            lo_x, hi_x = (math.floor(bounds[key]/CELL_METERS) for key in ('minX', 'maxX'))
            lo_y, hi_y = (math.floor(bounds[key]/CELL_METERS) for key in ('minY', 'maxY'))
            expected = {cell for cell in expected if
                        lo_x <= int(cell.split('_')[0]) <= hi_x and lo_y <= int(cell.split('_')[1]) <= hi_y}
            where = ' AND cell_x BETWEEN %s AND %s AND cell_y BETWEEN %s AND %s'
            params.extend((lo_x, hi_x, lo_y, hi_y))
        if bounds is None:
            check_graph_counts(self.node_count, self.edge_count, limits)
        check_read_budget(sum(self.model['chunks'][cell]['bytes'] for cell in expected), limits)
        assembler = GraphAssembler(self.header, limits=limits)
        seen = set()
        with self.snapshot._repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT cell_x,cell_y,sha256,payload FROM region_graph_chunks '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s' + where, params)
            for row in cursor.fetchall():
                cell = f"{row['cell_x']}_{row['cell_y']}"
                if cell not in expected or cell in seen:
                    raise RegionStoreError('数据库图块校验失败')
                chunk, size = self._decode_row(row, cell)
                assembler.add_chunk(chunk, read_bytes=size)
                seen.add(cell)
        if seen != expected:
            raise RegionStoreError('数据库缺少已发布图块，不能返回截断路网')
        if bounds is None and (assembler.node_count != self.node_count or assembler.edge_count != self.edge_count):
            raise RegionStoreError('数据库完整图计数与读取模型不一致')
        graph = assembler.build_graph()
        return graph, {'loadedNodeCount': assembler.node_count, 'loadedEdgeCount': assembler.edge_count,
                       'sourceNodeCount': self.node_count, 'sourceEdgeCount': self.edge_count,
                       'loadedChunkCount': len(seen), 'totalChunkCount': len(self.model['chunks']),
                       'readBytes': assembler.read_bytes, 'queryBoundsMeters': deepcopy(bounds), 'storageBackend': 'mysql'}


class MySQLRegionSnapshot:
    storage_backend = 'mysql'
    read_model_version = MODEL_VERSION

    def __init__(self, repository, manifest, version_id, model):
        self._repository = repository
        self.manifest = manifest
        self.storage_version = version_id
        self._model = model
        self._identity = (manifest['id'], version_id, MODEL_VERSION)
        self.graph_store = MySQLGraphStore(self)
        self._frame_loaded, self._frame = False, None

    @property
    def revision(self):
        return self.graph_store.revision

    @property
    def is_chunked(self):
        return self.manifest.get('packageSchemaVersion') == 2

    @property
    def graph_asset_key(self):
        return 'graphCatalog' if self.is_chunked else 'network'

    @property
    def source_label(self):
        return self.manifest['files'][self.graph_asset_key]

    def graph_header(self):
        return self.graph_store.header

    def graph_description(self):
        return {'header': self.graph_header(), 'boundsMeters': self.graph_store.bounds_meters,
                'nodeCount': self.graph_store.node_count, 'edgeCount': self.graph_store.edge_count,
                'revision': self.revision}

    @property
    def source_metadata(self):
        header = self._model['header']
        key = 'originWgs84' if 'originWgs84' in header else 'originBd09'
        return {'regionId': self.manifest['id'], 'packageVersionId': self.storage_version,
                'coordType': 'wgs84ll' if key == 'originWgs84' else 'bd09ll', key: deepcopy(header[key]),
                'networkRevision': self.revision, 'networkFile': self.source_label,
                'networkSource': 'synthetic' if header.get('synthetic') is True else 'manual',
                'networkNodeCount': self.graph_store.node_count, 'networkEdgeCount': self.graph_store.edge_count}

    def read_asset(self, role):
        relative = self.manifest['files'].get(role)
        if relative is None:
            raise FileNotFoundError('区域版本缺少指定资产')
        with self._repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT sha256,payload FROM region_files '
                           'WHERE region_id=%s AND version_id=%s AND relative_path=%s',
                           (*self._identity[:2], relative))
            row = cursor.fetchone()
        if row is None:
            raise RegionStoreError('数据库缺少已发布区域资产')
        payload = bytes(row['payload'])
        if _digest(payload) != row['sha256'] or row['sha256'] != self.manifest['sha256'][role]:
            raise RegionStoreError('数据库区域资产校验和不一致')
        return payload

    def graph(self):
        return self.graph_store.load_all()[0]

    def public_metadata(self, *, asset_base=None):
        header = self._model['header']
        key = 'originWgs84' if 'originWgs84' in header else 'originBd09'
        origin = header[key]
        base = f"/api/v1/regions/{self.manifest['id']}/versions/{self.storage_version}"
        # SQL asset URLs always pin this version, including callers using legacy asset_base.
        return {'id': self.manifest['id'], 'name': self.manifest['name'],
                'storageBackend': 'mysql', 'packageVersionId': self.storage_version,
                'packageSchemaVersion': self.manifest['packageSchemaVersion'],
                'graphStorage': 'chunks' if self.is_chunked else 'single_file',
                'editable': False,
                'readModelVersion': MODEL_VERSION, 'source': deepcopy(self.manifest.get('source', {})),
                'version': self.manifest['version'], 'revision': self.revision,
                'synthetic': header.get('synthetic', False), key: [origin['lng'], origin['lat']],
                'geographicCoordType': 'wgs84ll' if key == 'originWgs84' else 'bd09ll',
                'status': self.manifest.get('status', 'ready'),
                'authoringWorkspace': header.get('authoringWorkspace', False),
                'workspaceBoundsMeters': deepcopy(header.get('draftBoundsMeters')),
                'engineAxis': 'east-north', 'displayAxis': 'east-south',
                'boundsMeters': self.graph_store.bounds_meters, 'selectionSource': 'network-path-extent',
                'nodeCount': self.graph_store.node_count, 'edgeCount': self.graph_store.edge_count,
                'poiCount': self._model['poiCount'],
                'poiSource': (self._model['poiMetadata'] or {}).get('source'),
                'poiDataSource': 'region_package' if self._model['poiMetadata'] is not None else 'runtime_cache',
                'poiQueryUrl': base + '/pois',
                'assets': {role: f'{base}/assets/{role}' for role in ('context', 'alignment', 'pois')
                           if role in self.manifest['files']},
                'coverageNotice': '范围由现有路网派生；边缘结果可能受数据截断影响，通行关系仍待核实。'}

    def poi_frame(self):
        if not self._frame_loaded:
            from .spatial_context import _poi_frame
            asset = _json(self.read_asset('alignment')) if 'alignment' in self.manifest['files'] else None
            self._frame = _poi_frame(self.source_metadata, asset, packaged=True)
            self._frame_loaded = True
        return self._frame

    def get_poi(self, uid):
        if self._model['poiMetadata'] is None:
            return None
        with self._repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute('SELECT sha256,payload FROM region_pois '
                           'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                           'AND uid_sha256=%s', (*self._identity, _digest(uid.encode('utf-8'))))
            row = cursor.fetchone()
        if row is None:
            return None
        payload = bytes(row['payload'])
        if _digest(payload) != row['sha256']:
            raise RegionStoreError('数据库 POI 记录校验失败')
        record = _json(payload)
        if not isinstance(record, dict) or record.get('uid') != uid:
            raise RegionStoreError('数据库 POI 记录标识不一致')
        return record

    def _select_pois(self, bounds, categories, *, max_rank=None, after=-1, limit=None):
        bounds = _bounds(bounds)
        mask = category_mask(categories)
        if not mask:
            return []
        params = [*self._identity,
                  math.floor(bounds['minX']/CELL_METERS), math.floor(bounds['maxX']/CELL_METERS),
                  math.floor(bounds['minY']/CELL_METERS), math.floor(bounds['maxY']/CELL_METERS),
                  bounds['minX'], bounds['maxX'], bounds['minY'], bounds['maxY'], mask, after]
        query = ('SELECT source_ordinal,sha256,payload FROM region_pois '
                 'WHERE region_id=%s AND version_id=%s AND model_version=%s '
                 'AND cell_x BETWEEN %s AND %s AND cell_y BETWEEN %s AND %s '
                 'AND x_meters BETWEEN %s AND %s AND y_meters BETWEEN %s AND %s '
                 'AND (category_mask & %s) <> 0 AND source_ordinal > %s')
        if max_rank is not None:
            query += ' AND poi_rank <= %s'
            params.append(max_rank)
        query += ' ORDER BY source_ordinal'
        if limit is not None:
            query += ' LIMIT %s'
            params.append(limit)
        with self._repository._connection() as connection, connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
        result = []
        for row in rows:
            payload = bytes(row['payload'])
            if _digest(payload) != row['sha256']:
                raise RegionStoreError('数据库 POI 记录校验失败')
            result.append((row['source_ordinal'], _json(payload)))
        return result

    def search_pois(self, center, radius, categories, bounds=None):
        if self._model['poiMetadata'] is None:
            return None
        if type(radius) not in (float, int) or not math.isfinite(radius) or radius < 0:
            raise ValueError('POI 查询半径无效')
        metadata = self.source_metadata
        key = 'originWgs84' if metadata['coordType'] == 'wgs84ll' else 'originBd09'
        origin = metadata[key]
        frame = self.poi_frame() if center.coordType == 'bd09ll' else None
        if center.coordType == 'bd09ll' and frame is not None:
            point = frame[0]([center.lng, center.lat])
        elif center.coordType == metadata['coordType']:
            point = [(center.lng-origin['lng'])*METERS_PER_DEGREE*math.cos(math.radians(origin['lat'])),
                     (center.lat-origin['lat'])*METERS_PER_DEGREE]
        else:
            raise ValueError('POI 起点坐标与区域坐标不一致或缺少标定')
        if point is None or not all(math.isfinite(value) for value in point):
            raise ValueError('POI 起点超出已校准区域')
        candidate_bounds = {'minX': point[0]-radius, 'maxX': point[0]+radius,
                            'minY': point[1]-radius, 'maxY': point[1]+radius}
        records = [record for _, record in self._select_pois(candidate_bounds, categories)]
        document = {**deepcopy(self._model['poiMetadata']), 'items': records}
        result, info = search_poi_snapshot(document, metadata, center, radius, categories,
                                          bounds=bounds, project_bd09=frame[0] if frame else None)
        info.update({'snapshotCount': self._model['poiCount'], 'cacheBackend': 'mysql_region_pois',
                     'packageVersionId': self.storage_version})
        return result, info

    def query_pois(self, bounds, max_rank=3, categories=None, limit=500, cursor=None):
        bounds = _bounds(bounds)
        if type(max_rank) is not int or not 1 <= max_rank <= 3 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('POI 分级或分页大小无效')
        categories = list(CATEGORY_ORDER) if categories is None else categories
        if not isinstance(categories, (list, tuple)) or any(key not in CATEGORY_ORDER for key in categories):
            raise ValueError('POI 分类无效')
        fingerprint = _digest(_encode([*self._identity, bounds, max_rank, sorted(set(categories))]))
        after = -1
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 512:
                    raise ValueError()
                marker = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
                after = marker['after']
                if marker['query'] != fingerprint or type(after) is not int or not 0 <= after < self._model['poiCount']:
                    raise ValueError()
            except (ValueError, KeyError, TypeError, UnicodeError):
                raise ValueError('POI 分页游标无效或属于其他查询') from None
        rows = self._select_pois(bounds, categories, max_rank=max_rank, after=after, limit=limit+1)
        truncated, page = len(rows) > limit, rows[:limit]
        next_cursor = (base64.urlsafe_b64encode(_encode({'query': fingerprint, 'after': page[-1][0]}))
                       .decode('ascii').rstrip('=')) if truncated else None
        return {'items': [item for _, item in page], 'nextCursor': next_cursor, 'truncated': truncated,
                'packageVersionId': self.storage_version, 'readModelVersion': MODEL_VERSION,
                'regionId': self.manifest['id'], 'snapshotCount': self._model['poiCount']}
