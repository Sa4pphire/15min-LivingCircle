"""Immutable local graph chunks; warm requests read only selected grid cells.

Legacy preparation reads the source JSON once; native catalogs need no source
JSON. Stores retain only the header and chunk directory, never the complete graph.
Edges and their endpoint nodes
are copied whole into every intersecting 1 km cell; source order is restored on
load so nearest-side ties do not change. Bounds are a conservative read filter,
not a change to graph geometry or a claim about real-world coverage.
"""
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from .walking_types import normalize_graph
from .route_components import edge_component_ordinals
from .graph_limits import (CHUNK_GRAPH_LIMITS, ENGINE_GRAPH_LIMITS, MAX_GRAPH_CATALOG_BYTES,
                           MAX_GRAPH_CHUNK_BYTES, GraphLimitExceeded,
                           GraphReadLimits, check_graph_counts,
                           check_read_budget, read_bounded)

FORMAT_VERSION = 1
CELL_METERS = 1000
_CACHE_CAPACITY = 8
_stores: OrderedDict = OrderedDict()
_prepare_lock = Lock()


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _point(value):
    return isinstance(value, list) and len(value) == 2 and all(map(_finite, value))


def _bounds(value):
    keys = ('minX', 'maxX', 'minY', 'maxY')
    if (not isinstance(value, dict) or any(not _finite(value.get(k)) for k in keys)
            or value['minX'] > value['maxX'] or value['minY'] > value['maxY']):
        raise ValueError('空间图查询范围无效')
    return {key: value[key] for key in keys}


def _cells(bounds):
    for x in range(math.floor(bounds['minX'] / CELL_METERS),
                   math.floor(bounds['maxX'] / CELL_METERS) + 1):
        for y in range(math.floor(bounds['minY'] / CELL_METERS),
                       math.floor(bounds['maxY'] / CELL_METERS) + 1):
            yield f'{x}_{y}'


def _extent(points):
    return {'minX': min(p[0] for p in points), 'maxX': max(p[0] for p in points),
            'minY': min(p[1] for p in points), 'maxY': max(p[1] for p in points)}


def _encode(document):
    return json.dumps(document, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _validated_graph(raw, *, allow_empty=False):
    return _validate_graph_records(json.loads(raw), allow_empty=allow_empty)


def _validate_graph_records(graph, *, allow_empty=False):
    if (not isinstance(graph, dict) or graph.get('schemaVersion') != 2
            or not isinstance(graph.get('nodes'), list)
            or not isinstance(graph.get('edges'), list)
            or (not allow_empty and (not graph['nodes'] or not graph['edges']))):
        raise ValueError('空间图源文件需要非空 v2 节点和道路')
    if any(not isinstance(edge, dict) for edge in graph['edges']):
        raise ValueError('空间图道路必须为对象')
    graph = normalize_graph(graph)
    nodes, edge_ids = {}, set()
    for position, node in enumerate(graph['nodes']):
        if (not isinstance(node, dict) or not isinstance(node.get('id'), str)
                or not node['id'] or node['id'] in nodes
                or not all(_finite(node.get(k)) for k in ('xMeters', 'yMeters'))):
            raise ValueError('空间图节点标识或坐标无效')
        nodes[node['id']] = (position, node)
    for edge in graph['edges']:
        identity, path = edge.get('id'), edge.get('pathMeters')
        if (not isinstance(identity, str) or not identity or identity in edge_ids
                or not isinstance(edge.get('from'), str) or not isinstance(edge.get('to'), str)
                or edge['from'] not in nodes or edge['to'] not in nodes
                or edge['from'] == edge['to'] or edge.get('kind') not in ('walkway', 'turn', 'crossing')
                or not isinstance(path, list) or len(path) < 2 or not all(map(_point, path))):
            raise ValueError('空间图道路标识、端点引用或折线无效')
        edge_ids.add(identity)
        for role, point in (('from', path[0]), ('to', path[-1])):
            node = nodes[edge[role]][1]
            if math.dist(point, [node['xMeters'], node['yMeters']]) > 1e-6:
                raise ValueError('空间图道路折线与端点不一致')
        length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        if not _finite(length) or length <= 1e-8:
            raise ValueError('空间图道路长度必须为正')
        shared = edge.get('accessMode') == 'shared'
        width = edge.get('widthMeters', 0)
        if (not _finite(width) or (width <= 0 if shared else width != 0)
                or ('waitSeconds' in edge and (edge['kind'] != 'crossing'
                    or not _finite(edge['waitSeconds']) or edge['waitSeconds'] < 0))):
            raise ValueError('空间图道路宽度或过街等待无效')
    return graph, nodes


def _digest_text(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def validate_catalog(document, source_revision=None, *, require_files=True):
    """Validate a light catalog; never read or assemble its graph chunks.

    File caches and native packages use filenames. SQL read models use the same
    cell/hash metadata but need no filename. Optional counts keep old v1 caches
    readable; when present they are checked against the actual chunk records.
    """
    if (not isinstance(document, dict) or document.get('formatVersion') != FORMAT_VERSION
            or document.get('cellMeters') != CELL_METERS
            or not _digest_text(document.get('sourceRevision'))
            or (source_revision is not None and document['sourceRevision'] != source_revision)
            or not isinstance(document.get('header'), dict)
            or document['header'].get('schemaVersion') != 2
            or 'nodes' in document['header'] or 'edges' in document['header']
            or not isinstance(document.get('chunks'), dict) or not document['chunks']
            or any(type(document.get(k)) is not int or document[k] <= 0
                   for k in ('nodeCount', 'edgeCount'))):
        raise ValueError('空间图目录无效或版本不一致')
    for cell, entry in document['chunks'].items():
        try:
            x, y = map(int, cell.split('_'))
        except (AttributeError, TypeError, ValueError):
            raise ValueError('空间图网格标识无效') from None
        if (cell != f'{x}_{y}' or not isinstance(entry, dict)
                or (require_files and entry.get('file') != f'{cell}.json')
                or not _digest_text(entry.get('sha256'))
                or any(key in entry and (type(entry[key]) is not int or entry[key] < minimum)
                       for key, minimum in (('bytes', 1), ('nodeCount', 0), ('edgeCount', 0)))):
            raise ValueError('空间图分块目录无效')
    if (not _finite(document.get('maxSharedWidthMeters'))
            or document['maxSharedWidthMeters'] < 0):
        raise ValueError('空间图共享道路最大宽度无效')
    labels = document.get('edgeComponents')
    if labels is not None and (not isinstance(labels, list) or len(labels) != document['edgeCount']
                               or any(type(label) is not int or not 0 <= label <= i
                                      for i, label in enumerate(labels))):
        raise ValueError('图目录的道路连通分量索引无效')
    _bounds(document.get('sourceBoundsMeters'))
    return document


def decode_graph_chunk(raw, cell, source_revision, expected_entry):
    """Check one complete chunk before its records can join a request graph."""
    if len(raw) > MAX_GRAPH_CHUNK_BYTES:
        raise GraphLimitExceeded('单个图块超过 20,000,000 字节上限')
    if (_sha(raw) != expected_entry['sha256']
            or ('bytes' in expected_entry and len(raw) != expected_entry['bytes'])):
        raise ValueError(f'空间图分块校验和或大小不一致: {cell}')
    chunk = json.loads(raw)
    if (not isinstance(chunk, dict) or chunk.get('formatVersion') != FORMAT_VERSION
            or chunk.get('sourceRevision') != source_revision or chunk.get('cell') != cell):
        raise ValueError(f'空间图分块版本无效: {cell}')
    if any(not isinstance(chunk.get(key), list) for key in ('nodes', 'edges')):
        raise ValueError(f'空间图分块缺少节点或道路数组: {cell}')
    check_graph_counts(len(chunk['nodes']), len(chunk['edges']), CHUNK_GRAPH_LIMITS)
    records = {}
    for key in ('nodes', 'edges'):
        ordinals, identities = set(), set()
        records[key] = []
        for row in chunk[key]:
            if (not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                    or row[0] < 0 or row[0] in ordinals or not isinstance(row[1], dict)
                    or not isinstance(row[1].get('id'), str) or not row[1]['id']
                    or row[1]['id'] in identities):
                raise ValueError(f'空间图分块记录或顺序无效: {cell}')
            ordinals.add(row[0])
            identities.add(row[1]['id'])
            records[key].append(row[1])
        count_key = 'nodeCount' if key == 'nodes' else 'edgeCount'
        if count_key in expected_entry and len(records[key]) != expected_entry[count_key]:
            raise ValueError(f'空间图分块数量不一致: {cell}')
    # Includes endpoint/geometry checks, also for isolated-node chunks. Keep the
    # original records and ordinals: normalizing here must not change identity.
    _validate_graph_records({'schemaVersion': 2, **records}, allow_empty=True)
    return chunk


class GraphAssembler:
    """Deduplicate whole edges while retaining deterministic source ordering."""

    def __init__(self, header, *, limits=None):
        self._header, self.limits = header, limits
        self._records = {'nodes': {}, 'edges': {}}
        self._ordinals = {'nodes': {}, 'edges': {}}
        self.read_bytes = 0
        self.loaded_chunk_count = 0

    @property
    def node_count(self):
        return len(self._records['nodes'])

    @property
    def edge_count(self):
        return len(self._records['edges'])

    def add_chunk(self, chunk, *, read_bytes):
        if type(read_bytes) is not int or read_bytes < 0:
            raise ValueError('图块读取字节数必须为非负整数')
        check_read_budget(self.read_bytes + read_bytes, self.limits)
        self.read_bytes += read_bytes
        for key, target in self._records.items():
            for position, item in chunk[key]:
                identity = item['id']
                prior = target.get(identity)
                if prior is not None and prior != (position, item):
                    raise ValueError(f'空间图跨块记录冲突: {identity}')
                prior_id = self._ordinals[key].get(position)
                if prior_id is not None and prior_id != identity:
                    raise ValueError(f'空间图跨块顺序冲突: {position}')
                if prior is None:
                    check_graph_counts(self.node_count + (key == 'nodes'),
                                       self.edge_count + (key == 'edges'), self.limits)
                    target[identity] = (position, item)
                    self._ordinals[key][position] = identity
        self.loaded_chunk_count += 1

    def build_graph(self):
        return {**deepcopy(self._header), **{
            key: [item for _, item in sorted(records.values(), key=lambda row: row[0])]
            for key, records in self._records.items()}}


class SpatialGraphStore:
    """An immutable catalog; source identity and published graph identity differ."""

    def __init__(self, directory: Path, revision: str, *, _catalog_bytes=None,
                 _graph_revision=None):
        self.directory = Path(directory).resolve()
        raw = (_catalog_bytes if _catalog_bytes is not None else
               read_bounded(self.directory / 'manifest.json', MAX_GRAPH_CATALOG_BYTES))
        manifest = validate_catalog(json.loads(raw), revision)
        self.source_revision = manifest['sourceRevision']
        self.revision = _graph_revision or self.source_revision
        self.node_count, self.edge_count = manifest['nodeCount'], manifest['edgeCount']
        self.edge_components = manifest.get('edgeComponents')
        self.max_shared_width_meters = manifest['maxSharedWidthMeters']
        self._bounds = _bounds(manifest['sourceBoundsMeters'])
        self._header, self._chunks = manifest['header'], manifest['chunks']

    @property
    def header(self):
        return deepcopy(self._header)

    @property
    def bounds_meters(self):
        return dict(self._bounds)

    @property
    def chunk_catalog(self):
        return deepcopy(self._chunks)

    def load_bounds(self, bounds: dict, *, limits=ENGINE_GRAPH_LIMITS) -> tuple[dict, dict]:
        query = _bounds(bounds)
        return self._load([cell for cell in _cells(query) if cell in self._chunks], query, limits)

    def load_all(self, *, limits=None) -> tuple[dict, dict]:
        """Explicit full materialization; online callers must pass a budget."""
        return self._load(list(self._chunks), None, limits)

    def read_cell(self, cell):
        """Read one published navigation cell, with full edges and source ordinals."""
        if cell not in self._chunks:
            return None
        return self._read_chunk(cell, MAX_GRAPH_CHUNK_BYTES)[0]

    def _read_chunk(self, cell, maximum):
        entry = self._chunks[cell]
        path = (self.directory / entry['file']).resolve()
        if not path.is_relative_to(self.directory):
            raise ValueError('图块文件必须位于图目录内')
        raw = read_bounded(path, maximum)
        return decode_graph_chunk(raw, cell, self.source_revision, entry), len(raw)

    def _load(self, cells, query, limits):
        check_read_budget(sum(self._chunks[cell].get('bytes', 0) for cell in cells), limits)
        assembled = GraphAssembler(self._header, limits=limits)
        for cell in cells:
            maximum = MAX_GRAPH_CHUNK_BYTES
            if limits is not None:
                maximum = min(maximum, limits.max_read_bytes - assembled.read_bytes)
            chunk, size = self._read_chunk(cell, maximum)
            assembled.add_chunk(chunk, read_bytes=size)
        graph = assembled.build_graph()
        stats = {'loadedNodeCount': assembled.node_count, 'loadedEdgeCount': assembled.edge_count,
                 'sourceNodeCount': self.node_count, 'sourceEdgeCount': self.edge_count,
                 'loadedChunkCount': len(cells), 'totalChunkCount': len(self._chunks),
                 'readBytes': assembled.read_bytes, 'queryBoundsMeters': deepcopy(query)}
        if query is None and (assembled.node_count != self.node_count or assembled.edge_count != self.edge_count):
            raise ValueError('空间图完整读取的节点/边数量与清单不一致')
        return graph, stats


def open_native_graph(catalog_path: Path, expected_catalog_sha: str) -> SpatialGraphStore:
    """Open a published chunk catalog without requiring a monolithic network.json."""
    path = Path(catalog_path).resolve()
    raw = read_bounded(path, MAX_GRAPH_CATALOG_BYTES)
    if not _digest_text(expected_catalog_sha) or _sha(raw) != expected_catalog_sha:
        raise ValueError('原生图目录校验和不一致')
    catalog = validate_catalog(json.loads(raw))
    return SpatialGraphStore(path.parent, catalog['sourceRevision'],
                             _catalog_bytes=raw, _graph_revision=expected_catalog_sha)


def _export(raw: bytes, revision: str, cache_dir: Path) -> SpatialGraphStore:
    target = cache_dir / f'v{FORMAT_VERSION}-{revision}'
    if target.exists():
        store = SpatialGraphStore(target, revision)
        # A previously exported v1 cache can reuse its immutable cells.
        if store.edge_components is None and store._header.get('synthetic') is True:
            store.edge_components = edge_component_ordinals(json.loads(raw)['edges'])
        return store
    graph, nodes = _validated_graph(raw)
    header = {k: value for k, value in graph.items() if k not in ('nodes', 'edges')}
    source_bounds = _extent([point for edge in graph['edges'] for point in edge['pathMeters']])
    # Only authoring workspaces expand line-like extents, matching network_bounds.
    if graph.get('authoringWorkspace'):
        for low, high in (('minX', 'maxX'), ('minY', 'maxY')):
            if source_bounds[high] - source_bounds[low] < 1:
                middle = (source_bounds[high] + source_bounds[low]) / 2
                source_bounds[low], source_bounds[high] = middle - 0.5, middle + 0.5
    if graph.get('selectionSource') == 'network-path-extent':
        header['supportedCenterBoundsMeters'] = source_bounds
    groups, used_nodes = {}, set()
    for position, edge in enumerate(graph['edges']):
        used_nodes.update((edge['from'], edge['to']))
        for cell in _cells(_extent(edge['pathMeters'])):
            group = groups.setdefault(cell, {'nodes': set(), 'edges': []})
            group['edges'].append(position)
            group['nodes'].update((edge['from'], edge['to']))
    for identity, (_, node) in nodes.items():
        if identity not in used_nodes:
            cell = f"{math.floor(node['xMeters'] / CELL_METERS)}_{math.floor(node['yMeters'] / CELL_METERS)}"
            groups.setdefault(cell, {'nodes': set(), 'edges': []})['nodes'].add(identity)
    manifest = {'formatVersion': FORMAT_VERSION, 'cellMeters': CELL_METERS,
                'sourceRevision': revision, 'header': header, 'sourceBoundsMeters': source_bounds,
                'nodeCount': len(graph['nodes']), 'edgeCount': len(graph['edges']),
                'maxSharedWidthMeters': max((edge['widthMeters'] for edge in graph['edges']
                                            if edge.get('accessMode') == 'shared'), default=0),
                'chunks': {}}
    cache_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.spatial-graph-', dir=cache_dir) as temporary:
        staging = Path(temporary)
        for cell, group in sorted(groups.items()):
            chunk = {'formatVersion': FORMAT_VERSION, 'sourceRevision': revision, 'cell': cell,
                     'nodes': sorted((nodes[identity] for identity in group['nodes']), key=lambda row: row[0]),
                     'edges': [(position, graph['edges'][position]) for position in group['edges']]}
            content = _encode(chunk)
            decode_graph_chunk(content, cell, revision, {'sha256': _sha(content)})
            filename = f'{cell}.json'
            (staging / filename).write_bytes(content)
            manifest['chunks'][cell] = {'file': filename, 'sha256': _sha(content),
                                        'bytes': len(content), 'nodeCount': len(chunk['nodes']),
                                        'edgeCount': len(chunk['edges'])}
        if graph.get('synthetic') is True:
            manifest['edgeComponents'] = edge_component_ordinals(graph['edges'])
        catalog_raw = _encode(manifest)
        if len(catalog_raw) > MAX_GRAPH_CATALOG_BYTES and 'edgeComponents' in manifest:
            # This acceleration index is optional in a v1 catalog.
            del manifest['edgeComponents']
            catalog_raw = _encode(manifest)
        if len(catalog_raw) > MAX_GRAPH_CATALOG_BYTES:
            raise GraphLimitExceeded('空间图目录超过 20,000,000 字节上限')
        (staging / 'manifest.json').write_bytes(catalog_raw)
        try:
            os.rename(staging, target)
        except OSError:
            if not target.is_dir():
                raise
            # Another process may have published the same immutable revision.
            # Its complete manifest must validate; corrupt caches are never replaced.
    return SpatialGraphStore(target, revision)


def prepare_spatial_graph(network_path: Path, cache_dir: Path) -> SpatialGraphStore:
    """Prepare/reuse chunks by source stat and raw-byte SHA; no full graph is cached."""
    path, cache = Path(network_path).resolve(), Path(cache_dir).resolve()
    with _prepare_lock:
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        key = (str(path), str(cache), *signature)
        if key in _stores:
            _stores.move_to_end(key)
            return _stores[key]
        raw = path.read_bytes()
        after = path.stat()
        if signature != (after.st_mtime_ns, after.st_ctime_ns, after.st_size):
            raise ValueError('空间图准备期间源文件发生变化，请重新请求')
        store = _export(raw, _sha(raw), cache)
        _stores[key] = store
        while len(_stores) > _CACHE_CAPACITY:
            _stores.popitem(last=False)
        return store


def export_spatial_graph(network_path: Path, cache_dir: Path) -> SpatialGraphStore:
    """Offline-export entry point; uses exactly the runtime format and validation."""
    return prepare_spatial_graph(network_path, cache_dir)
