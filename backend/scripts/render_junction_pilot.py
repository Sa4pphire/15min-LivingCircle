"""Render the exact local JSON bundle as a three-column SVG review sheet."""
import argparse
import hashlib
import html
import json
import math
from pathlib import Path


def text(x, y, value, size=14, color="#243746", weight=400):
    return f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}">{html.escape(str(value))}</text>'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    args = parser.parse_args()
    folder = args.bundle
    read = lambda name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
    source, before, default, enabled, candidates = [read(n) for n in
        ("pilot-source", "before", "default", "crossings-enabled", "candidates")]
    candidates.sort(key=lambda c: c["sourceNodeId"])
    names = {300741626: "民庆路 × 民京路", 300741629: "市光路 × 宁城路", 300741630: "市光路 × 民庆路"}
    raw_nodes = {n["id"]: n for n in source["nodes"]}
    records = {r["id"]: r for r in enabled["sourceGraph"]["automaticJunctionDrafts"]}
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="1290" viewBox="0 0 1440 1290">',
             '<style>text {font-family:"Microsoft YaHei","Noto Sans CJK SC",sans-serif} .halo {paint-order:stroke;stroke:#fff;stroke-width:4px;stroke-linejoin:round}</style>',
             '<rect width="1440" height="1290" fill="#f4f7f9"/>',
             text(32, 43, "普通路口自动生成 · 局部试点审阅", 26, weight=700),
             text(32, 74, "新江湾城 / 3 处源路口 / 2026-10-28 / 北向上 / 同行三图采用相同范围、相同比例", 15),
             text(32, 100, "左列为隐藏人工路口标注后的生成基线，不代表现用地图的完整状态。所有结果均为独立副本。", 14),
             text(32, 125, "蓝：分离人行道   紫：共享支路   绿：同侧转弯   橙虚线：待确认过街（默认不通行）   橙实线：假设启用过街", 14),
             text(32, 150, "过街位置由几何推定，20 秒为现有模型参数；当前只验证拓扑和计费，尚未验证现实横道位置。", 14, "#95531b")]

    def panel(graph, candidate, x0, y0, col, row):
        cx, cy = candidate["centerMeters"]
        scale, w, h = 4.25, 440, 248
        project = lambda p: (x0 + w / 2 + (p[0] - cx) * scale, y0 + h / 2 - (p[1] - cy) * scale)
        clip = f"clip-{row}-{col}"
        output = [f'<defs><clipPath id="{clip}"><rect x="{x0}" y="{y0}" width="{w}" height="{h}"/></clipPath></defs>',
                  f'<rect x="{x0}" y="{y0}" width="{w}" height="{h}" rx="3" fill="white" stroke="#d3dfe6"/>',
                  f'<g clip-path="url(#{clip})">']
        def line(path, color, width, title, dashed=False):
            points = " ".join(f"{a:.2f},{b:.2f}" for a, b in map(project, path))
            dash = ' stroke-dasharray="5 4"' if dashed else ''
            return f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="{width}"{dash}><title>{html.escape(title)}</title></polyline>'
        for e in source["edges"]:
            path = [[raw_nodes[e[k]]["x"], -raw_nodes[e[k]]["y"]] for k in ("from", "to")]
            output.append(line(path, "#e7ecef", 8, e["id"]))
        for e in graph["edges"]:
            color = {"turn": "#07846f", "crossing": "#dc791d"}.get(e["kind"],
                     "#7d55bb" if e.get("accessMode") == "shared" else "#2867b5")
            output.append(line(e["pathMeters"], color, 3.2 if e["kind"] != "walkway" else 2.3, e["id"]))
        if col == 1:
            for e in enabled["edges"]:
                if e["kind"] == "crossing":
                    output.append(line(e["pathMeters"], "#dc791d", 2.8, "待确认，不在默认图中：" + e["id"], True))
        if col == 0:
            for n in graph["nodes"]:
                p = [n["xMeters"], n["yMeters"]]
                if math.dist(p, candidate["centerMeters"]) < 15:
                    x, y = project(p)
                    output.append(f'<circle cx="{x}" cy="{y}" r="3.3" fill="#fff" stroke="#2867b5"><title>{html.escape(n["id"])}</title></circle>')
        else:
            nodes = {n["id"]: n for n in graph["nodes"]}
            for i, port in enumerate(records[candidate["id"]]["ports"], 1):
                n = nodes[port["nodeId"]]
                x, y = project([n["xMeters"], n["yMeters"]])
                output.append(f'<circle cx="{x}" cy="{y}" r="3.3" fill="#fff" stroke="#173948"><title>P{i}: {html.escape(port["nodeId"])} / {html.escape(port["edgeId"])}</title></circle>')
                dx = 6 if n["xMeters"] >= cx else -19
                dy = -6 if n["yMeters"] >= cy else 16
                label = text(round(x + dx, 2), round(y + dy, 2), f"P{i}", 11)
                output.append(label.replace('<text ', '<text class="halo" '))
        output.extend(['</g>', text(x0 + 12, y0 + 22, "N ↑", 12),
                       f'<path d="M{x0 + 14} {y0 + h - 18}h{10*scale}" stroke="#243746" stroke-width="2"/>',
                       text(x0 + 14, y0 + h - 25, "10 m", 11)])
        return output

    for row, c in enumerate(candidates):
        top = 190 + row * 340
        record = records[c["id"]]
        nturn = sum(link["kind"] == "turn" for link in record["connectors"])
        ncross = sum(link["kind"] == "crossing" for link in record["connectors"])
        label = "T 型" if c["shape"] == "T" else "四向"
        parts.append(text(32, top, f'{row + 1:02}  {names[c["sourceNodeId"]]}  ·  {label}  ·  OSM {c["sourceNodeId"]}', 19, weight=700))
        for col, (graph, title) in enumerate(((before, "A  基线：尚未应用路口模板"),
                                             (default, "B  默认草案：街角接通，过街待选"),
                                             (enabled, "C  假设预览：选中全部过街后"))):
            left = 32 + col * 468
            parts.append(text(left, top + 29, title, 15, weight=600))
            parts.extend(panel(graph, c, left, top + 42, col, row))
        parts.append(text(32, top + 312, f'{len(record["ports"])} 个端口 · {nturn} 条同侧连接 · {ncross} 条待确认过街 · 端口截退上限 12 m · 悬停节点/线条可查 ID', 13))
    parts.extend([text(32, 1237, "判读重点：绿线是否连到同一街角；橙线位置是否合理；共享支路是否仅接入同侧。", 16, weight=600),
                  text(32, 1265, "数据来源：本地冻结的 OSM 源图。独立小图外围已截断，不用于评估整区 15 分钟可达范围。", 13), '</svg>'])
    (folder / "junction-review.svg").write_text("\n".join(parts), encoding="utf-8")
    # A full, uncropped graph overview makes the two shared street segments visible.
    nodes = enabled["nodes"]
    xmin, xmax = min(n["xMeters"] for n in nodes), max(n["xMeters"] for n in nodes)
    ymin, ymax = min(n["yMeters"] for n in nodes), max(n["yMeters"] for n in nodes)
    scale = min(830 / (xmax-xmin), 730 / (ymax-ymin))
    project = lambda p: (80 + (p[0]-xmin)*scale, 135 + (ymax-p[1])*scale)
    overview = ['<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1000" viewBox="0 0 1000 1000">',
                '<style>text {font-family:"Microsoft YaHei",sans-serif}</style>', '<rect width="1000" height="1000" fill="white"/>',
                text(36, 42, "试点位置与完整保留街段", 25, weight=700),
                text(36, 76, "9 条完整源边 / 10 个源节点 / 路口中心范围约 289 × 240 m / 北向上", 15),
                text(36, 103, "蓝为人行道，绿为街角，橙虚线为未确认过街；外围 7 个节点不含原图外部分支。", 14)]
    for e in enabled["edges"]:
        points = " ".join(f"{x:.2f},{y:.2f}" for x,y in map(project,e["pathMeters"]))
        color = {"crossing":"#dc791d","turn":"#07846f"}.get(e["kind"],"#2867b5")
        dash = ' stroke-dasharray="4 3"' if e["kind"]=="crossing" else ''
        overview.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"{dash}><title>{html.escape(e["id"])}</title></polyline>')
    for i,c in enumerate(candidates,1):
        x,y=project(c["centerMeters"])
        overview.extend([f'<circle cx="{x}" cy="{y}" r="24" fill="none" stroke="#a5b4bf"/>', text(x+30,y-6,f'{i:02} {names[c["sourceNodeId"]]}',15,weight=600)])
    overview.extend([text(36, 940, "完整边端点范围约 548 × 707 m。长边未裁短，验证同时覆盖共享街段的两个端点。",14),
                     text(36, 969, "本图只用于局部模型审阅，不替换现用地图。",14),'</svg>'])
    (folder/"junction-overview.svg").write_text("\n".join(overview),encoding="utf-8")
    hashes = {name: hashlib.sha256((folder/name).read_bytes()).hexdigest() for name in
              ("before.json","default.json","crossings-enabled.json","junction-review.svg","junction-overview.svg")}
    (folder/"svg-input-hashes.json").write_text(json.dumps(hashes,indent=2)+"\n",encoding="utf-8")
    print("Rendered junction-review.svg and junction-overview.svg from local JSON bundle")


if __name__ == "__main__":
    main()
