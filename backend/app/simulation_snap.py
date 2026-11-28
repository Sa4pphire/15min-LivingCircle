"""Choose a pair of positions on the existing walking graph for a simulated trip."""
from dataclasses import dataclass

from .pois import _projection
from .walking_types import is_walkway


@dataclass
class ProjectedEdge:
    edge: dict
    point: list
    distance: float
    entrance: dict | None = None

    @property
    def edge_id(self):
        return self.edge['id']


@dataclass
class ProjectionPair:
    status: str
    origin: ProjectedEdge | None
    destination: ProjectedEdge | None
    entrances: list
    adjusted: bool = False


def project(point, edge):
    path = edge['pathMeters']
    distance, location = min((_projection(point, a, b) for a, b in zip(path, path[1:])),
                             key=lambda item: item[0])
    return ProjectedEdge(edge, location, distance)


def nearby_positions(point, edges, maximum, selected=None):
    positions = []
    for edge in edges:
        if not is_walkway(edge) or (selected is not None and selected != edge['id']):
            continue
        # An unbound map click is a surface position. An explicit road selection
        # still identifies its level, including a known underground walkway.
        if selected is None and edge.get('surfaceProjectionEligible') is False:
            continue
        position = project(point, edge)
        if position.distance <= maximum:
            positions.append(position)
    return positions


def select_simulation_projection(start, end, origin_edges, destination_edges, max_distance,
                                 component_labels, *, origin_edge_id=None, entrances=None):
    starts = nearby_positions(start, origin_edges, max_distance, origin_edge_id)
    if entrances is None:
        ends = nearby_positions(end, destination_edges, max_distance)
    else:
        roads = {edge['id']: edge for edge in destination_edges if is_walkway(edge)}
        ends = []
        for entrance in entrances:
            edge = roads.get(entrance['accessEdgeId'])
            if edge is None:
                raise ValueError('绑定入口引用的步行边缺失')
            position = project(entrance['streetAccessPointMeters'], edge)
            position.entrance = entrance
            ends.append(position)

    def rank(position):
        return position.distance, position.edge_id

    nearest_start = min(starts, key=rank, default=None)
    nearest_end = min(ends, key=rank, default=None)
    if not starts or not ends:
        return ProjectionPair('unmapped_origin' if not starts else 'unmapped_destination',
                              nearest_start, nearest_end, [])

    edges = {p.edge_id: p.edge for group in (starts, ends) for p in group}
    labels = component_labels(list(edges.values()))
    # Within a component, the smallest total offset uses the closest endpoint
    # on either side. No candidate-pair routing calls are required.
    best_end = {}
    for pos in ends:
        component = labels[pos.edge_id]
        if component not in best_end or rank(pos) < rank(best_end[component]):
            best_end[component] = pos

    def pair_cost(pair):
        a, b = pair
        # Bound entrance paths belong to the facility. A* compares them using
        # their real costs after the closest connected origin has been selected.
        total = a.distance if entrances is not None else a.distance + b.distance
        return total, a.distance, b.distance, a.edge_id, b.edge_id

    pairs = ((a, best_end[labels[a.edge_id]]) for a in starts if labels[a.edge_id] in best_end)
    winner = min(pairs, key=pair_cost, default=None)
    if winner is None:
        return ProjectionPair('unreachable', nearest_start, nearest_end, [])
    a, b = winner
    if entrances is None:
        entry = {'id': 'estimated_straight_access', 'accessEdgeId': b.edge_id,
                 'streetAccessPointMeters': b.point}
        if b.distance > 1e-8:
            entry['accessPathMeters'] = [b.point, list(end)]
        selected = [entry]
    else:
        selected = [p.entrance for p in ends if labels[p.edge_id] == labels[a.edge_id]]
    adjusted = a.distance > nearest_start.distance + 1e-8 or (
        entrances is None and b.distance > nearest_end.distance + 1e-8)
    return ProjectionPair('ready', a, b, selected, adjusted)
