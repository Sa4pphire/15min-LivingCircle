"""Spatial and junction probes for offline pedestrian graph calibration."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from heapq import nsmallest
from itertools import combinations
import math
from statistics import median

from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from .refinement_inputs import build_refinement_inputs
from .walking_types import is_separated_walkway, is_shared_walkway


BRANCH_GAP_RADIUS_METERS = 12.0


@dataclass(frozen=True)
class ProbePair:
    id: str
    a: str
    b: str
    relation: str
    site: str | None = None
    expected_edge_id: str | None = None
    requirement: str = 'geometry_hint'
    bounds: tuple | None = None


def _pair(a, b, relation, site=None, expected_edge_id=None, requirement='geometry_hint', bounds=None):
    a, b = sorted((a, b))
    raw = '\0'.join((relation, a, b)).encode()
    return ProbePair('pair-' + sha256(raw).hexdigest()[:24], a, b, relation,
                     site, expected_edge_id, requirement, bounds)


def _rectangle(points):
    x, y = zip(*points)
    # Include short residual stubs without treating a walk around the block as a local bypass.
    return min(x)-3, min(y)-3, max(x)+3, max(y)+3


def _location(g, n):
    return g.nodes[n]['xMeters'], g.nodes[n]['yMeters']


def _nearby_pairs(g, samples, radius, neighbors):
    cells = defaultdict(list)

    def cell(p):
        return math.floor(p[0]/radius), math.floor(p[1]/radius)

    for sample in samples:
        cells[cell(sample.point)].append(sample)
    for sample in samples:
        x, y = cell(sample.point)
        candidates = []
        for cx in range(x-1, x+2):
            for cy in range(y-1, y+2):
                for target in cells[cx, cy]:
                    if target.id != sample.id:
                        d = math.dist(sample.point, target.point)
                        if d <= radius:
                            candidates.append((d, target.id, target))
        for _, _, target in nsmallest(neighbors, candidates, key=lambda item: item[:2]):
            e, f = g.edges[sample.edge_id], g.edges[target.edge_id]
            same = (e.get('streetBlockId') and e.get('streetBlockId') == f.get('streetBlockId')
                    and e.get('side') == f.get('side'))
            yield _pair(sample.id, target.id, 'same_block' if same else 'nearby')


def _branch_sides(g, a, b):
    for first, second in ((a,b), (b,a)):
        shared = [g.edges[i] for i in g.incident[first] if is_shared_walkway(g.edges[i])]
        main = [g.edges[i] for i in g.incident[second] if is_separated_walkway(g.edges[i])]
        if len(shared) == 1 and main and len({(e.get('streetBlockId'), e.get('side')) for e in main}) == 1:
            return first, second, shared[0], main
    return None


def _branch_gap_probes(g, fixed, pairs):
    """Project unconnected shared-way tips onto unique nearby separated walkways."""
    curbs = sorted(eid for eid, e in g.edges.items() if is_separated_walkway(e))
    ambiguous = 0
    if not curbs:
        return ambiguous
    lines = [LineString(g.edges[eid]['pathMeters']) for eid in curbs]
    tree = STRtree(lines)
    for node, incident in g.incident.items():
        # A tip already attached to a turn, crossing or another road has degree >= 2.
        if len(incident) != 1 or not is_shared_walkway(g.edges[incident[0]]):
            continue
        start = g.node_sample(node)
        location = Point(start.point)
        indexes = tree.query_nearest(location, max_distance=BRANCH_GAP_RADIUS_METERS, all_matches=True)
        if len(indexes) > 1:
            ambiguous += 1
        if len(indexes) != 1:
            continue
        index = int(indexes[0])
        eid = curbs[index]
        offset = min(lines[index].project(location), g.lengths[eid])
        target = g.pin(eid, offset)
        fixed[start.id], fixed[target.id] = start, target
        pair = _pair(start.id, target.id, 'branch_gap')
        pairs[pair.id] = pair
    return ambiguous


def _incomplete_rings(g):
    # On a recorded four-sided model, deleting exactly one link leaves a
    # seven-link chain. The two unmatched endpoints identify the missing link.
    policy = {'user_requested_four_arm_model', 'user_requested_four_arm_model_unverified',
              'user_requested_four_way_simulation', 'two_osm_surface_signals_four_outer_approaches_simulated_unverified'}
    visited = set()
    for seed in g.edges.values():
        if seed.get('crossingEvidence') not in policy or seed['id'] in visited:
            continue
        local = {}
        todo = [seed['id']]
        while todo:
            eid = todo.pop()
            if eid in local:
                continue
            edge = local[eid] = g.edges[eid]
            for n in (edge['from'],edge['to']):
                todo.extend(i for i in g.incident[n] if i not in local and g.edges[i]['kind'] in ('crossing','turn'))
        visited.update(local)
        if len(local) != 7:
            continue
        degree = Counter(n for e in local.values() for n in (e['from'],e['to']))
        ends = sorted(n for n,count in degree.items() if count == 1)
        if len(degree) != 8 or len(ends) != 2 or max(degree.values()) != 2:
            continue
        kinds = [e['kind'] for n in ends for e in local.values() if n in (e['from'],e['to'])]
        if len(set(kinds)) == 1:
            relation = 'same_corner' if kinds[0]=='crossing' else 'crossing'
            site = seed.get('annotationId') or seed.get('sourceNodeId')
            yield ends, relation, site, _rectangle([_location(g,n) for n in degree])


def build_plan(g, samples, *, radius=250.0, neighbors=4):
    """Generate comparable pairs independently of their reachability."""
    samples = list(samples)
    if not math.isfinite(radius) or radius <= 0 or neighbors <= 0:
        raise ValueError('候选点对半径与邻点数必须大于零')
    fixed = {s.id: s for s in samples}
    pairs = {p.id:p for p in _nearby_pairs(g, samples, radius, neighbors)}
    ambiguous_gaps = _branch_gap_probes(g, fixed, pairs)
    stale = 0
    by_site = defaultdict(set)
    branches = defaultdict(list)
    for e in g.edges.values():
        site = e.get('annotationId') or e.get('sourceNodeId')
        if site is not None and e['kind'] in ('turn','crossing'):
            by_site[str(site)].update((e['from'], e['to']))
    site_bounds = {s:_rectangle([_location(g,n) for n in ns]) for s,ns in by_site.items()}

    def add_nodes(a, b, relation, site=None, eid=None, requirement='observed', bounds=None):
        if a == b or a not in g.nodes or b not in g.nodes:
            return
        start, end = g.node_sample(a), g.node_sample(b)
        fixed[start.id] = start
        fixed[end.id] = end
        site = str(site) if site is not None else None
        box = bounds or site_bounds.get(site) or _rectangle([start.point, end.point])
        p = _pair(start.id, end.id, relation, site, eid, requirement, box)
        rank = {'geometry_hint':0, 'observed':1, 'recorded':2}
        if p.id not in pairs or rank[p.requirement] > rank[pairs[p.id].requirement]:
            pairs[p.id] = p

    for e in g.edges.values():
        if e['kind'] not in ('turn', 'crossing'):
            continue
        a, b = e['from'], e['to']
        relation = 'crossing' if e['kind'] == 'crossing' else 'same_corner'
        site = e.get('annotationId') or e.get('sourceNodeId')
        if e['kind'] == 'turn':
            sides = _branch_sides(g, a, b)
            if sides:
                relation = 'branch_turn'
                n, curb, shared, mains = sides
                # Earlier extension snapshots split a source junction into one shared port per arm.
                sid = e.get('sourceNodeId')
                parts = n.split(':')
                if sid is None and parts[:3] == ['shared','yp','osm'] and len(parts) >= 4:
                    sid = parts[3]
                if sid is not None:
                    site = site or sid
                    branches[str(sid), mains[0].get('streetBlockId')].append(
                        (n, curb, shared, mains[0].get('side')))
        add_nodes(a, b, relation, site, e['id'])

    for (sid,_), taps in branches.items():
        for first, second in combinations(taps, 2):
            a, b = first[0], second[0]
            if (a == b or first[3] == second[3] or not first[2].get('streetBlockId')
                    or first[2]['streetBlockId'] != second[2].get('streetBlockId')):
                continue
            if math.dist(_location(g,a), _location(g,b)) <= 35:
                add_nodes(a, b, 'opposite_branches', sid, requirement='geometry_hint')

    source = g.header.get('sourceGraph') or {}
    records = list(source.get('manualJunctionAnnotations', [])) + list(source.get('automaticJunctionDrafts', []))
    for r in records:
        ports = {}
        for port in r.get('ports', []):
            n = port.get('nodeId')
            edge = g.edges.get(port.get('edgeId'))
            if edge and n in (edge['from'], edge['to']):
                ports[port['id']] = n
            else:
                stale += 1
        if not ports:
            continue
        box = _rectangle([_location(g,n) for n in ports.values()])
        for c in r.get('connectors', []):
            a, b = ports.get(c.get('fromPort')), ports.get(c.get('toPort'))
            if a is None or b is None or c.get('kind') not in ('crossing','turn'):
                continue
            relation = ('crossing' if c['kind']=='crossing' else
                        'branch_turn' if _branch_sides(g,a,b) else 'same_corner')
            add_nodes(a, b, relation, r.get('id'), c.get('edgeId'), 'recorded', box)

    # Recover same-arm candidates even if ALL crossing links were omitted.
    # Respect explicit closed-crossing decisions from the refinement editor.
    inputs = build_refinement_inputs({'nodes': list(g.nodes.values()), 'edges': list(g.edges.values())})
    closed = set()
    for item in inputs:
        if item['kind'] != 'missing_crossing' or not item['resolvable']:
            continue
        a, b = item['nodeIds']
        if (item.get('review') or {}).get('decision') == 'closed':
            closed.add(_pair(g.node_sample(a).id, g.node_sample(b).id, 'crossing').id)
        else:
            add_nodes(a, b, 'crossing', item.get('candidateId'), requirement='geometry_hint')
    for ends, relation, site, box in _incomplete_rings(g):
        add_nodes(*ends, relation, site, requirement='recorded', bounds=box)
    for pair_id in closed:
        pairs.pop(pair_id, None)

    ordered = [pairs[k] for k in sorted(pairs)]
    notes = {'uniformSampleCount':len(samples), 'targetedSampleCount':len(fixed)-len(samples),
             'pairCountsByRelation':dict(Counter(p.relation for p in ordered)), 'ignoredStalePortBindings':stale,
             'branchGapRadiusMeters':BRANCH_GAP_RADIUS_METERS, 'ambiguousBranchGapEndpointsSkipped':ambiguous_gaps,
             'reviewedClosedCrossings':len(closed)}
    return fixed, ordered, notes


def _within(edge, bounds):
    x0, y0, x1, y1 = bounds
    return all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in edge['pathMeters'])


def _unpaid_path(g, start, end, bounds):
    """Find even a slower local bypass while ignoring every crossing edge."""
    previous = {start: None}
    queue = deque([start])
    while queue:
        n = queue.popleft()
        if n == end:
            ids = []
            while previous[n] is not None:
                n, eid = previous[n]
                ids.append(eid)
            return ids[::-1]
        for eid in g.incident[n]:
            edge = g.edges[eid]
            other = edge['to'] if n == edge['from'] else edge['from']
            if other not in previous and edge['kind'] != 'crossing' and _within(edge, bounds):
                previous[other] = (n, eid)
                queue.append(other)
    return None


def _restriction_tags(g, edge_ids):
    found = set()
    for eid in edge_ids:
        edge = g.edges[eid]
        tags = edge.get('sourceTags') or {}
        for key in ('barrier','bridge','tunnel','layer','foot','access','crossing','oneway:foot'):
            value = tags.get(key)
            if (key in ('barrier','bridge','tunnel','layer','oneway:foot') and value not in (None,'no','0',0)) or (
                key in ('access','foot') and value in ('no','private','customers','permit','use_sidepath')
            ) or (key == 'crossing' and value == 'no'):
                found.add(f'{key}={value}')
        if edge.get('sourceBarrierNodeId') is not None:
            found.add('barrier-node=' + str(edge['sourceBarrierNodeId']))
    return sorted(found)


def _wrong_side(g, a, b, sidewalks):
    """Check relative sides only when independent incident tangents agree."""
    sides = _branch_sides(g, a, b)
    if not sides:
        return None
    tap, curb, shared, mains = sides
    source = _location(g, tap)
    pts = shared['pathMeters'] if shared['from'] == tap else list(reversed(shared['pathMeters']))
    outside = next((p for p in pts[1:] if math.dist(p,source) > 0.05), None)
    if outside is None:
        return None
    dist = math.dist(source,outside)
    f = min(1.0, 8.0/dist)
    outside = tuple(v+f*(w-v) for v,w in zip(source,outside))
    target = _location(g,curb)
    evidence = []
    for e in mains:
        raw = e.get('sourceMajorEdgeId')
        if not raw:
            return None
        opposite = [road for road in sidewalks[raw] if road.get('side') != e.get('side')]
        if len(opposite) != 1:
            return None
        other = min((opposite[0]['pathMeters'][0],opposite[0]['pathMeters'][-1]), key=lambda p: math.dist(p,target))
        width = math.dist(other,target)
        if not 1 <= width <= 30:
            return None
        mid = [(x+y)/2 for x,y in zip(other,target)]
        offset = sum((v-m)*(x-y)/width for v,m,x,y in zip(outside,mid,target,other))
        if offset >= -1:
            return None
        evidence.append(opposite[0]['id'])
    return {'branchEdgeId':shared['id'], 'oppositeCurbEdgeIds':evidence}


def _terminal_arm(g, a, b):
    """A short street ending on both curbs may be an interior carriageway link."""
    common = defaultdict(list)
    for node in (a, b):
        for eid in g.incident[node]:
            e = g.edges[eid]
            if not is_separated_walkway(e) or not e.get('sourceMajorEdgeId'):
                continue
            outside = e['to'] if node == e['from'] else e['from']
            if len(g.incident[outside]) == 1 and g.lengths[eid] <= 50:
                common[e['sourceMajorEdgeId']].append((node, outside, e))
    for road, ends in common.items():
        if (len(ends)==2 and {v[0] for v in ends}=={a,b}
                and {v[2].get('side') for v in ends}=={'left','right'}):
            return {'sourceRoadEdgeId':road, 'terminalNodeIds':[v[1] for v in ends],
                    'terminalApproachEdgeIds':[v[2]['id'] for v in ends]}
    return None


def _cohort(relation, distance):
    # Short curb pairs and longer city-block pairs have different typical costs.
    return relation, max(0, math.floor(math.log2(max(1,distance)/25)) + 1)


def classify(g, pairs, samples_by_id, routes, *, speed=1.3, detour_ratio=3.0, extra_meters=100.0, extra_seconds=60.0):
    """Return evidence-bearing alerts; an exhausted search never proves disconnection."""
    cohorts = defaultdict(list)
    sidewalks = defaultdict(list)
    for e in g.edges.values():
        if is_separated_walkway(e) and e.get('sourceMajorEdgeId'):
            sidewalks[e['sourceMajorEdgeId']].append(e)
    for p in pairs:
        r = routes.get(p.id, {})
        if p.relation in ('nearby','same_block') and r.get('status') == 'reachable':
            d = math.dist(samples_by_id[p.a].point, samples_by_id[p.b].point)
            cohorts[_cohort(p.relation,d)].append((r['lengthMeters']-d,r['travelSeconds']-d/speed))
    medians = {k:(median(v[0] for v in vs), median(v[1] for v in vs),len(vs))
               for k,vs in cohorts.items() if len(vs)>=5}
    alerts = []
    for p in pairs:
        r = routes.get(p.id, {})
        if p.a not in samples_by_id or p.b not in samples_by_id or r.get('status') not in ('reachable','unreachable','budget_exhausted'):
            continue
        a,b = samples_by_id[p.a],samples_by_id[p.b]
        d = math.dist(a.point,b.point)
        evidence = {'relation':p.relation,'basis':p.requirement,'straightMeters':round(d,3),
                    'site':p.site, 'status':r['status']}
        if p.expected_edge_id:
            evidence['expectedEdgeId'] = p.expected_edge_id
        if p.relation == 'branch_gap':
            curb, tip = (a, b) if a.edge_id is not None else (b, a)
            evidence.update(branchNodeId=tip.node_id, curbEdgeId=curb.edge_id, curbOffsetMeters=curb.offset_m)

        def flag(kind, priority, message, **details):
            alerts.append({'pairId':p.id,'kind':kind,'priority':priority,'message':message,
                           'evidence':{**evidence,**details}})

        typed = {'same_corner':'turn','branch_turn':'turn','crossing':'crossing'}.get(p.relation)
        candidates = []
        endpoint_edges = {eid for s in (a,b) for eid in
                          ([s.edge_id] if s.edge_id is not None else g.incident[s.node_id])}
        limits = _restriction_tags(g, endpoint_edges)
        if limits:
            evidence['accessOrGradeTags'] = limits
        if typed and a.node_id is not None and b.node_id is not None:
            direct = [g.edges[i] for i in g.incident[a.node_id]
                      if b.node_id in (g.edges[i]['from'],g.edges[i]['to']) and g.edges[i]['kind']==typed]
            candidates = [e['id'] for e in direct]
            # A split, short local equivalent can legitimately supersede the old connector ID.
            equivalent = (r['status']=='reachable' and r['crossingCount']==(1 if typed=='crossing' else 0)
                          and r['lengthMeters'] <= max(d*1.5,d+3) and p.bounds
                          and all(_within(g.edges[i],p.bounds) for i in r['edgeIds']))
            if p.requirement=='recorded' and not candidates and not equivalent:
                if limits:
                    flag('connector_access_review','context','当前端口间未见登记类型的直连，源数据含通行或层级限制，需核对登记与现状。',expectedKind=typed)
                elif r['status']=='budget_exhausted':
                    flag('direct_connector_unverified','review','当前端口间未见登记类型的直连，搜索预算耗尽，替代走法尚待核对。',expectedKind=typed)
                elif r['status']=='unreachable':
                    flag('missing_connector','high','登记连接的两个端口分属不同分量，缺少可走的连接。',expectedKind=typed)
                else:
                    flag('missing_connector','review','当前端口间未见登记类型的直连，最快路线偏离登记的局部走法，需核对替代连接。',expectedKind=typed)
            if (typed=='crossing' and p.requirement in ('recorded','observed')
                    and p.bounds and (any(e.get('waitSeconds',g.wait)>0 for e in direct)
                                      or (not direct and g.wait>0))):
                path = _unpaid_path(g,a.node_id,b.node_id,p.bounds)
                if path is not None:
                    path_limits = sorted(set(limits).union(_restriction_tags(g, path)))
                    flag('free_crossing_bypass','review' if path_limits else 'high',
                         '过街两端在路口局部可通过不含过街边的路径换侧。',
                         unpaidPathEdgeIds=path,localBoundsMeters=list(p.bounds),accessOrGradeTags=path_limits)
            if typed=='crossing' and p.site and not limits:
                terminal = _terminal_arm(g,a.node_id,b.node_id)
                if terminal:
                    flag('terminal_arm_review','review','同一条来路的两侧步道均在50米内终止。请核对短路、裁剪边界或两幅车道间的内部路段。',**terminal)
            if p.relation=='branch_turn' and not limits:
                suspect = _wrong_side(g,a.node_id,b.node_id,sidewalks)
                if suspect:
                    flag('branch_side_review','review','支路来向位于主路另一侧，需核对这条转弯边的接入侧。',**suspect)

        if r['status']=='unreachable':
            if limits:
                flag('separated_with_restriction','context','两端分属不同分量，源数据含通行或层级提示。')
            elif p.requirement=='recorded' or p.relation in ('same_block','opposite_branches'):
                flag('disconnected','high' if p.requirement=='recorded' else 'review',
                     '两端分属不同路网分量，优先核对其同侧接续或登记的路口连接。')
            elif p.relation == 'branch_gap':
                flag('branch_gap_review','review','共享小路端点靠近分离式人行道，但两者分属不同分量。请核对入口与人行道之间的实际通行条件。')
            else:
                flag('separate_components_review','review','近邻或同源端口分属不同分量，需查可通行依据。')
            continue
        if r['status']!='reachable' or limits:
            continue
        expected_wait = 0.0
        if p.relation=='crossing':
            expected_wait = min((g.edges[i].get('waitSeconds',g.wait) for i in candidates),default=g.wait)
        peer_m, peer_s, count = medians.get(_cohort(p.relation,d),(0.0,0.0,0))
        beyond_m = r['lengthMeters']-d-peer_m
        beyond_s = r['travelSeconds']-d/speed-expected_wait-peer_s
        if (r['lengthMeters'] >= detour_ratio * max(1.0,d) and
                beyond_m >= extra_meters and beyond_s >= extra_seconds):
            flag('detour','review','实际路线同时超出距离和时间阈值，需核对同类道路及过街条件。',
                 excessMeters=round(beyond_m,3),excessSeconds=round(beyond_s,3),
                 cohortSize=count,medianPeerExtraMeters=round(peer_m,3),medianPeerExtraSeconds=round(peer_s,3),
                 expectedWaitSeconds=round(expected_wait,3), distanceRatio=round(r['lengthMeters']/max(1.0,d),3))
    return alerts
