"""Audit an offline walking package or compare two releases on fixed road anchors."""
import argparse
from contextlib import ExitStack
import csv
from dataclasses import fields
import json
import math
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.calibration_graph import CalibrationGraph
from app.calibration_input import package_directory
from app.road_calibration import AuditOptions, audit_package, compare_packages


def positive_int(token):
    value = int(token)
    if value < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return value


def real(minimum, *, inclusive=True):
    def parse(token):
        value = float(token)
        if not math.isfinite(value) or value < minimum or (not inclusive and value == minimum):
            raise argparse.ArgumentTypeError(f"请输入{'大于等于' if inclusive else '大于'} {minimum} 的有限数值")
        return value
    return parse


def parser():
    cli = argparse.ArgumentParser(description="离线步行路网校准，输入制作包或原生分块包的目录或 ZIP")
    sub = cli.add_subparsers(dest="mode", required=True)
    common = argparse.ArgumentParser(add_help=False)
    default = AuditOptions()
    common.add_argument("--spacing-m", dest="spacing", type=real(0, inclusive=False), default=default.spacing,
                        help="按步道长度采样的目标间距，默认 100 米")
    common.add_argument("--radius-m", dest="radius", type=real(0, inclusive=False), default=default.radius,
                        help="常规邻近点对的筛选半径，默认 250 米")
    common.add_argument("--neighbors", type=positive_int, default=default.neighbors, help="每个常规点的邻居数，默认 4")
    common.add_argument("--speed-mps", dest="speed", type=real(0, inclusive=False), default=default.speed,
                        help="步行速度，默认 1.3 米/秒")
    common.add_argument("--crossing-wait-s", dest="wait", type=real(0), default=default.wait,
                        help="没有单边配时的过街等待，默认 20 秒")
    common.add_argument("--max-settled", type=positive_int, default=default.max_settled,
                        help="每个起点最多确定的真实路网节点数，默认 5000")
    common.add_argument("--detour-ratio", type=real(1), default=default.detour_ratio, help="绕行倍率门槛")
    common.add_argument("--extra-m", dest="extra_meters", type=real(0), default=default.extra_meters,
                        help="额外步行距离门槛，单位米")
    common.add_argument("--extra-s", dest="extra_seconds", type=real(0), default=default.extra_seconds,
                        help="额外耗时门槛，单位秒")
    common.add_argument("-o", "--output", type=Path, help="完整 JSON 报告文件")
    common.add_argument("--csv", type=Path, help="单版导出告警，双版导出变化清单（UTF-8 BOM）")
    common.add_argument("--show", type=int, default=8, help="终端显示的明细条数，默认 8；0 仅显示汇总")
    audit = sub.add_parser("audit", parents=[common], help="核查单个版本")
    audit.add_argument("package", type=Path)
    audit.add_argument("--fail-on-findings", action="store_true", help="发现路线或源数据待核项时以状态码 3 退出")
    audit.add_argument("--require-single-component", action="store_true",
                       help="要求全部有边路网组成一个分量，否则以状态码 3 退出")
    compare = sub.add_parser("compare", parents=[common], help="从基准版到目标版重放同一组采样点")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("target", type=Path)
    compare.add_argument("--anchor-tolerance-m", type=real(0), default=1.0, help="同源同侧锚点对齐容差，默认 1 米")
    compare.add_argument("--slowdown-s", type=real(0), default=60.0, help="双版耗时变化的绝对门槛，默认 60 秒")
    compare.add_argument("--slowdown-ratio", type=real(1), default=1.5, help="双版耗时变化的倍率门槛，默认 1.5")
    compare.add_argument("--fail-on-regression", action="store_true", help="发现可比点对退化时以状态码 3 退出")
    return cli


def csv_view(report):
    if report["mode"] == "compare":
        columns = ("recordType", "pairId", "sourceId", "classification", "relation", "site", "a", "b",
                   "beforeStatus", "afterStatus", "beforeSeconds", "afterSeconds", "deltaSeconds",
                   "reasons", "addedAlerts", "removedAlerts", "kind", "pointMeters", "modelEdgeIds", "evidence")
        comparison = report["comparison"]
        rows = [dict(row, recordType="route_change") for row in comparison["changes"]]
        for side, change in (("before", "onlyFlaggedInBaseline"), ("after", "onlyFlaggedInTarget")):
            ids = set(comparison["sourceFindings"][change] or ())
            for item in report[side]["sourceAudit"]["findings"]:
                if item["id"] in ids:
                    rows.append(dict(item, recordType="source_change", sourceId=item["id"], classification=change))
        return columns, rows
    audit = report["audit"]
    measures = {r["id"]: r for r in audit["measurements"]}
    columns = ("recordType", "pairId", "sourceId", "kind", "priority", "relation", "site", "a", "b", "pointA",
               "pointB", "pointMeters", "status", "straightMeters", "lengthMeters", "travelSeconds", "waitSeconds",
               "crossingCount", "edgeIds", "modelEdgeIds", "sourceWayId", "message", "evidence")
    rows = []
    for item in audit["findings"]:
        measure = measures[item["pairId"]]
        a, b = (audit["samples"][measure[k]] for k in ("a", "b"))
        rows.append({**measure, **item, "recordType": "route", "pointA": a["pointMeters"], "pointB": b["pointMeters"]})
    for item in audit["sourceAudit"]["findings"]:
        rows.append(dict(item, recordType="source", sourceId=item["id"], priority="review"))
    return columns, rows


def save(path, report, *, csv_format=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig" if csv_format else "utf-8", newline="",
                                dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temp = Path(stream.name)
            if csv_format:
                columns, rows = csv_view(report)
                writer = csv.writer(stream)
                writer.writerow(columns)
                for row in rows:
                    values = [row.get(key) for key in columns]
                    writer.writerow(json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                                    if isinstance(v, (list, dict, tuple)) else v for v in values)
            else:
                json.dump(report, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                stream.write("\n")
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def print_summary(report, show):
    audits = [report["audit"]] if report["mode"] == "audit" else [report["before"], report["after"]]
    for audit in audits:
        p, net = audit["package"], audit["network"]
        main = net["largestComponent"] or {"edgeCount": 0}
        status = audit["statusCounts"]
        contexts = sum(f["priority"] == "context" for f in audit["findings"])
        source = audit["sourceAudit"]
        print(f"{p['id']}  {p['version']}  |  {net['nodeCount']} 节点，{net['edgeCount']} 条边，"
              f"{net['edgeBearingComponentCount']} 个有边分量，孤立节点 {net['isolatedNodeCount']} 个，"
              f"最大分量 {main['edgeCount']} 条边")
        print(f"  {audit['sampleCount']} 个锚点，{audit['pairCount']} 对探针，"
              f"可达 {status.get('reachable', 0)}，跨分量 {status.get('unreachable', 0)}，"
              f"预算未完成 {status.get('budget_exhausted', 0)}")
        coverage = source["coverage"]
        print(f"  路线待核 {len(audit['findings']) - contexts} 条，限制提示 {contexts} 条，"
              f"源数据待核 {len(source['findings'])} 条")
        if coverage["status"] == "checked":
            print(f"  OSM 快照绑定到 {coverage['boundFourArmSites']} 处四向模型，"
                  f"已核对 {coverage['checkedArms']} 条来路，未定位 {coverage['unresolvedSites']} 处路口")
        else:
            print(f"  OSM 来路核对无覆盖  {coverage['reason']}")
    if report["mode"] == "audit":
        audit = report["audit"]
        measures = {r["id"]: r for r in audit["measurements"]}
        issues = [(row["priority"], "route", row) for row in audit["findings"]]
        issues.extend(("review", "source", row) for row in audit["sourceAudit"]["findings"])
        rank = {"high": 0, "review": 1, "context": 2}
        issues.sort(key=lambda item: (rank[item[0]], item[1] != "source"))
        for priority, origin, row in issues[:show]:
            if origin == "source":
                print(f"  [{priority}/{row['kind']}] {row.get('site') or row['id']}  "
                      f"OSM way {row['sourceWayId']}  {row.get('pointMeters')}")
                continue
            measure = measures[row["pairId"]]
            a = audit["samples"][measure["a"]]
            b = audit["samples"][measure["b"]]
            print(f"  [{priority}/{row['kind']}] {measure['site'] or measure['relation']}  "
                  f"{a['nodeId'] or a['edgeId']} → {b['nodeId'] or b['edgeId']}  {row['message']}")
            if measure["status"] == "reachable":
                print(f"    直线 {measure['straightMeters']:.0f} 米，沿路 {measure['lengthMeters']:.0f} 米，"
                      f"{measure['travelSeconds']:.0f} 秒，含等待 {measure['waitSeconds']:.0f} 秒")
    else:
        c = report["comparison"]["summary"]
        print(f"双版比较  退化 {c['regressionCount']}，改善 {c['improvementCount']}（两者均含混合项 {c['mixedCount']}），"
              f"不可比 {c['incomparableCount']}，未判定 {c['unknownCount']}，新增覆盖 {c['newCoverageCount']}")
        source = report["comparison"]["sourceFindings"]
        if source["bothSourcesChecked"]:
            print(f"原始道路复核  仅基准版标出 {len(source['onlyFlaggedInBaseline'])} 条，"
                  f"仅目标版标出 {len(source['onlyFlaggedInTarget'])} 条")
        order = {"regression": 0, "mixed": 1, "improvement": 2, "unknown": 3, "incomparable": 4, "new_coverage": 5}
        for row in sorted(report["comparison"]["changes"], key=lambda r: order[r["classification"]])[:show]:
            print(f"  [{row['classification']}] {row['site'] or row['relation']}  "
                  f"{row['a']} → {row['b']}  {', '.join(row['reasons'])}")


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.show < 0:
        cli.error("--show 不能为负数")
    options = AuditOptions(**{f.name: getattr(args, f.name) for f in fields(AuditOptions)})
    inputs = [args.package] if args.mode == "audit" else [args.baseline, args.target]
    outputs = [p.resolve() for p in (args.output, args.csv) if p is not None]
    if len(outputs) != len(set(outputs)):
        cli.error("JSON 与 CSV 需要两个不同的输出文件")
    try:
        with ExitStack() as stack:
            graphs = []
            for source in inputs:
                directory = stack.enter_context(package_directory(source))
                graph = CalibrationGraph.load(directory, speed=options.speed, wait=options.wait)
                protected = {source.resolve(), (directory / "manifest.json").resolve()}
                protected.update(graph.region.file(k, require_exists=False) for k in graph.region.manifest["files"])
                if protected.intersection(outputs):
                    raise ValueError("报告不能覆盖输入区域包或清单登记的数据文件")
                graphs.append(graph)
            if args.mode == "audit":
                report = audit_package(graphs[0], options)
                audit = report["audit"]
                has_findings = (any(f["priority"] != "context" for f in audit["findings"])
                                or bool(audit["sourceAudit"]["findings"]))
                failed = ((args.fail_on_findings and has_findings)
                          or (args.require_single_component and audit["network"]["edgeBearingComponentCount"] != 1))
            else:
                report = compare_packages(*graphs, options, tolerance_m=args.anchor_tolerance_m,
                                          slowdown_seconds=args.slowdown_s, slowdown_ratio=args.slowdown_ratio)
                failed = args.fail_on_regression and report["comparison"]["summary"]["regressionCount"] > 0
        if args.output is not None:
            save(args.output, report)
        if args.csv is not None:
            save(args.csv, report, csv_format=True)
        print_summary(report, args.show)
        for path in outputs:
            print(path)
        return 3 if failed else 0
    except (OSError, ValueError, BadZipFile, KeyError) as exc:
        cli.exit(2, f"路网校准失败：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
