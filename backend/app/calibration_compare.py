"""Compare frozen calibration probes without moving them onto nearby roads."""

from collections import Counter, defaultdict
from functools import lru_cache
from math import cos, dist, hypot, isfinite, radians

from shapely.geometry import LineString, Point

from .walking_types import access_mode, is_walkway


def _coordinate_frame(graph):
    manifest = graph.region.manifest
    header = graph.header
    key = 'originWgs84' if 'originWgs84' in header else 'originBd09'
    origin = header.get(key)
    if isinstance(origin, dict):
        origin = (origin.get('lng'), origin.get('lat'))
    if (not isinstance(origin, (list, tuple)) or len(origin) != 2 or
            not all(isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v) for v in origin)):
        raise ValueError('跨版本比较需要明确的区域坐标原点')
    system = manifest.get('coordinateSystem', {})
    axis = system.get('engine', 'local-meters-east-north')
    return manifest['id'], key, tuple(origin), axis


def _same_side(old, new):
    if not is_walkway(new) or access_mode(old) != access_mode(new):
        return False
    if any(old.get(k) != new.get(k) for k in ('side', 'streetBlockId', 'sharedWayType')):
        return False
    return all(old.get(k) == new.get(k) for k in ('sourceWayId', 'sourceMajorEdgeId')
               if old.get(k) is not None and new.get(k) is not None)


def _tangent(line, offset):
    start = line.interpolate(max(0.0, offset - 1)).coords[0]
    end = line.interpolate(min(line.length, offset + 1)).coords[0]
    return end[0] - start[0], end[1] - start[1]


def _orientation_matches(a, b):
    norm = hypot(*a) * hypot(*b)
    # A reversed edge may still be the same sidewalk; a transverse crossing is not.
    return norm > 0 and abs(a[0] * b[0] + a[1] * b[1]) >= cos(radians(30)) * norm


def _port_sides(graph, node):
    approaches = (graph.edges[eid] for eid in graph.incident[node])
    return {(e.get('streetBlockId'), e.get('side'), access_mode(e)) for e in approaches if is_walkway(e)}


def remap_samples(base_graph, target_graph, samples, *, tolerance_m=1.0):
    """Return {old sample id: target Sample}, {old sample id: exclusion reason}.

    Nodes retain identity. Walkway probes match their own edge or an explicitly
    declared split descendant at their old physical location. Neither a shared
    OSM way nor proximity to a parallel sidewalk is sufficient.
    """
    if not isfinite(tolerance_m) or tolerance_m < 0:
        raise ValueError('采样点最大偏移必须为非负有限数')
    if _coordinate_frame(base_graph) != _coordinate_frame(target_graph):
        raise ValueError('跨版本比较要求区域标识、坐标原点类型、坐标原点及米制轴向一致')

    children = defaultdict(list)
    for eid, edge in target_graph.edges.items():
        parent = edge.get('splitFromEdgeId')
        if parent and parent != eid:
            children[parent].append(eid)

    @lru_cache(maxsize=None)
    def descendants(root):
        pending, found = [root], set()
        while pending:
            eid = pending.pop()
            if eid not in found:
                found.add(eid)
                pending.extend(children.get(eid, ()))
        return sorted(eid for eid in found if eid in target_graph.edges)

    @lru_cache(maxsize=None)
    def base_line(eid):
        return LineString(base_graph.edges[eid]['pathMeters'])

    @lru_cache(maxsize=None)
    def target_line(eid):
        return LineString(target_graph.edges[eid]['pathMeters'])

    def match(sample):
        if sample.node_id is not None:
            node = sample.node_id
            if node not in target_graph.nodes:
                return None, 'node_removed'
            pin = target_graph.node_sample(node, sample_id=sample.id)
            if dist(pin.point, sample.point) > tolerance_m:
                return None, 'node_moved'
            old_sides, new_sides = _port_sides(base_graph, node), _port_sides(target_graph, node)
            if old_sides and new_sides and old_sides.isdisjoint(new_sides):
                return None, 'node_road_side_changed'
            return pin, None

        old = base_graph.edges[sample.edge_id]
        successor_ids = descendants(sample.edge_id)
        if not successor_ids:
            return None, 'edge_removed'
        roads = [eid for eid in successor_ids if _same_side(old, target_graph.edges[eid])]
        if not roads:
            return None, 'edge_semantics_changed'
        if sample.edge_id in roads and old['pathMeters'] == target_graph.edges[sample.edge_id]['pathMeters']:
            return target_graph.pin(sample.edge_id, sample.offset_m, sample_id=sample.id), None

        at = Point(sample.point)
        tangent = _tangent(base_line(sample.edge_id), sample.offset_m)
        candidates = []
        for eid in roads:
            line = target_line(eid)
            offset = line.project(at)
            distance = line.distance(at)
            if distance <= tolerance_m and _orientation_matches(tangent, _tangent(line, offset)):
                edge = target_graph.edges[eid]
                endpoint = edge['from'] if offset < 1e-7 else edge['to'] if line.length - offset < 1e-7 else None
                candidates.append((distance, eid, offset, endpoint))
        if not candidates:
            return None, 'edge_geometry_changed'
        candidates.sort()
        best = candidates[0]
        # At an exact split both successor pins describe the same graph node.
        # Geometrically coincident but topologically distinct successors are ambiguous.
        ties = [c for c in candidates[1:] if c[0] - best[0] < 1e-7]
        if any(best[3] is None or c[3] != best[3] for c in ties):
            return None, 'ambiguous_split'
        # GEOS and math.dist can round total arclength differently at the last vertex.
        offset = min(best[2], target_graph.lengths[best[1]])
        return target_graph.pin(best[1], offset, sample_id=sample.id), None

    mapped, unmatched = {}, {}
    for sample in samples:
        pin, reason = match(sample)
        if pin is None:
            unmatched[sample.id] = reason
        else:
            mapped[sample.id] = pin
    return mapped, unmatched


def compare_results(base_rows, target_rows, unmatched, *, slowdown_seconds=60.0, slowdown_ratio=1.5):
    """Compare complete measured rows (id, a, b, status, travelSeconds, alerts).

    Alerts are stable codes. Unfinished searches and target-only probes do not
    establish a repair or a regression. Significant time shifts must satisfy
    both the absolute and relative thresholds under identical request costs.
    """
    if (not isfinite(slowdown_seconds) or slowdown_seconds < 0 or
            not isfinite(slowdown_ratio) or slowdown_ratio < 1):
        raise ValueError('耗时变化阈值必须非负，倍数必须不小于 1')
    before = {r['id']: r for r in base_rows}
    after = {r['id']: r for r in target_rows}
    if len(before) != len(base_rows) or len(after) != len(target_rows):
        raise ValueError('点对编号重复，无法跨版本比较')

    changes, counts = [], Counter()
    def significant_shift(t0, t1):
        return (t0 != t1 and abs(t1 - t0) >= slowdown_seconds and
                max(t0, t1) >= min(t0, t1) * slowdown_ratio)

    for pair_id in sorted(before.keys() | after.keys()):
        old, new = before.get(pair_id, {}), after.get(pair_id, {})
        row = old or new
        a, b = row['a'], row['b']
        was, now = old.get('status'), new.get('status')
        t0, t1 = old.get('travelSeconds'), new.get('travelSeconds')
        reasons, added, removed = [], [], []
        delta = None
        if not old:
            classification, reasons = 'new_coverage', ['target_only_probe']
        elif a in unmatched or b in unmatched:
            classification = 'incomparable'
            reasons = sorted({unmatched[key] for key in (a, b) if key in unmatched})
        elif new and {a, b} != {new['a'], new['b']}:
            classification, reasons = 'incomparable', ['pair_anchors_changed']
        elif was not in ('reachable', 'unreachable') or now not in ('reachable', 'unreachable'):
            classification = 'unknown'
            reasons = [f'{label}_{state or "not_measured"}' for label, state in (('base', was), ('target', now))
                       if state not in ('reachable', 'unreachable')]
        elif new.get('historicalExpectationOnly'):
            # The target no longer declares this junction constraint. Reachability
            # and time between fixed anchors remain comparable independently.
            reasons = ['target_rule_not_declared']
            if now != was:
                classification = 'improvement' if now == 'reachable' else 'regression'
                reasons.append('newly_reachable' if now == 'reachable' else 'newly_unreachable')
            else:
                classification = 'incomparable'
                if now == 'reachable':
                    delta = t1 - t0
                    if significant_shift(t0, t1):
                        classification = 'regression' if delta > 0 else 'improvement'
                        reasons.append('slower' if delta > 0 else 'faster')
        else:
            old_alerts, new_alerts = set(old.get('alerts', ())), set(new.get('alerts', ()))
            added, removed = sorted(new_alerts - old_alerts), sorted(old_alerts - new_alerts)
            regression, improvement = bool(added), bool(removed)
            if added:
                reasons.append('alerts_added')
            if removed:
                reasons.append('alerts_cleared')
            if was != now:
                reasons.append('newly_unreachable' if now == 'unreachable' else 'newly_reachable')
                regression |= now == 'unreachable'
                improvement |= now == 'reachable'
            elif now == 'reachable':
                delta = t1 - t0
                if significant_shift(t0, t1):
                    reasons.append('slower' if delta > 0 else 'faster')
                    # Restoring a wait may fix a shortcut. Time alone must not
                    # override a specific alert which appeared or disappeared.
                    if not added and not removed:
                        regression, improvement = delta > 0, delta < 0
            if regression and improvement:
                classification = 'mixed'
            elif regression:
                classification = 'regression'
            elif improvement:
                classification = 'improvement'
            else:
                classification = 'unchanged'
        counts[classification] += 1
        if classification != 'unchanged':
            changes.append(dict(pairId=pair_id, a=a, b=b, relation=row.get('relation'), site=row.get('site'),
                                classification=classification, reasons=reasons, beforeStatus=was, afterStatus=now,
                                beforeSeconds=t0, afterSeconds=t1, deltaSeconds=delta, addedAlerts=added,
                                removedAlerts=removed))

    total = sum(counts.values())
    summary = dict(total=total, basePairCount=len(before), targetPairCount=len(after),
                   comparableCount=total - counts['new_coverage'] - counts['incomparable'] - counts['unknown'],
                   regressionCount=counts['regression'] + counts['mixed'],
                   improvementCount=counts['improvement'] + counts['mixed'], mixedCount=counts['mixed'],
                   incomparableCount=counts['incomparable'], unknownCount=counts['unknown'],
                   newCoverageCount=counts['new_coverage'], unchangedCount=counts['unchanged'])
    return {'summary': summary, 'changes': changes}
