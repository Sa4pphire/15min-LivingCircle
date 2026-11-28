"""Build immutable SQL read models during import, never in request handlers."""
import math
from pathlib import PurePosixPath

from .poi_categories import CATEGORIES, poi_rank
from .region_pois import validate_poi_snapshot
from .route_components import edge_component_ordinals
from .spatial_graph import (CELL_METERS, FORMAT_VERSION, _cells, _encode, _extent,
                            _sha, _validated_graph, validate_catalog, decode_graph_chunk)

MODEL_VERSION = 1
CATEGORY_ORDER = tuple(CATEGORIES)


def category_mask(categories):
    return sum(1 << index for index, key in enumerate(CATEGORY_ORDER) if key in categories)


def build_read_model(manifest, files):
    """Produce header/chunks/POI rows from validated archive bytes, without disk I/O."""
    import json
    if manifest.get('packageSchemaVersion') == 2:
        return _build_native_read_model(manifest, files)
    raw = files[manifest['files']['network']]
    graph, nodes = _validated_graph(raw)
    revision = _sha(raw)
    origin_key = 'originWgs84' if 'originWgs84' in graph else 'originBd09'
    origin = graph[origin_key]
    if (not isinstance(origin, dict) or any(type(origin.get(k)) not in (float, int)
            or not math.isfinite(origin[k]) for k in ('lng', 'lat'))
            or not -180 <= origin['lng'] <= 180 or not -85 < origin['lat'] < 85
            or graph.get('regionId', manifest['id']) != manifest['id']):
        raise ValueError('区域路网原点或标识无效')
    metadata = {'regionId': manifest['id'], origin_key: origin,
                'coordType': 'wgs84ll' if origin_key == 'originWgs84' else 'bd09ll'}
    context = json.loads(files[manifest['files']['context']])
    if not isinstance(context, dict) or context.get(origin_key) != [origin['lng'], origin['lat']]:
        raise ValueError('区域底图与路网坐标原点不一致')
    header = {key: value for key, value in graph.items() if key not in ('nodes', 'edges')}
    bounds = _extent([point for edge in graph['edges'] for point in edge['pathMeters']])
    if graph.get('authoringWorkspace'):
        for lo, hi in (('minX', 'maxX'), ('minY', 'maxY')):
            if bounds[hi] - bounds[lo] < 1:
                midpoint = (bounds[hi] + bounds[lo]) / 2
                bounds[lo], bounds[hi] = midpoint - .5, midpoint + .5
    if graph.get('selectionSource') == 'network-path-extent':
        header['supportedCenterBoundsMeters'] = bounds
    groups, used = {}, set()
    for ordinal, edge in enumerate(graph['edges']):
        used.update((edge['from'], edge['to']))
        for cell in _cells(_extent(edge['pathMeters'])):
            group = groups.setdefault(cell, {'nodes': set(), 'edges': []})
            group['nodes'].update((edge['from'], edge['to']))
            group['edges'].append((ordinal, edge))
    for identity, (_, node) in nodes.items():
        if identity not in used:
            cell = f"{math.floor(node['xMeters']/CELL_METERS)}_{math.floor(node['yMeters']/CELL_METERS)}"
            groups.setdefault(cell, {'nodes': set(), 'edges': []})['nodes'].add(identity)
    chunks, catalog = [], {}
    for cell, group in sorted(groups.items()):
        chunk = {'formatVersion': FORMAT_VERSION, 'sourceRevision': revision, 'cell': cell,
                 'nodes': sorted((nodes[key] for key in group['nodes']), key=lambda item: item[0]),
                 'edges': group['edges']}
        payload = _encode(chunk)
        x, y = map(int, cell.split('_'))
        checksum = _sha(payload)
        chunks.append((x, y, checksum, payload))
        catalog[cell] = {'sha256': checksum, 'bytes': len(payload)}
    poi_document = None
    if 'pois' in manifest['files']:
        poi_document = validate_poi_snapshot(json.loads(files[manifest['files']['pois']]), metadata)
    # Validate the same coordinate calibration used by the serving snapshot.
    from .spatial_context import _poi_frame
    asset = json.loads(files[manifest['files']['alignment']]) if 'alignment' in manifest['files'] else None
    _poi_frame(metadata, asset, packaged=True)
    rows = []
    for ordinal, original in enumerate((poi_document or {}).get('items', [])):
        record = {**original, 'rank': poi_rank(original)}
        x, y = record['localPointMeters']
        payload = _encode(record)
        rows.append((ordinal, _sha(record['uid'].encode('utf-8')), math.floor(x/CELL_METERS),
                     math.floor(y/CELL_METERS), x, y, record['rank'], category_mask(record['categories']),
                     _sha(payload), payload))
    model = {'modelVersion': MODEL_VERSION, 'formatVersion': FORMAT_VERSION, 'cellMeters': CELL_METERS,
             'sourceRevision': revision, 'header': header, 'sourceBoundsMeters': bounds,
             'nodeCount': len(graph['nodes']), 'edgeCount': len(graph['edges']),
             'maxSharedWidthMeters': max((edge['widthMeters'] for edge in graph['edges']
                                         if edge.get('accessMode') == 'shared'), default=0),
             'chunks': catalog, 'poiCount': len(rows), 'categoryOrder': list(CATEGORY_ORDER),
             'poiMetadata': ({key: value for key, value in poi_document.items() if key != 'items'}
                             if poi_document is not None else None)}
    if graph.get('synthetic') is True:
        model['edgeComponents'] = edge_component_ordinals(graph['edges'])
    return model, chunks, rows


def _build_native_read_model(manifest, files):
    """Index an existing chunk package without reassembling its full geometry."""
    import json
    catalog_path = manifest['files']['graphCatalog']
    raw = files[catalog_path]
    if _sha(raw) != manifest['sha256']['graphCatalog']:
        raise ValueError('图目录校验和不一致')
    catalog = json.loads(raw)
    validate_catalog(catalog)
    header = catalog['header']
    origin_key = 'originWgs84' if 'originWgs84' in header else 'originBd09'
    origin = header.get(origin_key)
    if (not isinstance(origin, dict) or any(type(origin.get(key)) not in (float, int)
            or not math.isfinite(origin[key]) for key in ('lng', 'lat'))
            or not -180 <= origin['lng'] <= 180 or not -85 < origin['lat'] < 85
            or header.get('regionId', manifest['id']) != manifest['id']):
        raise ValueError('分块路网原点或区域标识无效')
    metadata = {'regionId': manifest['id'], origin_key: origin,
                'coordType': 'wgs84ll' if origin_key == 'originWgs84' else 'bd09ll'}
    context = json.loads(files[manifest['files']['context']])
    if not isinstance(context, dict) or context.get(origin_key) != [origin['lng'], origin['lat']]:
        raise ValueError('区域底图与路网原点不一致')
    entries, paths = {}, {}
    for cell, entry in catalog['chunks'].items():
        role = 'graphChunk_' + cell
        path = str(PurePosixPath(catalog_path).parent / entry['file'])
        if (manifest['files'].get(role) != path
                or manifest['sha256'].get(role) != entry['sha256']):
            raise ValueError('图块未按图目录声明到区域包')
        paths[cell] = path
        size = entry.get('bytes')
        if size is None:
            size = len(files[path])
        entries[cell] = {**entry, 'bytes': size}
    if {key for key in manifest['files'] if key.startswith('graphChunk_')} != {
            'graphChunk_' + cell for cell in paths}:
        raise ValueError('区域包含有图目录未声明的图块')

    def chunks():
        # Keep identity fingerprints, not all road geometries, for cross-chunk
        # consistency while streaming archive members into the SQL transaction.
        seen = {'nodes': {}, 'edges': {}}
        ordinals = {'nodes': {}, 'edges': {}}
        for cell in sorted(paths):
            payload = files[paths[cell]]
            chunk = decode_graph_chunk(payload, cell, catalog['sourceRevision'], entries[cell])
            for kind in seen:
                for ordinal, item in chunk[kind]:
                    identity = item['id']
                    canonical = json.dumps(item, sort_keys=True, ensure_ascii=False,
                                           allow_nan=False, separators=(',', ':')).encode('utf-8')
                    fingerprint = (ordinal, _sha(canonical))
                    if ((identity in seen[kind] and seen[kind][identity] != fingerprint)
                            or (ordinal in ordinals[kind] and ordinals[kind][ordinal] != identity)):
                        raise ValueError('区域图块之间的标识或源顺序冲突')
                    seen[kind][identity] = fingerprint
                    ordinals[kind][ordinal] = identity
            x, y = map(int, cell.split('_'))
            yield x, y, entries[cell]['sha256'], payload
        if (len(seen['nodes']) != catalog['nodeCount']
                or len(seen['edges']) != catalog['edgeCount']):
            raise ValueError('图目录全图计数与图块不一致')

    poi_document = None
    if 'pois' in manifest['files']:
        poi_document = validate_poi_snapshot(json.loads(files[manifest['files']['pois']]), metadata)
    from .spatial_context import _poi_frame
    asset = json.loads(files[manifest['files']['alignment']]) if 'alignment' in manifest['files'] else None
    _poi_frame(metadata, asset, packaged=True)
    rows = []
    for ordinal, original in enumerate((poi_document or {}).get('items', [])):
        record = {**original, 'rank': poi_rank(original)}
        x, y = record['localPointMeters']
        payload = _encode(record)
        rows.append((ordinal, _sha(record['uid'].encode('utf-8')), math.floor(x/CELL_METERS),
                     math.floor(y/CELL_METERS), x, y, record['rank'], category_mask(record['categories']),
                     _sha(payload), payload))
    model = {'modelVersion': MODEL_VERSION, 'formatVersion': FORMAT_VERSION, 'cellMeters': CELL_METERS,
             'sourceRevision': catalog['sourceRevision'], 'graphRevision': _sha(raw),
             'header': header, 'sourceBoundsMeters': catalog['sourceBoundsMeters'],
             'nodeCount': catalog['nodeCount'], 'edgeCount': catalog['edgeCount'],
             'maxSharedWidthMeters': catalog['maxSharedWidthMeters'],
             'chunks': entries, 'poiCount': len(rows), 'categoryOrder': list(CATEGORY_ORDER),
             'poiMetadata': ({key: value for key, value in poi_document.items() if key != 'items'}
                             if poi_document is not None else None)}
    if 'edgeComponents' in catalog:
        model['edgeComponents'] = catalog['edgeComponents']
    return model, chunks(), rows


def write_read_model(cursor, region_id, version_id, prepared):
    """Owns no transaction; archive, model and publication commit together."""
    model, chunks, pois = prepared
    identity = (region_id, version_id, MODEL_VERSION)
    payload = _encode(model)
    checksum = _sha(payload)
    cursor.execute('SELECT ready,model_sha256 FROM region_read_models '
                   'WHERE region_id=%s AND version_id=%s AND model_version=%s', identity)
    previous = cursor.fetchone()
    if previous is not None:
        if not previous['ready'] or previous['model_sha256'] != checksum:
            raise ValueError('已有读取模型未就绪或内容不一致，不能覆盖不可变版本')
        return
    cursor.execute('INSERT INTO region_read_models '
                   '(region_id,version_id,model_version,ready,model_sha256,model_bytes) '
                   'VALUES (%s,%s,%s,FALSE,%s,%s)', (*identity, checksum, payload))
    for chunk in chunks:
        cursor.execute('INSERT INTO region_graph_chunks '
                       '(region_id,version_id,model_version,cell_x,cell_y,sha256,payload) '
                       'VALUES (%s,%s,%s,%s,%s,%s,%s)', (*identity, *chunk))
    for poi in pois:
        cursor.execute('INSERT INTO region_pois '
                       '(region_id,version_id,model_version,source_ordinal,uid_sha256,cell_x,cell_y,'
                       'x_meters,y_meters,poi_rank,category_mask,sha256,payload) '
                       'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)', (*identity, *poi))
    cursor.execute('UPDATE region_read_models SET ready=TRUE '
                   'WHERE region_id=%s AND version_id=%s AND model_version=%s', identity)


def require_ready(cursor, region_id, version_id):
    cursor.execute('SELECT ready FROM region_read_models '
                   'WHERE region_id=%s AND version_id=%s AND model_version=%s',
                   (region_id, version_id, MODEL_VERSION))
    row = cursor.fetchone()
    if row is None or not row['ready']:
        raise ValueError('区域版本缺少已完成的读取模型，请先执行 backfill')
