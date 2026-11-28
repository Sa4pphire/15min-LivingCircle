"""Assemble an additive region package without replacing its edited parent.

The caller supplies a reviewed delta; this command never generates connections,
reprojects coordinates, runs the engine, or installs/publishes the result.
Old node and edge records remain in their original order and are never replaced.
The output is an engine-snapshot authoring package; its preview sources are
retained as evidence, not advertised as a replayable combined preview pipeline.
"""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.manual_graph_edits import graph_revision
from app.region_package import load_region, network_bounds, sha256
from app.walking_types import normalize_graph


def _read(path: Path) -> dict:
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'输入必须是 JSON 对象: {path}')
    return value


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False,
                               separators=(',', ':')) + '\n', encoding='utf-8')


@contextmanager
def _staging_directory(parent: Path):
    # tempfile retries Windows PermissionError until TMP_MAX even when the
    # parent is reported writable. Attempt once and propagate an actual ACL
    # denial, rather than appearing to hang during package production.
    directory = parent / ('.region-extension-' + uuid4().hex)
    directory.mkdir()
    try:
        yield directory
    finally:
        if directory.exists() and directory.resolve().parent == parent.resolve():
            shutil.rmtree(directory)


def _index(items: list[dict], label: str) -> dict:
    if not isinstance(items, list):
        raise ValueError(f'{label} 必须是数组')
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']:
            raise ValueError(f'{label} 含无效 ID')
        if item['id'] in result:
            raise ValueError(f'{label} 含重复 ID: {item["id"]}')
        result[item['id']] = item
    return result


def merge_delta(parent: dict, delta: dict) -> tuple[dict, dict]:
    """Append records, allowing explicit references to existing parent nodes."""
    if parent.get('schemaVersion') != 2 or delta.get('schemaVersion') != 2:
        raise ValueError('原路网与增量都必须使用 engine schemaVersion: 2')
    origin_keys = [key for key in ('originWgs84', 'originBd09') if key in parent]
    if len(origin_keys) != 1:
        raise ValueError('原路网必须明确且只声明一个地理原点')
    key = origin_keys[0]
    if delta.get(key) != parent[key] or any(
            other in delta for other in ('originWgs84', 'originBd09') if other != key):
        raise ValueError('增量必须沿用原路网坐标原点，不能重新投影旧路网')
    # The editor replays canonical records. Reject legacy input rather than
    # silently normalizing/replacing any old edge during an additive export.
    if normalize_graph(parent)['edges'] != parent['edges'] or normalize_graph(delta)['edges'] != delta['edges']:
        raise ValueError('请输入规范化 walkway engine 图；本命令不会改写旧边类型')
    for field in ('facilities', 'serviceCategories'):
        if delta.get(field) and delta[field] != parent.get(field, []):
            raise ValueError(f'本次增量只组装道路，不能静默合并 {field}')
    graph = deepcopy(parent)
    counts = {}
    old_nodes = _index(parent['nodes'], '原节点')
    added_edges = []
    for field in ('nodes', 'edges'):
        original = _index(parent[field], f'原 {field}')
        additions = _index(delta[field], f'增量 {field}')
        new = []
        for identity, record in additions.items():
            if identity in original:
                if record != original[identity]:
                    raise ValueError(f'增量试图覆盖已有 {field} 记录: {identity}')
            else:
                new.append(deepcopy(record))
        graph[field].extend(new)
        counts['retained' + field.title()] = len(original)
        counts['added' + field.title()] = len(new)
        counts['identicalRepeated' + field.title()] = len(additions) - len(new)
        if field == 'edges':
            added_edges = new
    if not added_edges:
        raise ValueError('扩区增量至少需要一条新边')
    nodes = _index(graph['nodes'], '合并节点')
    seam_nodes = set()
    for edge in added_edges:
        for role, position in (('from', 0), ('to', -1)):
            identity = edge.get(role)
            if identity not in nodes:
                raise ValueError(f'新增边引用不存在的节点: {edge["id"]} / {identity}')
            path = edge.get('pathMeters')
            if not isinstance(path, list) or len(path) < 2:
                raise ValueError(f'新增边缺少路径: {edge["id"]}')
            node = nodes[identity]
            if path[position] != [node['xMeters'], node['yMeters']]:
                raise ValueError(f'新增边端点必须精确沿用节点坐标: {edge["id"]} / {identity}')
            if identity in old_nodes:
                seam_nodes.add(identity)
    counts.update(seamNodeIds=sorted(seam_nodes),
                  addedPathBoundsMeters=network_bounds({'edges': added_edges}))
    return graph, counts


def _alignment_covers(asset: dict, origin_key: str, origin: list, bounds: dict) -> None:
    if asset.get('input', {}).get(origin_key) != origin:
        raise ValueError('新校准资产与原路网原点不一致')
    grid = asset['alignment']
    if grid.get('kind') == 'bd09_local_meters':
        if origin_key != 'originBd09' or grid.get('originBd09') != origin:
            raise ValueError('原生百度坐标校准不能代替 WGS84 校准网格')
        return
    low = grid['minLocalMeters']
    high = [low[0] + (grid['columns'] - 1) * grid['stepMeters'],
            low[1] + (grid['rows'] - 1) * grid['stepMeters']]
    if not (low[0] <= bounds['minX'] <= bounds['maxX'] <= high[0] and
            low[1] <= -bounds['maxY'] <= -bounds['minY'] <= high[1]):
        raise ValueError('提供的校准网格未覆盖扩区后的完整路网，不能沿用旧范围校准')


def build_extension(source: Path, output: Path, delta_source: Path, delta_network: Path, *,
                    region_id: str, name: str, version: str, context: Path,
                    alignment: Path | None = None, generation_report: Path | None = None,
                    provenance: dict | None = None) -> dict:
    """Write a new v1 snapshot, retaining parent sources and supplied evidence.

    ``context`` is the full expanded display asset, already in the parent's
    frame. ``alignment=None`` explicitly omits calibration; it does not reuse
    the parent's grid. No route, performance or real-world access is verified.
    """
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError('输出目录必须不存在；扩区不会覆盖已有包')
    if source == output or source.is_relative_to(output) or output.is_relative_to(source):
        raise ValueError('源包与输出目录不能互相包含')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,79}', region_id):
        raise ValueError('区域 ID 无效')
    if not re.fullmatch(r'\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?', version):
        raise ValueError('区域版本无效')
    name = name.strip()
    if not name or len(name) > 80 or '\n' in name or '\r' in name:
        raise ValueError('区域名称无效')
    parent = load_region(source, verify=True, verify_chunks=False)
    if parent.is_chunked or parent.manifest.get('status', 'ready') != 'ready':
        raise ValueError('扩区输入必须是已有完整 v1 制作包')
    # Require these authoring assets before beginning an output write.
    parent_source, parent_annotations = parent.file('sourceGraph'), parent.file('annotations')
    old_graph, delta = parent.graph(), _read(delta_network)
    graph, counts = merge_delta(old_graph, delta)
    source_delta = _read(delta_source)
    if (source_delta.get('schemaVersion') != 1 or
            source_delta.get('coordinateSystem') != 'preview-local-v1' or
            not isinstance(source_delta.get('nodes'), list) or
            not isinstance(source_delta.get('edges'), list)):
        raise ValueError('扩区源图必须是 preview-local-v1 道路图')
    origin_key = 'originWgs84' if 'originWgs84' in graph else 'originBd09'
    origin = [graph[origin_key]['lng'], graph[origin_key]['lat']]
    context_data = _read(context)
    if context_data.get(origin_key) != origin or not isinstance(context_data.get('features'), list):
        raise ValueError('新 context 必须使用旧坐标原点，并包含完整 features 数组')
    bounds = network_bounds(graph)
    alignment_data = _read(alignment) if alignment is not None else None
    if alignment_data is not None:
        _alignment_covers(alignment_data, origin_key, origin, bounds)
    supplied_report = _read(generation_report) if generation_report is not None else {
        'status': 'not_supplied', 'note': '未提供增量生成报告；本组装器不执行生成或路由验收。'}
    created = datetime.now(timezone.utc).isoformat()
    lineage = {'regionId': parent.manifest['id'], 'version': parent.manifest['version'],
               'packageVersionId': parent.data_version, 'networkRevision': parent.revision}
    report = {'schemaVersion': 1, 'kind': 'additive-region-extension',
              'regionId': region_id, 'version': version, 'createdAt': created,
              'parentRegion': lineage, **counts,
              'parentBoundsMeters': network_bounds(old_graph), 'boundsMeters': bounds,
              'originKey': origin_key, 'origin': origin,
              'retentionPolicy': 'unchanged_parent_records_in_original_order',
              'oldRoutes': 'old_nodes_edges_geometry_and_cost_fields_preserved; routes_not_executed',
              'alignmentStatus': 'supplied_covering_grid' if alignment_data else 'not_provided',
              'provenance': deepcopy(provenance or {}),
              'inputSha256': {'deltaSource': sha256(Path(delta_source)),
                              'deltaNetwork': sha256(Path(delta_network)),
                              'context': sha256(Path(context))},
              'validation': {'engineRun': False, 'routeTestsRun': False,
                             'performanceTestsRun': False, 'onSiteAccessVerified': False},
              'poiCoverage': 'parent_snapshot_only; no_new_pois_collected_for_extension'}
    if alignment is not None:
        report['inputSha256']['alignment'] = sha256(Path(alignment))
    if generation_report is not None:
        report['inputSha256']['generationReport'] = sha256(Path(generation_report))
    graph.update(regionId=region_id, selectionSource='network-path-extent',
                 supportedCenterBoundsMeters=bounds)
    graph.pop('supportedCenterPolygonMeters', None)
    graph['sourceGraph'] = {**graph.get('sourceGraph', {}),
                           'parentRegion': lineage, 'extension': deepcopy(report),
                           'extensionSourceGraph': deepcopy(delta.get('sourceGraph', {}))}
    annotations = {'schemaVersion': 1, 'coordinateSystem': 'engine-local-meters',
                   'authoringMode': 'engine-snapshot', 'crossings': [], 'junctions': [],
                   'manualGraphEdits': {'schemaVersion': 1, 'coordinateSystem': 'engine-local-meters',
                       'baseGraphRevision': graph_revision(graph),
                       'verificationStatus': 'user_edited_unverified',
                       'removedNodes': [], 'removedEdges': [], 'upsertNodes': [], 'upsertEdges': []}}
    # Preserve the snapshot's items and categories, changing only its package
    # identity and attaching explicit parent-only coverage provenance.
    pois = _read(parent.file('pois')) if 'pois' in parent.manifest['files'] else {
        'schemaVersion': 1, 'coordType': 'bd09ll', 'engineAxis': 'east-north',
        origin_key: origin, 'items': [], 'categoryCounts': {}, 'createdAt': created}
    pois.update(regionId=region_id, inventoryVerified=False, accessVerified=False)
    pois['extensionCoverage'] = {'parentRegion': lineage, 'newAreaPoisCollected': False,
                                'note': '仅继承原包 POI 快照，新增道路覆盖区的设施清单尚未补充。'}
    limitation = {'mode': 'engine-snapshot', 'manualEditorSupported': True,
                  'automaticJunctionGenerationSupported': False,
                  'previewSourcesAreEvidenceOnly': True,
                  'note': '原预览源图与标注、扩区源图均保留为附件；未建立合并预览源图的自动重建链。'}
    manifest = {key: deepcopy(value) for key, value in parent.manifest.items()
                if key not in ('files', 'sha256', 'contextSource', 'parentRegion')}
    manifest.update(packageSchemaVersion=1, id=region_id, name=name, version=version,
                    status='ready', authoringMode='engine-snapshot', createdAt=created,
                    parentRegion=lineage, authoringLimitations=limitation,
                    alignmentStatus=report['alignmentStatus'],
                    selectionSource='network-path-extent',
                    extension={'reportRole': 'extensionReport', **counts},
                    facilityData={'annotatedCount': len(graph.get('facilities', [])),
                                  'candidatePois': 'parent-bundled-snapshot',
                                  'candidateCount': len(pois['items']),
                                  'inventoryVerified': False, 'accessVerified': False,
                                  'extensionPoisCollected': False},
                    coverageNotice='扩区仅增加道路数据；新增连接为模型资料，通行权限未现场核实。新增区域 POI 尚未补充，边缘可达结果仍可能被裁断。')
    files = {'network': 'network.json', 'sourceGraph': 'source/engine-base.json',
             'annotations': 'source/annotations.json', 'context': 'context.json', 'pois': 'pois.json',
             'parentSourceGraph': 'source/parent-road-graph.json',
             'parentAnnotations': 'source/parent-annotations.json',
             'parentManifest': 'source/parent-manifest.json',
             'extensionSourceGraph': 'source/extension-road-graph.json',
             'extensionNetwork': 'source/extension-network.json',
             'generationReport': 'reports/generation-report.json',
             'extensionReport': 'reports/extension-report.json'}
    values = {'network': graph, 'sourceGraph': graph, 'annotations': annotations,
              'context': context_data, 'pois': pois, 'generationReport': supplied_report,
              'extensionReport': report}
    if alignment_data is not None:
        files['alignment'] = 'alignment.bd09.json'
        values['alignment'] = alignment_data
    copies = {'parentSourceGraph': parent_source, 'parentAnnotations': parent_annotations,
              'parentManifest': source / 'manifest.json',
              'extensionSourceGraph': Path(delta_source), 'extensionNetwork': Path(delta_network)}
    output.parent.mkdir(parents=True, exist_ok=True)
    with _staging_directory(output.parent) as temporary:
        staging = Path(temporary) / 'package'
        staging.mkdir()
        for role, value in values.items():
            _write(staging / files[role], value)
        for role, path in copies.items():
            target = staging / files[role]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        manifest['files'] = files
        manifest['sha256'] = {role: sha256(staging / relative) for role, relative in files.items()}
        _write(staging / 'manifest.json', manifest)
        (staging / 'README.md').write_text(
            f'# {name}\n\n版本 {version}，父区域 {parent.manifest["id"]}。\n\n'
            '本包沿用父包坐标原点、全部节点与边记录及其原顺序，新增路段仅追加；同 ID 内容冲突会拒绝组装。'
            '原路由记录与成本字段被保留，未执行旧路线或新增路线计算。\n\n'
            '制作方式为 engine-snapshot。source/engine-base.json 是编辑器回放基图，'
            'source/annotations.json 保存空人工补丁，可继续人工编辑。自动路口生成入口不适用此包。'
            'parent-road-graph.json、parent-annotations.json、extension-road-graph.json 与 generation-report.json '
            '仅作为后续建模依据，未形成可自动全图重生成的预览源图链。\n\n'
            'pois.json 完整继承父包地点快照；没有采集新增区 POI，设施完整性及入口通行均未核实。'
            '本次组装不运行 C++、测试或压测，不以生成文件证明路径可达或实际通行。\n\n'
            + ('已提供同原点且范围覆盖的校准资产；本命令未核验底图视觉对齐。\n' if alignment_data else
               '未提供百度校准资产；请先补齐校准再进行百度底图对齐与依赖校准的 POI 操作。\n')
            + '\n此目录是独立输出，未替换父包、切换默认配置或发布数据库。\n', encoding='utf-8')
        if output.exists():
            raise ValueError('输出目录已存在；不会覆盖已有区域包')
        os.rename(staging, output)
    return {**report, 'directory': str(output), 'packageSchemaVersion': 1,
            'packageVersionId': sha256(output / 'manifest.json'),
            'networkRevision': sha256(output / files['network']),
            'nodeCount': len(graph['nodes']), 'edgeCount': len(graph['edges'])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('source', 'output', 'delta-source', 'delta-network', 'context'):
        parser.add_argument('--' + flag, type=Path, required=True)
    parser.add_argument('--id', dest='region_id', required=True)
    parser.add_argument('--name', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--alignment', type=Path, help='覆盖完整新范围的校准资产；省略则明确不包含校准')
    parser.add_argument('--generation-report', type=Path)
    parser.add_argument('--provenance', type=Path, help='来源、选择范围、接缝依据等 JSON 对象')
    args = parser.parse_args()
    result = build_extension(args.source, args.output, args.delta_source, args.delta_network,
        region_id=args.region_id, name=args.name, version=args.version, context=args.context,
        alignment=args.alignment, generation_report=args.generation_report,
        provenance=_read(args.provenance) if args.provenance else None)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
