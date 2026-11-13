"""Prepare the same immutable chunks used by the on-demand analysis loader."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.settings import settings
from app.spatial_graph import export_spatial_graph, open_native_graph


def main():
    parser = argparse.ArgumentParser(description='导出 v2 路网图块，或读取原生图目录元数据')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--network', type=Path, help='源 network.json；执行离线图块导出')
    source.add_argument('--catalog', type=Path, help='原生图目录；只读取目录，不组装完整图')
    parser.add_argument('--catalog-sha', help='区域包声明的原生图目录 SHA256')
    parser.add_argument('--cache-dir', type=Path,
                        default=Path(settings.analysis_cache_dir) / 'spatial-graphs')
    args = parser.parse_args()
    if args.catalog is not None:
        if not args.catalog_sha:
            parser.error('--catalog 必须同时提供 --catalog-sha')
        store = open_native_graph(args.catalog, args.catalog_sha)
    else:
        if args.catalog_sha:
            parser.error('--catalog-sha 只能与 --catalog 一起使用')
        store = export_spatial_graph(args.network, args.cache_dir)
    print(json.dumps({'sourceRevision': store.source_revision, 'graphRevision': store.revision,
                      'directory': str(store.directory),
                      'sourceNodeCount': store.node_count, 'sourceEdgeCount': store.edge_count,
                      'sourceBoundsMeters': store.bounds_meters}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
