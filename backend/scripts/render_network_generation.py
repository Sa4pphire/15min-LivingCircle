"""Export a full-region SVG from a generation bundle, without touching active files."""
import argparse
import html
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', required=True, type=Path)
    args = parser.parse_args()
    read = lambda name: json.loads((args.bundle/f'{name}.json').read_text(encoding='utf-8'))
    before, graph, report = read('before'), read('generated'), read('generation-report')
    points = [p for e in graph['edges'] for p in e['pathMeters']]
    xmin, xmax = min(p[0] for p in points), max(p[0] for p in points)
    ymin, ymax = min(p[1] for p in points), max(p[1] for p in points)
    scale = min(930/(xmax-xmin), 920/(ymax-ymin))
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="2000" height="1150" viewBox="0 0 2000 1150">',
             '<style>text{font-family:"Microsoft YaHei",sans-serif}polyline{fill:none;stroke-linecap:round}</style>',
             '<rect width="2000" height="1150" fill="#fff"/>']
    def label(x,y,value,size=15):
        return f'<text x="{x}" y="{y}" font-size="{size}" fill="#243e4d">{html.escape(value)}</text>'
    summary = report['summary']
    parts += [label(28,36,'普通路口自动生成 · 全路网推广',26),
              label(28,65,f"本次生成 {summary['generated']} 处 / 保留 {summary['preserved']} 处 / 待处理 {summary['pending']} 处；原有路网灰蓝，新生成连接绿色，推测过街橙虚线。"),
              label(28,90,'使用现有道路源图。默认不启用推测过街；本次导出与写入未运行额外路由测试，不代表全图现实精度验收。')]
    before_edges = {e['id']:e for e in before['edges']}
    for col,data in enumerate((before,graph)):
        left = 28+col*1000
        project = lambda p: (left+(p[0]-xmin)*scale,160+(ymax-p[1])*scale)
        parts += [label(left,130,'生成前' if col==0 else '生成后',21)]
        for e in data['edges']:
            changed = col==1 and e!=before_edges.get(e['id'])
            color = '#07846f' if changed else '#a1b4c1'
            xy=' '.join(f'{x:.2f},{y:.2f}' for x,y in map(project,e['pathMeters']))
            parts.append(f'<polyline points="{xy}" stroke="{color}" stroke-width="{1.6 if changed else .65}"><title>{html.escape(e["id"])}</title></polyline>')
        if col:
            for c in report['candidates']:
                if c['status']!='generated':
                    continue
                x,y=project(c['centerMeters'])
                parts.append(f'<circle cx="{x}" cy="{y}" r="5" fill="none" stroke="#07846f"><title>{html.escape(c["id"])}</title></circle>')
                for crossing in c.get('crossings',[]):
                    xy=' '.join(f'{x:.2f},{y:.2f}' for x,y in map(project,crossing['pathMeters']))
                    parts.append(f'<polyline points="{xy}" stroke="#da7e23" stroke-width="1.4" stroke-dasharray="3 2"><title>未启用：{html.escape(crossing["id"])}</title></polyline>')
    parts += [label(28,1110,'北向上；两列范围与比例相同。SVG 可放大，悬停线条查看 ID；详细候选原因见 generation-report.json。'),'</svg>']
    (args.bundle/'whole-network-review.svg').write_text('\n'.join(parts),encoding='utf-8')
    print(str(args.bundle/'whole-network-review.svg'))


if __name__=='__main__':
    main()
