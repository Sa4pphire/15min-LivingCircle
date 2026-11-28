"""Find the original road edges needed by the C++ navigation solver, one cell at a time."""
import heapq
import math

from .pois import _projection
from .walking_types import is_shared_walkway, is_walkway


# The spatial graph validator allows this much separation between a polyline
# endpoint and its node. Two roads meeting at the node can differ by twice this.
_ENDPOINT_TOLERANCE = 1e-6


def _project(point, edge):
    walked = 0.0
    best_distance = math.inf
    offset = 0.0
    path = edge['pathMeters']
    for a, b in zip(path, path[1:]):
        distance, projection = _projection(point, a, b)
        if distance < best_distance:
            best_distance = distance
            offset = walked + math.dist(a, projection)
        walked += math.dist(a, b)
    return best_distance, min(offset, walked), walked


def origin_snap_candidates(payload, candidates, *, ambiguity_band=2.0):
    """Source-ordered walkways needed for the engine's nearest-side decision."""
    origin = payload['originMeters']
    point = (origin['xMeters'], origin['yMeters'])
    selected = payload.get('originEdgeId')
    ranked = []
    for edge in candidates:
        if not is_walkway(edge):
            continue
        distance, _, _ = _project(point, edge)
        limit = payload['maxOriginSnapMeters']
        if not payload['allowOffNetworkOrigin'] and is_shared_walkway(edge):
            distance = max(0.0, distance - edge['widthMeters'] / 2)
            limit = 3.0  # Same shared-road surface tolerance as C++ snap_origin.
        if distance <= limit or edge['id'] == selected:
            ranked.append((distance if distance <= limit else math.inf, edge))
    nearest = min((distance for distance, _ in ranked), default=math.inf)
    return [edge for distance, edge in ranked
            if distance <= nearest + ambiguity_band + 1e-8 or edge['id'] == selected]


def _terminal_costs(entrances, edges, speed):
    """Cheapest remaining cost from each end of a destination road to the POI."""
    by_id = {edge['id']: edge for edge in edges}
    targets = {}
    for entrance in entrances:
        edge = by_id.get(entrance['accessEdgeId'])
        if edge is None:
            continue  # The C++ validator reports an invalid binding.
        distance, offset, length = _project(entrance['streetAccessPointMeters'], edge)
        access = entrance.get('accessPathMeters', [])
        connector = distance + sum(math.dist(a, b) for a, b in zip(access, access[1:]))
        for node, point, partial in ((edge['from'], edge['pathMeters'][0], offset),
                                     (edge['to'], edge['pathMeters'][-1], length - offset)):
            cost = (partial + connector) / speed
            if node not in targets or cost < targets[node][1]:
                targets[node] = (point, cost)
    return targets


def select_route_edges(reader, payload, origin_edges, destination_edges):
    """Preserve a globally fastest path for each possible start end.

    A route that leaves the snapped road must first pass one of its two ends.
    From that node the best continuation is independent of the origin offset.
    Every entrance is reached via one end of its own road, or directly along
    the original road. The caller includes all these endpoint roads so C++
    can make its normal split, entrance selection and geometry restoration.
    """
    speed = payload['walkingSpeedMetersPerSecond']
    targets = _terminal_costs(payload['destination']['entrances'], destination_edges, speed)
    if not targets:
        return []
    # A shortest path can be simple since all edges have positive cost. The
    # straight-line bound discounts a possible endpoint gap at every junction.
    gap = 2 * _ENDPOINT_TOLERANCE * (reader.store.node_count + 2)

    def lower_bound(point):
        return min(max(0.0, math.dist(point, end) - gap) / speed + tail for end, tail in targets.values())

    # Retain numerical ties for the C++ engine's ordered entrance selection
    # and its coalescing of cuts within 1e-8 m of another cut on the same edge.
    slack = _ENDPOINT_TOLERANCE / speed
    winners = {}
    searched = {}
    selected = payload.get('originEdgeId')
    starts = ([edge for edge in origin_edges if edge['id'] == selected] if selected is not None else
              origin_snap_candidates(payload, origin_edges, ambiguity_band=0.0))
    for edge in starts:
        for start, point in ((edge['from'], edge['pathMeters'][0]), (edge['to'], edge['pathMeters'][-1])):
            if start not in searched:
                searched[start] = _search_from_end(reader, start, point, targets, speed, payload['crossingWaitSeconds'],
                                                   lower_bound, slack, winners)
            if not searched[start]:
                break  # The other end is in this same exhausted component.
    return list(winners.values())


def _search_from_end(reader, start, point, targets, speed, default_wait, lower_bound, slack, winners):
    distances = {start: 0.0}
    previous = {}
    queue = [(lower_bound(point), 0.0, start, point)]
    best = math.inf
    while queue:
        estimate, elapsed, node, point = heapq.heappop(queue)
        if estimate > best + slack:
            break
        if elapsed != distances[node]:
            continue
        if node in targets:
            best = min(best, elapsed + targets[node][1])
        for other, end, edge_id, seconds in reader.arcs(node, point, speed, default_wait):
            arrival = elapsed + seconds
            if arrival >= distances.get(other, math.inf):
                continue
            estimate = arrival + lower_bound(end)
            if estimate <= best + slack:
                distances[other] = arrival
                # Keep just the predecessor and the lookup position, so cells
                # with long polylines can be evicted while the search runs.
                previous[other] = (node, edge_id, end)
                heapq.heappush(queue, (estimate, arrival, other, end))
    if not math.isfinite(best):
        return False

    restored = {start}
    for node, (_, tail) in targets.items():
        if distances.get(node, math.inf) + tail > best + slack:
            continue
        while node not in restored:
            restored.add(node)
            parent, edge_id, endpoint = previous[node]
            if edge_id not in winners:
                winners[edge_id] = next(edge for edge in reader.incident_edges(node, endpoint) if edge['id'] == edge_id)
            node = parent
    return True
