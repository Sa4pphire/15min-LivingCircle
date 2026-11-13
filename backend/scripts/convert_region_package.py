"""Convert a region into an immutable native-chunk package without replacing it.

This is an explicit offline authoring command, not an application startup step.
The region ID, coordinates and node/edge IDs remain unchanged. The output can
be imported as a new version or installed in place of a separately backed-up
package; this command never changes the configured/default region.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.region_package import load_region, sha256
from app.spatial_graph import export_spatial_graph


def convert_package(source: Path, output: Path, *, version: str | None = None,
                    include_authoring: bool = False) -> dict:
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError('输出目录必须不存在；转换不会覆盖已有区域包')
    if output == source or source.is_relative_to(output) or output.is_relative_to(source):
        raise ValueError('输出目录与源区域目录不能相互包含')
    region = load_region(source, verify=True, verify_chunks=True)
    if region.manifest.get('status', 'ready') != 'ready':
        raise ValueError('仅能将已完成路网转换为原生分块发布包')
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.region-chunks-', dir=output.parent) as temporary:
        workspace = Path(temporary)
        staging = workspace / 'package'
        staging.mkdir()
        store = (region.graph_store if region.is_chunked else
                 export_spatial_graph(region.file('network'), workspace / 'cache'))
        graph_directory = staging / 'graph'
        graph_directory.mkdir()
        source_catalog = region.file('graphCatalog') if region.is_chunked else store.directory / 'manifest.json'
        shutil.copyfile(source_catalog, graph_directory / 'manifest.json')
        files = {'graphCatalog': 'graph/manifest.json'}
        for cell, entry in sorted(store.chunk_catalog.items()):
            relative = f"graph/{entry['file']}"
            shutil.copyfile(store.directory / entry['file'], staging / relative)
            files[f'graphChunk_{cell}'] = relative
        # Runtime graph chunks do not need a second complete authoring graph.
        # Preserve authoring sources only when the caller explicitly requests it.
        omitted = []
        for role, relative in region.manifest['files'].items():
            if role in ('network', 'graphCatalog') or role.startswith('graphChunk_'):
                continue
            if not include_authoring and role in ('sourceGraph', 'annotations'):
                omitted.append(role)
                continue
            target = staging / relative
            if target.exists():
                raise ValueError(f'原区域资产路径与原生图块目录冲突: {relative}')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(region.file(role), target)
            files[role] = relative
        manifest = deepcopy(region.manifest)
        manifest.update({'packageSchemaVersion': 2, 'status': 'ready', 'files': files})
        if version is not None:
            manifest['version'] = version
        manifest['sha256'] = {role: sha256(staging / relative)
                              for role, relative in files.items()}
        (staging / 'manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        original_readme = source / 'README.md'
        readme = original_readme.read_text(encoding='utf-8') if original_readme.is_file() else ''
        readme += ('\n\n原生分块区域包（packageSchemaVersion: 2）。区域身份、坐标与道路 ID '
                   '沿用源包；graph/manifest.json 为图目录，graph/*.json 为完整边图块。'
                   '此包用于只读发布，旧全图编辑器请使用原制作包。\n')
        if omitted:
            readme += '未复制制作附件：' + '、'.join(omitted) + '；原包保持不变。\n'
        (staging / 'README.md').write_text(readme, encoding='utf-8')
        # Check the published inventory and each chunk's hash, structure and
        # capacity. Native input/output never materializes a complete graph.
        converted = load_region(staging, verify=True, verify_chunks=True)
        description = converted.graph_description()
        report = {'regionId': manifest['id'], 'version': manifest['version'],
                  'packageSchemaVersion': 2, 'directory': str(output),
                  'packageVersionId': converted.data_version,
                  'graphRevision': converted.revision,
                  'sourceRevision': store.source_revision,
                  'nodeCount': description['nodeCount'], 'edgeCount': description['edgeCount'],
                  'chunkCount': len(store.chunk_catalog), 'omittedAuthoringRoles': omitted}
        if output.exists():
            raise ValueError('输出目录已存在；转换不会覆盖已有区域包')
        os.rename(staging, output)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='现有区域包目录')
    parser.add_argument('--output', type=Path, required=True, help='新的输出目录，必须不存在')
    parser.add_argument('--version', help='可选区域版本；省略时保留源版本')
    parser.add_argument('--include-authoring', action='store_true',
                        help='额外复制原制作源图与标注；可能包含完整源图')
    args = parser.parse_args()
    print(json.dumps(convert_package(args.source, args.output, version=args.version,
                                    include_authoring=args.include_authoring),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
