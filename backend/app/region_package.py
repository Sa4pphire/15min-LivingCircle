"""Region packages share one walking graph, map frame and authoring source.

The graph's paths define the supported extent. No selection-boundary file is
required. An extent is a data limit, not evidence of complete real-world access.
"""
from dataclasses import dataclass
from functools import cached_property
import hashlib
import json
import math
import re
from pathlib import Path

from .settings import REPO_ROOT, settings


def network_bounds(graph: dict) -> dict[str, float]:
    points = [point for edge in graph['edges'] for point in edge.get('pathMeters', [])]
    if not points:
        if graph.get('authoringWorkspace') is True:
            bounds = graph.get('draftBoundsMeters', {})
            if (set(bounds) == {'minX', 'maxX', 'minY', 'maxY'} and
                    all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) for v in bounds.values()) and
                    bounds['minX'] < bounds['maxX'] and bounds['minY'] < bounds['maxY']):
                return dict(bounds)
        raise ValueError('区域路网没有可显示的路径')
    if any(not isinstance(p, list) or len(p) != 2 or
           any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in p) for p in points):
        raise ValueError('区域路网路径坐标无效')
    bounds = {'minX': min(p[0] for p in points), 'maxX': max(p[0] for p in points),
              'minY': min(p[1] for p in points), 'maxY': max(p[1] for p in points)}
    if graph.get('authoringWorkspace'):
        for low, high in (('minX','maxX'),('minY','maxY')):
            if bounds[high]-bounds[low] < 1:
                midpoint = (bounds[low]+bounds[high])/2
                bounds[low], bounds[high] = midpoint-0.5, midpoint+0.5
    return bounds


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class RegionPackage:
    root: Path
    manifest: dict
    storage_backend: str = 'file'
    storage_version: str | None = None

    @property
    def is_chunked(self) -> bool:
        return self.manifest.get('packageSchemaVersion') == 2

    @property
    def graph_asset_key(self) -> str:
        return 'graphCatalog' if self.is_chunked else 'network'

    @property
    def preflight_asset_keys(self) -> tuple[str, ...]:
        """Assets needed to open an online context, excluding v2 authoring copies."""
        return tuple(key for key in self.manifest['files'] if not self.is_chunked
                     or key in ('graphCatalog', 'context', 'alignment', 'pois'))

    @cached_property
    def graph_store(self):
        """Open one graph revision; v2 opens its catalog without reading chunks."""
        from .spatial_graph import open_native_graph, prepare_spatial_graph
        if self.is_chunked:
            return open_native_graph(self.file('graphCatalog'),
                                     self.manifest['sha256']['graphCatalog'])
        return prepare_spatial_graph(self.file('network'),
                                     Path(settings.analysis_cache_dir) / 'spatial-graphs')

    def graph_header(self) -> dict:
        if self.is_chunked:
            return self.graph_store.header
        return {key: value for key, value in self.graph().items()
                if key not in ('nodes', 'edges')}

    def graph_description(self) -> dict:
        """Metadata only for native chunks; never turn a catalog query into load_all."""
        if self.is_chunked:
            store = self.graph_store
            return {'header': store.header, 'boundsMeters': store.bounds_meters,
                    'nodeCount': store.node_count, 'edgeCount': store.edge_count,
                    'revision': store.revision}
        graph = self.graph()
        return {'header': {key: value for key, value in graph.items()
                           if key not in ('nodes', 'edges')},
                'boundsMeters': network_bounds(graph), 'nodeCount': len(graph['nodes']),
                'edgeCount': len(graph['edges']), 'revision': self.revision}

    def read_asset(self, key: str) -> bytes:
        return self.file(key).read_bytes()

    @property
    def data_version(self) -> str:
        return self.storage_version or sha256(self.root / 'manifest.json')

    @property
    def revision(self) -> str:
        return self.graph_store.revision if self.is_chunked else sha256(self.file('network'))

    @property
    def source_label(self) -> str:
        return self.manifest['files'][self.graph_asset_key]

    def file(self, key: str, *, require_exists: bool = True) -> Path:
        relative = self.manifest['files'].get(key)
        if not isinstance(relative, str) or not relative:
            raise ValueError(f'区域包缺少文件: {key}')
        path = (self.root / relative).resolve()
        if Path(relative).is_absolute() or not path.is_relative_to(self.root.resolve()):
            raise ValueError('区域文件必须位于区域包目录内')
        if path.suffix.lower() != '.json':
            raise ValueError('区域包数据文件必须为 JSON')
        if require_exists and not path.is_file():
            raise ValueError(f'区域文件不存在: {key}')
        return path

    def graph(self) -> dict:
        # Complete materialization is explicit (offline export/inspection), never
        # the implementation of v2 public_metadata or graph_header.
        if self.is_chunked:
            return self.graph_store.load_all(limits=None)[0]
        graph = json.loads(self.file('network').read_text(encoding='utf-8'))
        draft = self.manifest.get('status') == 'draft' and graph.get('authoringWorkspace') is True
        if (graph.get('schemaVersion') != 2 or not isinstance(graph.get('nodes'), list) or
                not isinstance(graph.get('edges'), list) or
                (not draft and (not graph['nodes'] or not graph['edges']))):
            raise ValueError('区域包需要 v2 步行路网')
        return graph

    def public_metadata(self, *, asset_base: str = '/api/v1/region/assets') -> dict:
        description = self.graph_description()
        graph, bounds = description['header'], description['boundsMeters']
        origin_key = 'originWgs84' if 'originWgs84' in graph else 'originBd09'
        origin = graph.get(origin_key)
        if not isinstance(origin, dict) or not all(
                not isinstance(origin.get(k), bool) and
                isinstance(origin.get(k), (int, float)) and math.isfinite(origin[k])
                for k in ('lng', 'lat')):
            raise ValueError('当前区域包需要明确的地理坐标原点')
        if not (-180 <= origin['lng'] <= 180 and -85 < origin['lat'] < 85):
            raise ValueError('区域原点超出支持的地理坐标范围')
        revision = description['revision']
        version = self.data_version
        version_base = f"/api/v1/regions/{self.manifest['id']}/versions/{version}"
        if not asset_base.startswith('/api/v1/network-editor'):
            asset_base = version_base + '/assets'
        assets = {key: f'{asset_base}/{key}?v={sha256(self.file(key))}'
                  for key in ('context', 'alignment', 'pois') if key in self.manifest['files']}
        from .region_pois import read_region_pois
        pois = read_region_pois(self)
        return {'id': self.manifest['id'], 'name': self.manifest['name'],
                'storageBackend': self.storage_backend,
                'packageVersionId': version,
                'packageSchemaVersion': self.manifest['packageSchemaVersion'],
                'graphStorage': 'chunks' if self.is_chunked else 'single_file',
                'editable': not self.is_chunked,
                'source': self.manifest.get('source', {}),
                'version': self.manifest['version'], 'revision': revision,
                'synthetic': graph.get('synthetic', False),
                origin_key: [origin['lng'], origin['lat']],
                'geographicCoordType': 'wgs84ll' if origin_key == 'originWgs84' else 'bd09ll',
                'status': self.manifest.get('status', 'ready'),
                'authoringWorkspace': graph.get('authoringWorkspace', False),
                'workspaceBoundsMeters': graph.get('draftBoundsMeters'),
                'engineAxis': 'east-north', 'displayAxis': 'east-south',
                'boundsMeters': bounds, 'selectionSource': 'network-path-extent',
                'nodeCount': description['nodeCount'], 'edgeCount': description['edgeCount'],
                'poiCount': len(pois['items']) if pois is not None else 0,
                'poiSource': (pois or {}).get('source'),
                'poiDataSource': 'region_package' if pois is not None else 'runtime_cache',
                'poiQueryUrl': version_base + '/pois',
                'assets': assets,
                'coverageNotice': ('新区域草稿，请根据底图绘制步行通道。' if not description['edgeCount'] else
                    '范围由现有路网派生；边缘结果可能受数据截断影响，通行关系仍待核实。')}


def load_region(root: Path | None = None, *, verify: bool = True,
                verify_chunks: bool = True) -> RegionPackage:
    """Load v1/v2 assets; full verification checks native chunks one at a time.

    Online callers use verify_chunks=False to check only the catalog and runtime
    metadata, deferring chunks until selection and skipping authoring copies.
    The manifest still binds every asset hash into the package identity; online
    opening is not full-package acceptance. The offline default checks every
    asset and each chunk's structure/capacity without a global topology audit.
    """
    if root is None and settings.region_storage_backend == 'mysql':
        from .region_storage import stored_region
        return stored_region(settings.region_id)
    directory = root or (REPO_ROOT / 'data/regions' / settings.region_id)
    directory = directory.resolve()
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    if (not isinstance(manifest, dict) or manifest.get('packageSchemaVersion') not in (1, 2) or
            not isinstance(manifest.get('files'), dict) or
            not all(isinstance(manifest.get(k), str) and manifest[k]
                    for k in ('id', 'name', 'version'))):
        raise ValueError('区域包清单无效')
    region = RegionPackage(directory, manifest)
    if (not re.fullmatch(r'[a-z0-9_-]+', manifest['id']) or
            not re.fullmatch(r'\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?', manifest['version'])):
        raise ValueError('区域 ID 或版本格式无效')
    if region.is_chunked:
        if ('graphCatalog' not in manifest['files'] or 'network' in manifest['files']
                or manifest.get('status', 'ready') != 'ready'):
            raise ValueError('v2 区域包需要 graphCatalog，不能混用 network 或草稿状态')
    elif 'network' not in manifest['files'] or 'graphCatalog' in manifest['files']:
        raise ValueError('v1 区域包需要单文件 network')
    preflight_assets = set(region.preflight_asset_keys)
    for key in manifest['files']:
        if not isinstance(key, str):
            raise ValueError('区域资产角色必须为字符串')
        deferred_asset = region.is_chunked and not verify_chunks and key not in preflight_assets
        region.file(key, require_exists=not deferred_asset)
    if verify:
        hashes = manifest.get('sha256')
        if not isinstance(hashes, dict) or hashes.keys() != manifest['files'].keys():
            raise ValueError('区域清单必须提供全部数据文件的校验和')
        for key, expected in hashes.items():
            if (not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected)):
                raise ValueError(f'区域文件校验和格式无效: {key}')
            # Native chunks are checked below using a bounded read and the same
            # decoder as selected online chunks, instead of a second hash pass.
            if region.is_chunked and key.startswith('graphChunk_'):
                continue
            if region.is_chunked and not verify_chunks and key not in preflight_assets:
                continue
            if sha256(region.file(key)) != expected:
                raise ValueError(f'区域文件校验和不一致: {key}')
    if region.is_chunked:
        # The package inventory and catalog must describe the same assets even
        # when online reads defer the actual chunk I/O to the selected window.
        catalog_path = region.file('graphCatalog')
        store = region.graph_store
        if store.header.get('regionId', manifest['id']) != manifest['id']:
            raise ValueError('图目录的区域标识与区域包不一致')
        expected_roles = set()
        chunks = store.chunk_catalog
        for cell, entry in chunks.items():
            role = f'graphChunk_{cell}'
            expected_roles.add(role)
            if (role not in manifest['files'] or
                    region.file(role, require_exists=verify_chunks) != (catalog_path.parent / entry['file']).resolve() or
                    manifest.get('sha256', {}).get(role) != entry['sha256']):
                raise ValueError(f'区域包图块清单与图目录不一致: {cell}')
        if {key for key in manifest['files'] if key.startswith('graphChunk_')} != expected_roles:
            raise ValueError('区域包包含未被图目录声明的图块')
        if verify and verify_chunks:
            from .graph_limits import MAX_GRAPH_CHUNK_BYTES, read_bounded
            from .spatial_graph import decode_graph_chunk
            for cell, entry in chunks.items():
                decode_graph_chunk(
                    read_bounded(region.file(f'graphChunk_{cell}'), MAX_GRAPH_CHUNK_BYTES),
                    cell, store.source_revision, entry)
    if root is None and not region.is_chunked and settings.synthetic_network_path.resolve() != region.file('network'):
        raise ValueError('SYNTHETIC_NETWORK_PATH 与 REGION_ID 不一致，请移除旧路径覆盖')
    if 'pois' in manifest['files']:
        from .region_pois import read_region_pois
        read_region_pois(region)
    return region


def load_region_by_id(identity: str) -> RegionPackage:
    if not isinstance(identity, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,79}', identity):
        raise ValueError('区域标识无效')
    if settings.region_storage_backend == 'mysql':
        from .region_storage import stored_region
        return stored_region(identity)
    directory = REPO_ROOT / 'data/regions' / identity
    if not directory.resolve().is_relative_to((REPO_ROOT / 'data/regions').resolve()):
        raise ValueError('区域目录超出数据范围')
    region = load_region(directory, verify_chunks=False)
    if region.manifest['id'] != identity:
        raise ValueError('区域目录名与清单标识不一致')
    return region


def list_display_regions() -> dict:
    if settings.region_storage_backend == 'mysql':
        from .region_storage import stored_regions
        return {'items': [region.public_metadata(
                    asset_base=f"/api/v1/regions/{region.manifest['id']}/assets") |
                    {'displayReady': True} for region in stored_regions()],
                'defaultRegionId': settings.region_id}
    items = []
    directory = REPO_ROOT / 'data/regions'
    for path in sorted(directory.iterdir()) if directory.is_dir() else []:
        if not path.is_dir() or path.name.startswith('.'):
            continue
        try:
            metadata = load_region_by_id(path.name).public_metadata()
            item = {key: metadata[key] for key in ('id', 'name', 'version', 'nodeCount',
                    'edgeCount', 'boundsMeters', 'synthetic', 'status', 'geographicCoordType')}
            origin_key = 'originWgs84' if metadata['geographicCoordType'] == 'wgs84ll' else 'originBd09'
            item[origin_key] = metadata[origin_key]
            item['displayReady'] = metadata['nodeCount'] > 0 and metadata['edgeCount'] > 0
            if not item['displayReady']:
                item['unavailableReason'] = '路网尚未完成，请先在编辑器中绘制并保存。'
            items.append(item)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            items.append({'id': path.name, 'name': path.name, 'displayReady': False,
                          'error': str(exc), 'unavailableReason': '区域包数据异常，请在编辑器中检查。'})
    return {'items': items, 'defaultRegionId': settings.region_id}


def refresh_manifest(region: RegionPackage) -> None:
    if region.storage_backend != 'file':
        raise ValueError('数据库发布快照只读，请从本地区域包导入新版本')
    manifest = dict(region.manifest)
    graph = region.graph_header()
    if not region.is_chunked and graph.get('authoringWorkspace'):
        graph = region.graph()
        manifest['status'] = 'ready' if graph['edges'] else 'draft'
    manifest['sha256'] = {key: sha256(region.file(key)) for key in manifest['files']}
    temporary = region.root / 'manifest.json.tmp'
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(region.root / 'manifest.json')


def validate_region_center(center, region: RegionPackage | None = None) -> None:
    region = region or load_region(verify_chunks=False)
    if region.storage_backend == 'mysql':
        graph, bounds = region.graph_store.header, region.graph_store.bounds_meters
    else:
        description = region.graph_description()
        graph, bounds = description['header'], description['boundsMeters']
    origin_key = 'originWgs84' if 'originWgs84' in graph else 'originBd09'
    origin = graph[origin_key]
    if center.coordType == ('wgs84ll' if origin_key == 'originWgs84' else 'bd09ll'):
        point = [(center.lng - origin['lng']) * 111320 * math.cos(math.radians(origin['lat'])),
                 (center.lat - origin['lat']) * 111320]
    elif center.coordType == 'bd09ll' and origin_key == 'originWgs84':
        from .region_access import region_frame
        frame = region_frame(region, {'coordType': 'wgs84ll', 'originWgs84': origin})
        point = frame[0]([center.lng, center.lat]) if frame else None
    else:
        point = None
    if point is None or not (bounds['minX'] <= point[0] <= bounds['maxX'] and
                             bounds['minY'] <= point[1] <= bounds['maxY']):
        raise ValueError('起点超出现有路网数据范围')
