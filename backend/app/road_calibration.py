"""Coordinate offline road-network measurements on fixed walkway and junction anchors."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from math import dist

from shapely.geometry import Point
from shapely.strtree import STRtree

from .calibration_compare import compare_results, remap_samples
from .calibration_signals import build_plan, classify
from .calibration_source import audit_source
from .walking_types import is_shared_walkway


@dataclass(frozen=True)
class AuditOptions:
    spacing: float = 100.0
    radius: float = 250.0
    neighbors: int = 4
    speed: float = 1.3
    wait: float = 20.0
    max_settled: int = 5000
    detour_ratio: float = 3.0
    extra_meters: float = 100.0
    extra_seconds: float = 60.0


def _sample_record(graph, sample):
    record = {"id": sample.id, "pointMeters": list(sample.point), "nodeId": sample.node_id,
              "edgeId": sample.edge_id, "offsetMeters": sample.offset_m,
              "componentId": graph.component(sample)}
    if sample.edge_id is not None:
        edge = graph.edges[sample.edge_id]
        record.update(side=edge.get("side"), streetBlockId=edge.get("streetBlockId"))
    return record


class ComponentEnds:
    """Offer nearby dead ends as inspection locations, never as inferred connections."""

    def __init__(self, graph):
        self.nodes = graph.nodes
        self.ends = defaultdict(list)
        for node_id in sorted(graph.nodes):
            if len(graph.incident[node_id]) == 1:
                self.ends[graph.components[node_id]].append(node_id)
        self.trees = {}

    def nearest(self, component, other_point):
        ends = self.ends.get(component)
        if not ends:
            return None
        if component not in self.trees:
            self.trees[component] = STRtree([Point(self.nodes[n]["xMeters"], self.nodes[n]["yMeters"])
                                             for n in ends])
        tree = self.trees[component]
        # A few symmetric cul-de-sacs may tie. Stable IDs keep repeated reports comparable.
        indexes = tree.query_nearest(Point(other_point), all_matches=True)
        node_id = min(ends[int(i)] for i in indexes)
        node = self.nodes[node_id]
        return {"nodeId": node_id, "pointMeters": [node["xMeters"], node["yMeters"]]}


def _measure(graph, samples, pairs, options, notes, *, historical=frozenset()):
    targets_by_origin = defaultdict(set)
    for pair in pairs:
        targets_by_origin[pair.a].add(pair.b)
    by_origin = {}
    for origin, target_ids in targets_by_origin.items():
        targets = [samples[key] for key in sorted(target_ids)]
        by_origin[origin] = graph.routes(samples[origin], targets, max_settled=options.max_settled)
    routes = {p.id: by_origin[p.a][p.b] for p in pairs}
    current_rules = [p for p in pairs if p.id not in historical]
    findings = classify(graph, current_rules, samples, routes, speed=options.speed,
                        detour_ratio=options.detour_ratio, extra_meters=options.extra_meters,
                        extra_seconds=options.extra_seconds)
    network = graph.summary()
    components = {r["componentId"]: r for r in network["components"]}
    anchors_per_component = Counter(graph.component(s) for s in samples.values())
    intercomponent_probes = Counter()
    for p in pairs:
        first, second = graph.component(samples[p.a]), graph.component(samples[p.b])
        if first != second:
            intercomponent_probes.update((first, second))
    for cid, component in components.items():
        component["sampleCount"] = anchors_per_component[cid]
        component["crossComponentPairCount"] = intercomponent_probes[cid]
        node = graph.nodes[cid]
        component["representativePointMeters"] = [node["xMeters"], node["yMeters"]]
    by_id = {p.id: p for p in pairs}
    alerts, contexts = defaultdict(list), defaultdict(list)
    evidence_ids = set()
    for entry in findings:
        p = by_id[entry["pairId"]]
        (contexts if entry["priority"] == "context" else alerts)[p.id].append(entry["kind"])
        details = entry["evidence"]
        if p.relation == "branch_gap":
            branch = details["branchNodeId"]
            details["branchEdgeIds"] = [eid for eid in graph.incident[branch] if is_shared_walkway(graph.edges[eid])]
            evidence_ids.update(details["branchEdgeIds"])
        evidence_ids.update(details.get("unpaidPathEdgeIds", []))
        evidence_ids.update(details.get("oppositeCurbEdgeIds", []))
        evidence_ids.update(details.get("terminalApproachEdgeIds", []))
        if details.get("branchEdgeId"):
            evidence_ids.add(details["branchEdgeId"])
        # For two pinned ports the effect of a single hypothetical direct
        # connector on *this* OD has a closed form; no graph mutation is needed.
        if (p.relation == "crossing" and p.requirement in ("recorded", "observed")
                and not details.get("accessOrGradeTags")
                and entry["kind"] in ("missing_connector", "disconnected", "separate_components_review", "detour")
                and routes[p.id]["status"] != "budget_exhausted"):
            a, b = samples[p.a], samples[p.b]
            length = dist(a.point, b.point)
            if length >= 0.05:
                time = length / options.speed + options.wait
                old = routes[p.id].get("travelSeconds")
                groups = sorted({graph.component(a), graph.component(b)})
                details["hypotheticalDirectCrossing"] = {
                    "lengthMeters": length, "waitSeconds": options.wait, "edgeSeconds": time,
                    "pairSecondsWithLink": time if old is None else min(old, time),
                    "joinedComponents": groups if len(groups) == 2 else [],
                    "joinedComponentEdgeCounts": [components[k]["edgeCount"] for k in groups] if len(groups) == 2 else []}
    ends = ComponentEnds(graph)
    rows = []
    for p in pairs:
        route = routes[p.id]
        a, b = samples[p.a], samples[p.b]
        row = {"id": p.id, "a": p.a, "b": p.b, "relation": p.relation, "site": p.site,
               "expectedEdgeId": p.expected_edge_id, "basis": p.requirement,
               "straightMeters": dist(a.point, b.point), **route, "alerts": sorted(set(alerts[p.id])),
               "contextCodes": sorted(set(contexts[p.id]))}
        if p.id in historical:
            row["historicalExpectationOnly"] = True
        if row["alerts"] or row["contextCodes"]:
            evidence_ids.update(route.get("edgeIds", ()))
            evidence_ids.update(e for e in (a.edge_id, b.edge_id, p.expected_edge_id) if e in graph.edges)
            if route["status"] == "unreachable":
                row["nearestDeadEndsToOppositeSample"] = [
                    ends.nearest(graph.component(a), b.point), ends.nearest(graph.component(b), a.point)]
        rows.append(row)
    manifest = graph.region.manifest
    findings.sort(key=lambda f: ({"high": 0, "review": 1, "context": 2}.get(f["priority"], 3),
                                 f["kind"], f["pairId"]))
    source = audit_source(graph)
    for entry in source["findings"]:
        evidence_ids.update(e for e in entry.get("modelEdgeIds", ()) if e in graph.edges)
    return {
        "package": {"id": manifest["id"], "version": manifest["version"],
                    "packageVersionId": graph.region.data_version, "graphRevision": graph.region.revision,
                    "schemaVersion": manifest["packageSchemaVersion"]},
        "network": network, "plan": notes, "sourceAudit": source,
        "sampleCount": len(samples), "pairCount": len(rows),
        "statusCounts": dict(sorted(Counter(r["status"] for r in rows).items())),
        "findingCounts": dict(sorted(Counter(f["kind"] for f in findings).items())),
        "samples": {key: _sample_record(graph, samples[key]) for key in sorted(samples)},
        "findings": findings, "measurements": rows,
        "evidenceEdges": {key: {k: graph.edges[key][k] for k in
                                 ("from", "to", "kind", "pathMeters", "side", "streetBlockId", "waitSeconds")
                                 if k in graph.edges[key]} for key in sorted(evidence_ids)},
    }


def _plan(graph, seeds, options):
    return build_plan(graph, seeds, radius=options.radius, neighbors=options.neighbors)


def audit_package(graph, options):
    seeds = graph.samples(options.spacing)
    samples, pairs, notes = _plan(graph, seeds, options)
    return {"schemaVersion": 1, "mode": "audit", "parameters": asdict(options),
            "audit": _measure(graph, samples, pairs, options, notes)}


def compare_packages(base, target, options, *, tolerance_m, slowdown_seconds, slowdown_ratio):
    seeds = list(base.samples(options.spacing))
    anchors, pairs, notes = _plan(base, seeds, options)
    mapped, unmatched = remap_samples(base, target, anchors.values(), tolerance_m=tolerance_m)
    # Replay the baseline's spatial pairs, even if another point became a closer
    # neighbour. Separately discover new *directed* probes in the target model.
    target_samples, candidates, target_notes = _plan(
        target, [mapped[s.id] for s in seeds if s.id in mapped], options)
    target_pairs = {p.id: p for p in pairs if p.a in mapped and p.b in mapped}
    current = set()
    for p in candidates:
        if p.relation not in ("nearby", "same_block"):
            target_pairs[p.id] = p
            current.add(p.id)
    # A dead-end probe still asks a valid spatial question after a new turn
    # connects the branch. Keep comparing its travel cost after that repair.
    historical = {p.id for p in target_pairs.values()
                  if p.relation not in ("nearby", "same_block", "branch_gap") and p.id not in current}
    target_samples.update(mapped)
    target_notes = {**target_notes, "pairCountsByRelation": dict(Counter(p.relation for p in target_pairs.values())),
                    "targetedSampleCount": len(target_samples) - target_notes["uniformSampleCount"],
                    "historicalPairCount": len(historical)}
    before = _measure(base, anchors, pairs, options, notes)
    after = _measure(target, target_samples, list(target_pairs.values()), options, target_notes,
                     historical=historical)
    changes = compare_results(before["measurements"], after["measurements"], unmatched,
                              slowdown_seconds=slowdown_seconds, slowdown_ratio=slowdown_ratio)
    def source_ids(audit):
        return {f["id"] for f in audit["sourceAudit"]["findings"]}
    old_ids, new_ids = source_ids(before), source_ids(after)
    source_checked = all(a["sourceAudit"]["coverage"]["status"] == "checked" for a in (before, after))
    changes["sourceFindings"] = {
        "bothSourcesChecked": source_checked,
        "onlyFlaggedInBaseline": sorted(old_ids - new_ids) if source_checked else None,
        "onlyFlaggedInTarget": sorted(new_ids - old_ids) if source_checked else None,
        "flaggedInBoth": sorted(old_ids & new_ids)}
    return {"schemaVersion": 1, "mode": "compare", "parameters": {
                **asdict(options), "anchorToleranceMeters": tolerance_m,
                "slowdownSeconds": slowdown_seconds, "slowdownRatio": slowdown_ratio},
            "before": before, "after": after, "unmatchedSamples": unmatched, "comparison": changes}
