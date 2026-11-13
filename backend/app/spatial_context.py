"""Version-bound graph chunks, POI snapshots and calibration for analysis.

File lookups reuse small manifests and stat signatures. SQL keeps version-pinned
handles and reads graph chunks, POIs and calibration only when requested.
"""
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from threading import Lock

from .local_alignment import grid_frame_from_asset
from .region_package import RegionPackage, load_region
from .region_pois import search_poi_snapshot, validate_poi_snapshot
from .settings import REPO_ROOT, settings
from .spatial_graph import SpatialGraphStore, prepare_spatial_graph


_contexts: OrderedDict = OrderedDict()
_context_lock = Lock()
_CAPACITY = 8
_IDENTITY = re.compile(r'[a-z0-9][a-z0-9_-]{0,79}')


@dataclass(frozen=True)
class SpatialAnalysisContext:
    store: SpatialGraphStore
    network_path: Path | str
    region_id: str | None
    package_version_id: str | None
    source_metadata: dict
    _pois: dict | None
    _frame: tuple | None
    _snapshot: object | None = None

    def get_poi(self, uid):
        if self._snapshot is not None:
            return self._snapshot.get_poi(uid)
        if self._pois is None:
            return None
        return next((deepcopy(item) for item in self._pois['items'] if item['uid'] == uid), None)

    def search_pois(self, center, radius, categories, bounds=None):
        if self._snapshot is not None:
            return self._snapshot.search_pois(center, radius, categories, bounds=bounds)
        if self._pois is None:
            return None
        return search_poi_snapshot(self._pois, self.source_metadata, center, radius,
                                   categories, bounds=bounds,
                                   project_bd09=self._frame[0] if self._frame else None)

    def poi_frame(self):
        if self._snapshot is not None:
            return self._snapshot.poi_frame()
        return self._frame


def _read_document(path: Path) -> dict:
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict):
        raise ValueError(f'区域数据必须为 JSON 对象: {path.name}')
    return document


def _manifest_region(directory: Path, *, backend='file', version=None) -> RegionPackage:
    document = _read_document(directory / 'manifest.json')
    if (document.get('packageSchemaVersion') not in (1, 2)
            or not isinstance(document.get('files'), dict)
            or not isinstance(document.get('id'), str)
            or not _IDENTITY.fullmatch(document['id'])):
        raise ValueError('区域包清单的文件列表或标识无效')
    return RegionPackage(directory, document, backend, version)


def _select_source(identity, network_path):
    if identity is not None:
        if not isinstance(identity, str) or not _IDENTITY.fullmatch(identity):
            raise ValueError('区域标识无效')
        region = _manifest_region((REPO_ROOT / 'data/regions' / identity).resolve())
        if region.manifest['id'] != identity:
            raise ValueError('区域目录名与清单标识不一致')
        return region.file(region.graph_asset_key), region

    # A native package has no network.json to configure. REGION_ID is sufficient
    # for the default route; explicit legacy paths retain their existing meaning.
    default_directory = REPO_ROOT / 'data/regions' / settings.region_id
    if network_path is None and (default_directory / 'manifest.json').is_file():
        default_region = _manifest_region(default_directory)
        if default_region.is_chunked:
            return default_region.file('graphCatalog'), default_region

    path = Path(network_path if network_path is not None else settings.walking_network_path).resolve()
    # A legacy file is associated only when a package actually declares this file.
    for directory in path.parents:
        manifest_path = directory / 'manifest.json'
        # graph/manifest.json is the selected asset, not its containing package.
        if manifest_path == path or not manifest_path.is_file():
            continue
        manifest = _read_document(manifest_path)
        if manifest.get('packageSchemaVersion') not in (1, 2):
            continue
        files = manifest.get('files')
        chunked = manifest.get('packageSchemaVersion') == 2
        role = 'graphCatalog' if chunked else 'network'
        declared = files.get(role) if isinstance(files, dict) else None
        if isinstance(declared, str) and ((directory / declared).resolve() == path or
                (chunked and path == (directory / 'network.json').resolve())):
            region = _manifest_region(directory)
            return region.file(role), region
        break
    return path, None


def _stat_signature(path: Path):
    stat = path.stat()
    if not path.is_file():
        raise ValueError(f'区域数据不是文件: {path.name}')
    return str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _cache_key(path, region, alignment_path):
    files = [_stat_signature(path)]
    if region is not None:
        files.append(_stat_signature(region.root / 'manifest.json'))
        files.extend((key, *_stat_signature(region.file(key)))
                     for key in sorted(region.preflight_asset_keys))
    elif alignment_path is not None:
        files.append(_stat_signature(alignment_path))
    return (str(Path(settings.analysis_cache_dir).resolve()),
            region.manifest['id'] if region else None,
            region.storage_version if region else None, tuple(files))


def _source_metadata(store, path, region):
    header = store.header
    if 'localExperiment' in header:
        raise ValueError('局部实验路网只能通过独立 local-experiments 入口加载')
    if not store.node_count or not store.edge_count:
        raise ValueError('该区域尚无路网，请先在编辑器中保存步行通道')
    synthetic = header.get('synthetic') is True
    coord_type = 'wgs84ll' if synthetic and 'originWgs84' in header else 'bd09ll'
    origin_key = 'originWgs84' if coord_type == 'wgs84ll' else 'originBd09'
    origin = header.get(origin_key)
    if (not isinstance(origin, dict) or any(isinstance(origin.get(key), bool)
            or not isinstance(origin.get(key), (int, float)) or not math.isfinite(origin[key])
            for key in ('lng', 'lat')) or not -180 <= origin['lng'] <= 180
            or not -85 < origin['lat'] < 85):
        raise ValueError('空间图缺少有效的地理坐标原点')
    if region and header.get('regionId', region.manifest['id']) != region.manifest['id']:
        raise ValueError('区域路网标识与清单不一致')
    metadata = {'coordType': coord_type, origin_key: origin,
                'networkSource': 'synthetic' if synthetic else 'manual',
                'networkFile': path.name, 'networkRevision': store.revision,
                'networkNodeCount': store.node_count, 'networkEdgeCount': store.edge_count}
    if region is not None:
        metadata['regionId'] = region.manifest['id']
        metadata['packageVersionId'] = (region.storage_version if region.storage_backend == 'mysql'
                                         else region.data_version)
    elif header.get('regionId'):
        metadata['regionId'] = header['regionId']
    return metadata


def _poi_frame(metadata, asset, *, packaged):
    coord_type = metadata['coordType']
    origin_key = 'originWgs84' if coord_type == 'wgs84ll' else 'originBd09'
    origin = metadata[origin_key]
    if asset is not None and packaged:
        if (asset.get('schemaVersion') != 1 or asset.get('coordType') != 'bd09ll'
                or not isinstance(asset.get('input'), dict)
                or asset['input'].get(origin_key) != [origin['lng'], origin['lat']]):
            raise ValueError('区域校准数据与空间图原点不一致')
    if coord_type == 'wgs84ll':
        frame = grid_frame_from_asset(metadata, asset) if asset is not None else None
        if packaged and asset is not None and frame is None:
            raise ValueError('区域缺少可离线使用的 POI 坐标校准网格')
        return frame
    if packaged and asset is not None:
        grid = asset.get('alignment')
        if (not isinstance(grid, dict) or grid.get('kind') != 'bd09_local_meters'
                or grid.get('localAxis') != 'east-south'
                or grid.get('originBd09') != [origin['lng'], origin['lat']]):
            raise ValueError('区域原生 BD-09 校准数据无效')

    def project(point):
        return [(point[0] - origin['lng']) * 111320 * math.cos(math.radians(origin['lat'])),
                (point[1] - origin['lat']) * 111320]
    return project, 'native_bd09_local_meters'


def load_spatial_analysis_context(region_id: str | None,
                                  network_path: Path | None,
                                  package_version_id: str | None = None) -> SpatialAnalysisContext:
    if settings.region_storage_backend == 'mysql':
        from .region_storage import stored_region
        snapshot = stored_region(region_id or settings.region_id, package_version_id)
        store = snapshot.graph_store
        metadata = _source_metadata(store, Path(snapshot.source_label), snapshot)
        metadata['readModelVersion'] = snapshot.read_model_version
        return SpatialAnalysisContext(store, snapshot.source_label, snapshot.manifest['id'],
                                      snapshot.storage_version, metadata, None, None, snapshot)
    path, region = _select_source(region_id, network_path)
    if package_version_id is not None and (region is None or package_version_id != region.data_version):
        from .region_access import RegionVersionUnavailable
        raise RegionVersionUnavailable('区域文件已更新，请重新加载区域。')
    alignment_path = (region.file('alignment') if region and 'alignment' in region.manifest['files']
                      else None)
    if region is None and Path(settings.poi_map_asset_path).is_file():
        alignment_path = Path(settings.poi_map_asset_path).resolve()
    key = _cache_key(path, region, alignment_path)
    with _context_lock:
        if key in _contexts:
            _contexts.move_to_end(key)
            return _contexts[key]
        try:
            if region is not None:
                # The outer manifest binds all asset hashes. Check only runtime
                # metadata here; selected chunks are checked by the store and
                # authoring attachments belong to offline full verification.
                verified = load_region(region.root, verify=True, verify_chunks=False)
                if verified.manifest['id'] != region.manifest['id']:
                    raise ValueError('区域准备期间清单标识发生变化，请重新请求')
            store = (verified.graph_store if region is not None and region.is_chunked else
                     prepare_spatial_graph(path, Path(settings.analysis_cache_dir) / 'spatial-graphs'))
            metadata = _source_metadata(store, path, region)
            pois = (validate_poi_snapshot(_read_document(region.file('pois')), metadata)
                    if region and 'pois' in region.manifest['files'] else None)
            asset = _read_document(alignment_path) if alignment_path is not None else None
            frame = _poi_frame(metadata, asset, packaged=region is not None)
        except (KeyError, TypeError) as exc:
            raise ValueError('区域图块或配套数据格式无效') from exc
        if key != _cache_key(path, region, alignment_path):
            raise ValueError('区域准备期间数据发生变化，请重新请求')
        context = SpatialAnalysisContext(store, path, region.manifest['id'] if region else None,
                                         metadata.get('packageVersionId'),
                                         metadata, pois, frame)
        _contexts[key] = context
        while len(_contexts) > _CAPACITY:
            _contexts.popitem(last=False)
        return context
