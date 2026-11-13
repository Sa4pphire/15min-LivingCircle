"""Generate ordinary junctions across one existing region; optionally save its patch."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.network_editor import EditorGraph, generate_editor_preview, read_editor, save_editor
from app.settings import REPO_ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--region-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--save', action='store_true', help='Save the resulting graph using the editor patch/backup path')
    args = parser.parse_args()
    current = read_editor(REPO_ROOT, args.region_id)
    result = generate_editor_preview(EditorGraph(revision=current['revision'],
        nodes=current['graph']['nodes'], edges=current['graph']['edges']), REPO_ROOT, args.region_id)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, graph in [('before', current['graph']), ('generated', result['graph'])]:
        (args.output/f'{name}.json').write_text(json.dumps(graph, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    report = {k: v for k, v in result.items() if k != 'graph'}
    report['saved'] = False
    # A no-op generation must not rewrite the region or create a new patch.
    if args.save and result['summary']['generated']:
        saved = save_editor(EditorGraph(revision=current['revision'],
            nodes=result['graph']['nodes'], edges=result['graph']['edges']), REPO_ROOT, args.region_id)
        report.update(saved=True, savedRevision=saved['revision'], backup=saved['backup'])
    (args.output/'generation-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({k: report[k] for k in ('summary', 'saved')} | {'backup': report.get('backup')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
