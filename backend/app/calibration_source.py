"""Compare live, bound junction arms with a declared local OSM road snapshot."""
from collections import defaultdict
import hashlib
import json
import math
import re


def _asset(region, role):
    raw = region.read_asset(role)
    if hashlib.sha256(raw).hexdigest() != region.manifest["sha256"][role]:
        raise ValueError(f"路网校准来源附件校验和不一致：{role}")
    return json.loads(raw)


def _way_id(e):
    if isinstance(e.get("sourceWayId"), int):
        return e["sourceWayId"]
    # Producer-generated segment ID. A name or spatially closest road is not a binding.
    for key in ("sourceMajorEdgeId", "id"):
        match = re.match(r"^(?:yp:)?w:(\d+):", e.get(key) or "")
        if match:
            return int(match[1])
    return None


def _direction(way, n, xy):
    """Direction of one-way traffic along the source line at a specific junction."""
    sign = {"yes": 1, "1": 1, "true": 1, "-1": -1}.get(way["tags"].get("oneway"))
    seq = way["nodes"]
    if not sign or seq.count(n) != 1 or len(seq) < 2:
        return None
    i = seq.index(n)
    a, b = xy.get(seq[max(0, i-1)]), xy.get(seq[min(len(seq)-1, i+1)])
    if a is None or b is None or math.dist(a, b) == 0:
        return None
    d = math.dist(a, b)
    return tuple(sign * (v-u)/d for u, v in zip(a, b))


def _ordinary_ground(tags):
    return (str(tags.get("layer", 0)) == "0" and str(tags.get("level", 0)) == "0"
            and all(tags.get(k, "no") == "no" for k in ("bridge", "tunnel", "junction", "indoor")))


def _same_ground_pair(a, b, near, far, xy):
    # Two separately referenced, opposite one-way carriageways on the same floor.
    ta, tb = a["tags"], b["tags"]
    if not ((ta.get("name") and ta["name"] == tb.get("name")) or
            (ta.get("ref") and ta["ref"] == tb.get("ref"))):
        return False
    if not _ordinary_ground(ta) or not _ordinary_ground(tb):
        return False
    da, db = _direction(a, near, xy), _direction(b, far, xy)
    return da and db and da[0]*db[0] + da[1]*db[1] < -0.8


def _ports(g, record):
    """Select only four explicitly paired *live* approach groups."""
    groups = defaultdict(list)
    bindings = {}
    for p in record.get("ports", []):
        n, e = p.get("nodeId"), g.edges.get(p.get("edgeId"))
        if (not isinstance(p.get("id"), str) or not e or
                e["kind"] != "walkway" or n not in (e["from"], e["to"])):
            return {}
        bindings[p["id"]] = n
        group = p.get("approachId") or p["id"].rsplit("-", 1)[0]
        groups[group].append((n, e))
    if (len(groups) != 4 or any(len(v) != 2 for v in groups.values()) or
            len(set(bindings.values())) != 8 or not record.get("connectors")):
        return {}
    for c in record.get("connectors", []):
        e = g.edges.get(c.get("edgeId"))
        if (not e or e["kind"] != c.get("kind") or
                {e["from"], e["to"]} != {bindings.get(c.get("fromPort")), bindings.get(c.get("toPort"))}):
            return {}
    return groups


def _entry_tags(tags):
    return {k: v for k, v in tags.items() if k in
            ("foot", "access", "barrier", "entrance", "foot:conditional", "access:conditional")}


def audit_source(graph):
    """A missing continuation is evidence about the source snapshot, not site access."""
    region = graph.region
    roles = region.manifest.get("files", {}) if region is not None else {}
    role = next((k for k in ("extensionRawOsm", "rawRoadsOsm", "rawOsm") if k in roles), None)
    coverage = {"status": "unavailable", "sourceRole": role, "boundFourArmSites": 0,
                "checkedArms": 0, "unresolvedSites": 0, "scope": "live annotated four-arm ports"}
    report = {"coverage": coverage, "findings": []}
    if role is None:
        coverage["reason"] = "no_declared_road_osm_snapshot"
        return report
    document = _asset(region, role)
    origin = graph.header.get("originWgs84")
    if (not isinstance(origin, dict) or not all(isinstance(origin.get(k), (int, float))
            and math.isfinite(origin[k]) for k in ("lng", "lat")) or not -90 < origin["lat"] < 90 or
            region.manifest.get("coordinateSystem", {}).get("engine", "local-meters-east-north") != "local-meters-east-north"):
        coverage["reason"] = "no_local_wgs84_frame"
        return report
    if not isinstance(document, dict) or not isinstance(document.get("elements"), list):
        raise ValueError(f"道路来源附件缺少 OSM elements 数组：{role}")
    elements = document["elements"]
    ways = {e["id"]: e for e in elements if e.get("type") == "way" and e.get("tags", {}).get("highway")}
    nodes = {n["id"]: n for n in elements if n.get("type") == "node"}
    factor = 111320 * math.cos(math.radians(origin["lat"]))
    xy = {n: ((v["lon"] - origin["lng"]) * factor, (v["lat"] - origin["lat"]) * 111320)
          for n, v in nodes.items() if isinstance(v.get("lon"), (int, float)) and isinstance(v.get("lat"), (int, float))}
    incidence = defaultdict(set)
    for wid, w in ways.items():
        for n in w["nodes"]:
            incidence[n].add(wid)

    source = graph.header.get("sourceGraph") or {}
    records = [*source.get("manualJunctionAnnotations", []), *source.get("automaticJunctionDrafts", [])]
    bounds = None
    if "sourceAcquisitionReport" in roles:
        receipt = _asset(region, "sourceAcquisitionReport")
        if isinstance(receipt, dict) and receipt.get("sourceSha256") == region.manifest["sha256"][role]:
            box = receipt.get("queryBoundsWgs84")
            if isinstance(box, list) and len(box) == 4 and all(isinstance(v, (float, int)) for v in box):
                bounds = box
    coverage.update(status="checked", osmBase=document.get("osm3s", {}).get("timestamp_osm_base"),
                    sourceSha256=region.manifest["sha256"][role],
                    annotatedSites=len(records), sourceQueryBoundsWgs84=bounds)
    for r in records:
        groups = _ports(graph, r)
        if not groups:
            continue
        coverage["boundFourArmSites"] += 1
        center = r.get("centerMeters")
        # Use the original approach group bindings to identify the shared source
        # junction even when its modelled exterior curbs come from two carriageways.
        raw_ids = {_way_id({"id": eid}) for a in r.get("approachGroups", []) for eid in a.get("edgeIds", [])}
        if not raw_ids:
            raw_ids = {_way_id(e) for ports in groups.values() for _, e in ports}
        if (None in raw_ids or len(raw_ids) < 2 or not raw_ids <= ways.keys() or
                not isinstance(center, list) or len(center) != 2 or
                any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in center)):
            coverage["unresolvedSites"] += 1
            continue
        shared = set.intersection(*(set(ways[wid]["nodes"]) for wid in raw_ids))
        centers = [n for n in shared if n in xy and math.dist(xy[n], center) <= 7]
        if len(centers) != 1:
            coverage["unresolvedSites"] += 1
            continue
        near = centers[0]
        for arm, ports in groups.items():
            bound = {_way_id(e) for _, e in ports}
            if len(bound) != 1 or not bound <= ways.keys():
                continue
            wid = next(iter(bound))
            seq = ways[wid]["nodes"]
            if near not in seq:
                continue
            coverage["checkedArms"] += 1
            if len(seq) < 2 or near not in (seq[0], seq[-1]) or any(n not in xy for n in seq):
                continue
            tags = ways[wid]["tags"]
            if not _ordinary_ground(tags):
                continue
            far = seq[-1] if near == seq[0] else seq[0]
            length = sum(math.dist(xy[a], xy[b]) for a, b in zip(seq, seq[1:]))
            if far == near or not 0 < length <= 60 or any(incidence[n] - {wid} for n in seq[1:-1]):
                continue
            ends = [e["to"] if n == e["from"] else e["from"] for n, e in ports]
            if any(len(graph.incident[n]) != 1 or
                   math.dist((graph.nodes[n]["xMeters"], graph.nodes[n]["yMeters"]), xy[far]) > 12
                   for n in ends):
                continue
            near_ways, far_ways = incidence[near]-{wid}, incidence[far]-{wid}
            # If the far source node has a continuing side street, walk link or
            # service road, it cannot support this particular missing-arm finding.
            if not far_ways or not all(any(_same_ground_pair(ways[a], ways[b], near, far, xy)
                                           for a in near_ways if a != b) for b in far_ways):
                continue
            inside = bounds is not None and all(
                bounds[0] + 60/111320 < nodes[n]["lat"] < bounds[2] - 60/111320
                and bounds[1] + 60/factor < nodes[n]["lon"] < bounds[3] - 60/factor
                for n in (near, far))
            report["findings"].append({
                "id": f"median-stub:{near}:{far}:{wid}", "kind": "possible_median_stub_arm",
                "site": r["id"], "arm": arm, "pointMeters": list(xy[near]), "sourceRole": role,
                "sourceWayId": wid, "sourceNodeIds": [near, far], "sourceLengthMeters": length,
                "wayEntryTags": _entry_tags(tags),
                "nodeEntryTags": {str(n): _entry_tags(nodes[n].get("tags", {})) for n in (near, far)
                                  if _entry_tags(nodes[n].get("tags", {}))},
                "otherSourceWayIdsAtNearEnd": sorted(near_ways), "otherSourceWayIdsAtFarEnd": sorted(far_ways),
                "modelNodeIds": ends, "modelEdgeIds": sorted(e["id"] for _, e in ports),
                "sourceCoverage": "inside_query_bounds" if inside else "extent_unconfirmed_or_near_boundary",
                "evidence": "两条绑定步道都终止于短段另一端。源快照中短段接到对向车行幅，远端没有独立来路。"
                            "请复核源快照范围、现场来路及独立步行入口。"})
    if not coverage["boundFourArmSites"]:
        coverage.update(status="unavailable", reason="no_live_four_arm_annotations")
    elif not coverage["checkedArms"]:
        coverage.update(status="unavailable", reason="no_resolved_source_arms")
    return report
