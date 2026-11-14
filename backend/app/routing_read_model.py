"""Offline publisher of immutable routing pages; topology joins use temp SQLite.

No source graph is assembled for native input. SQLite holds the deduplication,
endpoint mapping and page directory, while Python retains one source chunk or
one bounded page. The old single-file format necessarily parses that one file.
"""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import sqlite3
from tempfile import TemporaryDirectory

from .spatial_graph import decode_graph_chunk, validate_catalog, _validated_graph

ROUTING_MODEL_VERSION = 1
MAX_PAGE_BYTES = 256 * 1024
MAX_PAGE_RECORDS = 128
MAX_METADATA_BYTES = 65535
MAX_JSON_VALUES = 16384
MAX_SAFE_ID = 2**53 - 1
CELL_METERS = 1000


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest(value):
    return hashlib.sha256(value).hexdigest()


def _value_count(value):
    if isinstance(value, dict):
        return 1 + sum(_value_count(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return 1 + sum(_value_count(item) for item in value)
    return 1


def _page_document(kind, page_id, records):
    return {'formatVersion': 1, 'kind': kind, 'pageId': page_id,
            'nodes' if kind == 'topology' else 'edges': records}


def _page_fits(kind, records):
    document = _page_document(kind, MAX_SAFE_ID, records)
    return _value_count(document) <= MAX_JSON_VALUES and len(encode(document)) <= MAX_PAGE_BYTES


def _page(kind, page_id, records):
    document = _page_document(kind, page_id, records)
    if _value_count(document) > MAX_JSON_VALUES:
        raise ValueError('路由页 JSON 结构超过解码预算')
    return encode(document)


class RoutingModelBuild:
    def __init__(self, directory, manifest, files, version_id):
        self.manifest, self.files, self.version_id = manifest, files, version_id
        self.db = sqlite3.connect(str(Path(directory) / 'routing.sqlite'))
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
          PRAGMA cache_size=-8192;
          PRAGMA temp_store=FILE;
          CREATE TABLE nodes (id INTEGER PRIMARY KEY, sid TEXT UNIQUE NOT NULL,
            ordinal INTEGER UNIQUE NOT NULL, x REAL, y REAL, payload BLOB, page INTEGER);
          CREATE TABLE edges (id INTEGER PRIMARY KEY, sid TEXT UNIQUE NOT NULL,
            ordinal INTEGER UNIQUE NOT NULL, payload BLOB, page INTEGER,
            nfrom INTEGER, nto INTEGER, length REAL, kind TEXT, wait REAL);
          CREATE TABLE arcs (node INTEGER, target INTEGER, edge INTEGER,
            PRIMARY KEY(node,edge));
          CREATE TABLE cells (x INTEGER,y INTEGER,edge INTEGER,PRIMARY KEY(x,y,edge));
          CREATE TABLE pages (kind TEXT,page INTEGER,payload BLOB,PRIMARY KEY(kind,page));
          CREATE TABLE spatial (x INTEGER,y INTEGER,ordinal INTEGER,page INTEGER,
            PRIMARY KEY(x,y,ordinal));
          CREATE TABLE road_blocks (block TEXT PRIMARY KEY, mode TEXT NOT NULL);
          CREATE TABLE node_block_sides (node INTEGER, block TEXT, side TEXT NOT NULL,
            PRIMARY KEY(node,block));
          CREATE INDEX nodes_page ON nodes(page);
          CREATE INDEX edges_page ON edges(page);
        ''')
        self.header, self.source_revision = self._load_source()
        if 'localExperiment' in self.header:
            raise ValueError('SQL 分页路由发布不支持局部实验包')
        self._link_edges()
        self._assign_pages('geometry')
        self._assign_pages('topology')
        self._write_pages('topology')
        self._write_pages('geometry')
        self._write_spatial()
        self.metadata = self._metadata()
        self.metadata_bytes = encode(self.metadata)
        if len(self.metadata_bytes) > MAX_METADATA_BYTES or _value_count(self.metadata) > MAX_JSON_VALUES:
            raise ValueError('路由模型头超过 64 KiB；请将大规模业务默认值另行索引')
        self.db.commit()

    def _record(self, kind, ordinal, record):
        sid = record['id']
        if len(sid.encode('utf-8')) > 1024:
            raise ValueError('路由源 ID 超过 1024 字节')
        payload = encode(record)
        if len(payload) > MAX_PAGE_BYTES - 1024:
            raise ValueError('单条路由记录过大，无法放入有界计算页')
        old = self.db.execute(f'SELECT ordinal,payload FROM {kind} WHERE sid=?', (sid,)).fetchone()
        if old:
            if old['ordinal'] != ordinal or bytes(old['payload']) != payload:
                raise ValueError('源图块重复记录内容或顺序不一致')
            return
        try:
            if kind == 'nodes':
                self.db.execute('INSERT INTO nodes(sid,ordinal,x,y,payload) VALUES(?,?,?,?,?)',
                                (sid, ordinal, record['xMeters'], record['yMeters'], payload))
            else:
                self.db.execute('INSERT INTO edges(sid,ordinal,payload) VALUES(?,?,?)',
                                (sid, ordinal, payload))
        except sqlite3.IntegrityError as exc:
            raise ValueError('源图块记录顺序冲突') from exc

    def _load_source(self):
        if self.manifest.get('packageSchemaVersion') == 2:
            raw = self.files[self.manifest['files']['graphCatalog']]
            if digest(raw) != self.manifest['sha256']['graphCatalog']:
                raise ValueError('源图目录校验失败')
            catalog = json.loads(raw)
            validate_catalog(catalog)
            if {key for key in self.manifest['files'] if key.startswith('graphChunk_')} != {
                    'graphChunk_' + cell for cell in catalog['chunks']}:
                raise ValueError('源清单包含目录未声明的图块')
            root = PurePosixPath(self.manifest['files']['graphCatalog']).parent
            for cell, entry in sorted(catalog['chunks'].items()):
                role = 'graphChunk_' + cell
                path = str(root / entry['file'])
                if (self.manifest['files'].get(role) != path or
                        self.manifest['sha256'].get(role) != entry['sha256']):
                    raise ValueError('源路由图块未绑定到清单')
                chunk = decode_graph_chunk(self.files[path], cell, catalog['sourceRevision'], entry)
                for kind in ('nodes', 'edges'):
                    for ordinal, record in chunk[kind]:
                        self._record(kind, ordinal, record)
            for kind, count_key in (('nodes', 'nodeCount'), ('edges', 'edgeCount')):
                if self.db.execute(f'SELECT COUNT(*) FROM {kind}').fetchone()[0] != catalog[count_key]:
                    raise ValueError('源路由图块数量与目录不一致')
            return deepcopy(catalog['header']), digest(raw)
        raw = self.files[self.manifest['files']['network']]
        if digest(raw) != self.manifest['sha256']['network']:
            raise ValueError('源路网校验失败')
        graph, _ = _validated_graph(raw)
        for kind in ('nodes', 'edges'):
            for ordinal, record in enumerate(graph[kind]):
                self._record(kind, ordinal, record)
        return {k: v for k, v in graph.items() if k not in ('nodes', 'edges')}, digest(raw)

    def _link_edges(self):
        self.heuristic_ratio, self.max_shared_width = 1.0, 0.0
        self.bounds = [math.inf, -math.inf, math.inf, -math.inf]
        for row in self.db.execute('SELECT id,payload FROM edges ORDER BY id'):
            record = json.loads(row['payload'])
            endpoints = [self.db.execute('SELECT id,x,y FROM nodes WHERE sid=?',
                                        (record[role],)).fetchone() for role in ('from', 'to')]
            if any(node is None for node in endpoints):
                raise ValueError('路由边引用的节点不存在')
            a, b = endpoints
            self._validate_road_semantics(record, a['id'], b['id'])
            path = record['pathMeters']
            if (math.dist(path[0], (a['x'], a['y'])) > 1e-6 or
                    math.dist(path[-1], (b['x'], b['y'])) > 1e-6):
                raise ValueError('路由边端点与节点不一致')
            length = sum(math.dist(p, q) for p, q in zip(path, path[1:]))
            chord = math.hypot(a['x'] - b['x'], a['y'] - b['y'])
            if chord > 0:
                self.heuristic_ratio = min(self.heuristic_ratio, length / chord)
            self.max_shared_width = max(self.max_shared_width,
                record.get('widthMeters', 0) if record.get('accessMode') == 'shared' else 0)
            self.db.execute('UPDATE edges SET nfrom=?,nto=?,length=?,kind=?,wait=? WHERE id=?',
                (a['id'], b['id'], length, record['kind'], record.get('waitSeconds'), row['id']))
            self.db.executemany('INSERT INTO arcs VALUES(?,?,?)',
                ((a['id'], b['id'], row['id']), (b['id'], a['id'], row['id'])))
            x0, x1 = min(p[0] for p in path), max(p[0] for p in path)
            y0, y1 = min(p[1] for p in path), max(p[1] for p in path)
            self.bounds = [min(self.bounds[0], x0), max(self.bounds[1], x1),
                           min(self.bounds[2], y0), max(self.bounds[3], y1)]
            # Pad shared-walkway bounds so snapping can retain surface-distance semantics.
            padding = record.get('widthMeters', 0) / 2 if record.get('accessMode') == 'shared' else 0
            for x in range(math.floor((x0-padding)/CELL_METERS), math.floor((x1+padding)/CELL_METERS)+1):
                for y in range(math.floor((y0-padding)/CELL_METERS), math.floor((y1+padding)/CELL_METERS)+1):
                    self.db.execute('INSERT INTO cells VALUES(?,?,?)', (x, y, row['id']))
        # Check after all edges, so a turn preceding its sidewalks or joining
        # records from different source chunks cannot bypass the old contract.
        invalid_turn = self.db.execute('''
            SELECT e.sid FROM edges e
            JOIN node_block_sides a ON a.node=e.nfrom
            JOIN node_block_sides b ON b.node=e.nto AND b.block=a.block
            WHERE e.kind='turn' AND a.side<>b.side LIMIT 1
        ''').fetchone()
        if invalid_turn is not None:
            raise ValueError('turn connects opposite sides of one streetBlockId; use crossing')
        self.heuristic_ratio = math.nextafter(self.heuristic_ratio, 0.0)

    def _validate_road_semantics(self, edge, first, last):
        """Preserve resident-engine road rules without an in-memory graph index.

        Spatial chunk validation checks shape/costs. These global rules mirror
        input_validation.cpp: shared/separated models, sidewalk sides and turns.
        Their indices live in the publication scratch database, never a request.
        """
        block, side, shared_type = (edge.get(key, '') for key in
                                   ('streetBlockId', 'side', 'sharedWayType'))
        if not all(isinstance(value, str) for value in (block, side, shared_type)):
            raise ValueError('streetBlockId, side and sharedWayType must be strings')
        shared = edge.get('accessMode') == 'shared'
        if shared:
            if not block or side or shared_type not in ('pedestrian_street', 'shared_alley'):
                raise ValueError('shared walkway needs streetBlockId and sharedWayType, without side')
        elif shared_type:
            raise ValueError('only shared accessMode may declare sharedWayType')
        if edge['kind'] != 'walkway':
            return
        if not shared and (not block or side not in ('left', 'right')):
            raise ValueError('separated walkway needs streetBlockId and side')
        mode = 'shared' if shared else 'separated'
        previous = self.db.execute('SELECT mode FROM road_blocks WHERE block=?', (block,)).fetchone()
        if previous is None:
            self.db.execute('INSERT INTO road_blocks VALUES(?,?)', (block, mode))
        elif previous['mode'] != mode:
            raise ValueError('streetBlockId mixes separated and shared road models')
        if not shared:
            for node in (first, last):
                previous = self.db.execute('SELECT side FROM node_block_sides WHERE node=? AND block=?',
                                           (node, block)).fetchone()
                if previous is None:
                    self.db.execute('INSERT INTO node_block_sides VALUES(?,?,?)', (node, block, side))
                elif previous['side'] != side:
                    raise ValueError('opposite sidewalk sides of one streetBlockId share a node')

    def _geometry(self, row, estimate=False):
        refs = [self.db.execute('SELECT id,page FROM nodes WHERE id=?', (row[k],)).fetchone()
                for k in ('nfrom', 'nto')]
        return {'id': row['id'], 'from': refs[0]['id'], 'to': refs[1]['id'],
                'fromPage': MAX_SAFE_ID if estimate else refs[0]['page'],
                'toPage': MAX_SAFE_ID if estimate else refs[1]['page'],
                'record': json.loads(row['payload'])}

    def _topology(self, row, estimate=False):
        arcs = []
        for arc in self.db.execute('SELECT n.id,n.page,n.x,n.y,e.id AS edge,e.page AS ep,e.length,e.kind,e.wait '
            'FROM arcs a JOIN nodes n ON n.id=a.target JOIN edges e ON e.id=a.edge '
            'WHERE a.node=? ORDER BY e.ordinal', (row['id'],)):
            arcs.append({'to': arc['id'], 'toPage': MAX_SAFE_ID if estimate else arc['page'],
                         'x': arc['x'], 'y': arc['y'], 'edge': arc['edge'], 'edgePage': arc['ep'],
                         'length': arc['length'], 'kind': arc['kind'], 'wait': arc['wait']})
            if len(arcs) > MAX_PAGE_BYTES // 64:
                raise ValueError('单节点邻接超过有界路由页容量')
        return {'id': row['id'], 'sourceId': row['sid'], 'x': row['x'], 'y': row['y'], 'arcs': arcs}

    def _assign_pages(self, kind):
        table, build = ('nodes', self._topology) if kind == 'topology' else ('edges', self._geometry)
        page_id, records, identities = 1, [], []
        # Nodes are packed in spatial order; ordinary adjacent nodes share a page.
        order = 'ordinal'
        # Avoid relying on optional SQLite math functions.
        if table == 'nodes':
            self.db.execute('ALTER TABLE nodes ADD COLUMN cell_x INTEGER')
            self.db.execute('ALTER TABLE nodes ADD COLUMN cell_y INTEGER')
            for row in self.db.execute('SELECT id,x,y FROM nodes'):
                self.db.execute('UPDATE nodes SET cell_x=?,cell_y=? WHERE id=?',
                                (math.floor(row['x']/1000), math.floor(row['y']/1000), row['id']))
            order = 'cell_x,cell_y,ordinal'
        def flush():
            self.db.executemany(f'UPDATE {table} SET page=? WHERE id=?', ((page_id, i) for i in identities))
        for row in self.db.execute(f'SELECT * FROM {table} ORDER BY {order}'):
            value = build(row, True)
            if not _page_fits(kind, [value]):
                raise ValueError('单条路由记录无法放入计算页，发布已停止')
            if records and (len(records) == MAX_PAGE_RECORDS or
                            not _page_fits(kind, [*records, value])):
                flush()
                page_id += 1
                records, identities = [], []
            records.append(value)
            identities.append(row['id'])
        if records:
            flush()
        if page_id > MAX_SAFE_ID:
            raise ValueError('路由页编号超过协议整数范围')

    def _write_pages(self, kind):
        table, build = ('nodes', self._topology) if kind == 'topology' else ('edges', self._geometry)
        for page in self.db.execute(f'SELECT DISTINCT page FROM {table} ORDER BY page'):
            records = [build(row) for row in self.db.execute(f'SELECT * FROM {table} WHERE page=? ORDER BY id', (page[0],))]
            payload = _page(kind, page[0], records)
            if len(payload) > MAX_PAGE_BYTES or not records:
                raise ValueError('路由页大小与预分配不一致')
            self.db.execute('INSERT INTO pages VALUES(?,?,?)', (kind, page[0], payload))

    def _write_spatial(self):
        page_id = 0
        for cell in self.db.execute('SELECT DISTINCT x,y FROM cells ORDER BY x,y'):
            records, ordinal = [], 0
            for edge in self.db.execute('SELECT e.id,e.page FROM cells c JOIN edges e ON e.id=c.edge '
                                        'WHERE c.x=? AND c.y=? ORDER BY e.id', tuple(cell)):
                records.append({'id': edge['id'], 'page': edge['page']})
                if len(records) == MAX_PAGE_RECORDS:
                    page_id += 1
                    self._spatial_page(cell, ordinal, page_id, records)
                    records, ordinal = [], ordinal + 1
            if records:
                page_id += 1
                self._spatial_page(cell, ordinal, page_id, records)

    def _spatial_page(self, cell, ordinal, page_id, records):
        payload = _page('spatial', page_id, records)
        if len(payload) > MAX_PAGE_BYTES:
            raise ValueError('空间索引页超过预算')
        self.db.execute('INSERT INTO pages VALUES(?,?,?)', ('spatial', page_id, payload))
        self.db.execute('INSERT INTO spatial VALUES(?,?,?,?)', (*cell, ordinal, page_id))

    def _metadata(self):
        h = self.header
        origin_key = 'originWgs84' if 'originWgs84' in h else 'originBd09'
        header = {k: deepcopy(h[k]) for k in ('schemaVersion', 'synthetic', 'regionId', origin_key,
            'supportedCenterBoundsMeters', 'supportedCenterPolygonMeters', 'publicWalkableAreasMeters',
            'serviceCategories', 'selectionSource', 'originEdgeId') if k in h}
        header['facilities'] = []  # Explicit facilities have their own indexed rows.
        if h.get('selectionSource') == 'network-path-extent':
            header['supportedCenterBoundsMeters'] = dict(zip(('minX','maxX','minY','maxY'), self.bounds))
        graph_role = 'graphCatalog' if self.manifest.get('packageSchemaVersion') == 2 else 'network'
        assets = {role: path for role, path in self.manifest['files'].items()
                  if role in ('context', 'alignment', 'pois', graph_role)}
        compact_manifest = {key: deepcopy(self.manifest[key]) for key in
                            ('id', 'name', 'version', 'packageSchemaVersion', 'source', 'status')
                            if key in self.manifest}
        compact_manifest.update(files=assets, sha256={role: self.manifest['sha256'][role] for role in assets})
        poi_document = None
        if 'pois' in assets:
            from .region_pois import validate_poi_snapshot
            raw = self.files[assets['pois']]
            if digest(raw) != self.manifest['sha256']['pois']:
                raise ValueError('源地点文件校验失败')
            poi_document = validate_poi_snapshot(json.loads(raw), {
                'regionId': self.manifest['id'], origin_key: h[origin_key],
                'coordType': 'wgs84ll' if origin_key == 'originWgs84' else 'bd09ll'})
        content_hash = hashlib.sha256()
        for row in self.db.execute('SELECT kind,page,payload FROM pages ORDER BY kind,page'):
            content_hash.update(encode([row['kind'], row['page'], digest(bytes(row['payload']))]))
        padding = self.max_shared_width / 2
        spatial_bounds = [self.bounds[0]-padding, self.bounds[1]+padding,
                          self.bounds[2]-padding, self.bounds[3]+padding]
        result = {'formatVersion': 1, 'modelVersion': ROUTING_MODEL_VERSION,
            'regionId': self.manifest['id'], 'packageVersionId': self.version_id,
            'sourceGraphRevision': self.source_revision, 'cellMeters': CELL_METERS,
            'maxPageBytes': MAX_PAGE_BYTES, 'maxSharedWidthMeters': self.max_shared_width,
            'synthetic': h.get('synthetic') is True, origin_key: h[origin_key],
            'heuristicRatio': self.heuristic_ratio, 'header': header, 'manifest': compact_manifest,
            'pagesSha256': content_hash.hexdigest(),
            'spatialBoundsMeters': dict(zip(('minX','maxX','minY','maxY'), spatial_bounds)),
            'facilityCount': len(h.get('facilities', [])),
            'poiCount': len(poi_document['items']) if poi_document else 0,
            'poiMetadata': ({key: value for key, value in poi_document.items() if key != 'items'}
                            if poi_document is not None else None),
            'boundsMeters': dict(zip(('minX','maxX','minY','maxY'), self.bounds))}
        for kind, table in (('node', 'nodes'), ('edge', 'edges')):
            count = self.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            if not 0 < count <= MAX_SAFE_ID:
                raise ValueError('路由记录数不在协议范围内')
            result[kind + 'Count'] = count
        for kind in ('topology', 'geometry', 'spatial'):
            result[kind + 'PageCount'] = self.db.execute('SELECT COUNT(*) FROM pages WHERE kind=?', (kind,)).fetchone()[0]
        return result

    def write(self, cursor):
        identity = (self.manifest['id'], self.version_id, ROUTING_MODEL_VERSION)
        checksum = digest(self.metadata_bytes)
        cursor.execute('SELECT ready,metadata_sha256 FROM region_routing_models '
                       'WHERE region_id=%s AND version_id=%s AND model_version=%s', identity)
        old = cursor.fetchone()
        if old:
            if not old['ready'] or old['metadata_sha256'] != checksum:
                raise ValueError('既有路由模型未就绪或内容冲突；不能覆盖不可变模型')
            return
        cursor.execute('INSERT INTO region_routing_models '
            '(region_id,version_id,model_version,ready,metadata_bytes,metadata_sha256) VALUES(%s,%s,%s,FALSE,%s,%s)',
            (*identity, self.metadata_bytes, checksum))
        for row in self.db.execute('SELECT kind,page,payload FROM pages ORDER BY kind,page'):
            payload = bytes(row['payload'])
            cursor.execute('INSERT INTO region_routing_pages '
                '(region_id,version_id,model_version,kind,page_id,payload_bytes,sha256,payload) '
                'VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
                (*identity, row['kind'], row['page'], len(payload), digest(payload), payload))
        for row in self.db.execute('SELECT x,y,ordinal,page FROM spatial ORDER BY x,y,ordinal'):
            cursor.execute('INSERT INTO region_routing_cells '
                '(region_id,version_id,model_version,cell_x,cell_y,page_no,page_id) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (*identity, *row))
        bounds = self.metadata['spatialBoundsMeters']
        for x in range(math.floor(bounds['minX']/CELL_METERS), math.floor(bounds['maxX']/CELL_METERS)+1):
            for y in range(math.floor(bounds['minY']/CELL_METERS), math.floor(bounds['maxY']/CELL_METERS)+1):
                count = self.db.execute('SELECT COUNT(*) FROM spatial WHERE x=? AND y=?', (x, y)).fetchone()[0]
                cursor.execute('INSERT INTO region_routing_cell_headers '
                    '(region_id,version_id,model_version,cell_x,cell_y,page_count) VALUES(%s,%s,%s,%s,%s,%s)',
                    (*identity, x, y, count))
        for row in self.db.execute('SELECT sid,id,page FROM edges ORDER BY id'):
            sid = row['sid'].encode('utf-8')
            cursor.execute('INSERT INTO region_routing_edges '
                '(region_id,version_id,model_version,source_id_sha256,source_id,edge_id,page_id) '
                'VALUES(%s,%s,%s,%s,%s,%s,%s)', (*identity, digest(sid), sid, row['id'], row['page']))
        for facility in self.header.get('facilities', []):
            payload = encode(facility)
            if len(payload) > MAX_PAGE_BYTES:
                raise ValueError('单设施入口记录超过路由页预算')
            cursor.execute('INSERT INTO region_routing_facilities '
                '(region_id,version_id,model_version,source_id_sha256,payload_bytes,sha256,payload) '
                'VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (*identity, digest(facility['id'].encode('utf-8')), len(payload), digest(payload), payload))
        cursor.execute('UPDATE region_routing_models SET ready=TRUE '
                       'WHERE region_id=%s AND version_id=%s AND model_version=%s', identity)


@contextmanager
def prepare_routing_model(manifest, files, version_id):
    with TemporaryDirectory(prefix='livingcircle-routing-') as directory:
        build = RoutingModelBuild.__new__(RoutingModelBuild)
        try:
            build.__init__(directory, manifest, files, version_id)
            yield build
        finally:
            if hasattr(build, 'db'):
                build.db.close()
