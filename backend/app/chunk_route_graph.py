"""Read the parts of a pinned spatial graph required for one walking route."""
from collections import OrderedDict, defaultdict
import math

from .chunk_route_search import origin_snap_candidates, select_route_edges
from .engine_errors import EngineError
from .graph_limits import ENGINE_GRAPH_LIMITS, check_graph_counts
from .spatial_graph import CELL_METERS, _cells


def _add_row(records, row):
    identity = row[1]['id']
    previous = records.setdefault(identity, row)
    if previous != row:
        raise ValueError(f'空间图跨块记录冲突: {identity}')


def _in_source_order(records):
    rows = sorted(records.values(), key=lambda row: row[0])
    if any(first[0] == second[0] for first, second in zip(rows, rows[1:])):
        raise ValueError('空间图跨块源记录序号冲突')
    return [record for _, record in rows]


def _cell_key(point):
    return f'{math.floor(point[0] / CELL_METERS)}_{math.floor(point[1] / CELL_METERS)}'


class _CellIndex:
    def __init__(self, chunk):
        self.nodes = {row[1]['id']: row for row in chunk['nodes']}
        self.edges = {row[1]['id']: row for row in chunk['edges']}
        self.adjacent = defaultdict(list)
        for row in self.edges.values():
            edge = row[1]
            self.adjacent[edge['from']].append(row)
            self.adjacent[edge['to']].append(row)


class ChunkRouteGraph:
    def __init__(self, store):
        self.store = store
        self._cells = OrderedDict()
        self._topology = {}

    def _cell(self, key):
        if key in self._cells:
            self._cells.move_to_end(key)
        else:
            chunk = self.store.read_cell(key)
            self._cells[key] = _CellIndex(chunk) if chunk is not None else None
            if len(self._cells) > 8:
                self._cells.popitem(last=False)
        return self._cells[key]

    @staticmethod
    def _bounds(point, radius):
        x, y = point
        return {'minX': x - radius, 'maxX': x + radius,
                'minY': y - radius, 'maxY': y + radius}

    def nearby_edges(self, point, radius):
        """Return entire edges whose geometry bounds overlap the endpoint search box."""
        records = {}
        bounds = self._bounds(point, radius)
        extent = self.store.bounds_meters
        clipped = {'minX': max(bounds['minX'], extent['minX']), 'maxX': min(bounds['maxX'], extent['maxX']),
                   'minY': max(bounds['minY'], extent['minY']), 'maxY': min(bounds['maxY'], extent['maxY'])}
        if clipped['minX'] > clipped['maxX'] or clipped['minY'] > clipped['maxY']:
            return []
        for key in _cells(clipped):
            cell = self._cell(key)
            if cell is None:
                continue
            for row in cell.edges.values():
                path = row[1]['pathMeters']
                if (all(p[0] < bounds['minX'] for p in path) or all(p[0] > bounds['maxX'] for p in path)
                        or all(p[1] < bounds['minY'] for p in path) or all(p[1] > bounds['maxY'] for p in path)):
                    continue
                _add_row(records, row)
        return _in_source_order(records)

    def incident_edges(self, node_id, point):
        # Each edge is present in every cell touched by its bounding box.
        # Endpoints on different edges may each be 1e-6 m from the same node.
        records = {}
        for key in _cells(self._bounds(point, 2e-6)):
            cell = self._cell(key)
            if cell is not None:
                for row in cell.adjacent.get(node_id, ()):
                    _add_row(records, row)
        return _in_source_order(records)

    def component_labels(self, edges):
        """Look up candidates by source ordinal, or traverse old unindexed chunks."""
        labels = getattr(self.store, 'edge_components', None)
        if labels is not None:
            result = {}
            for edge in edges:
                cell = self._cell(_cell_key(edge['pathMeters'][0]))
                if cell is None or edge['id'] not in cell.edges:
                    raise ValueError('导航接入道路缺少所属图块')
                ordinal, _ = cell.edges[edge['id']]
                result[edge['id']] = labels[ordinal]
            return result

        # Old published catalogs have no global labels. Follow real cross-cell
        # adjacency and stop once all candidates have been classified.
        pending = {edge['from']: edge['pathMeters'][0] for edge in edges}
        by_node = {}
        while pending:
            start, point = pending.popitem()
            by_node[start] = start
            visited = {start}
            stack = [(start, point)]
            while stack and pending:
                node, point = stack.pop()
                for other, end, _, _ in self.arcs(node, point, 1.0, 0.0):
                    if other in visited:
                        continue
                    visited.add(other)
                    stack.append((other, end))
                    if other in pending:
                        del pending[other]
                        by_node[other] = start
        return {edge['id']: by_node[edge['from']] for edge in edges}

    def _cell_arcs(self, key):
        # A* can alternate between many cells. Keep cheap topology for visited
        # cells until this search ends, while allowing full geometry to expire.
        if key not in self._topology:
            adjacent = defaultdict(list)
            cell = self._cell(key)
            if cell is not None:
                for ordinal, edge in cell.edges.values():
                    path = edge['pathMeters']
                    first, last = _cell_key(path[0]) == key, _cell_key(path[-1]) == key
                    if not first and not last:
                        continue
                    length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
                    wait = edge.get('waitSeconds') if edge['kind'] == 'crossing' else 0.0
                    if first:
                        adjacent[edge['from']].append((ordinal, edge['to'], path[-1], edge['id'], length, wait))
                    if last:
                        adjacent[edge['to']].append((ordinal, edge['from'], path[0], edge['id'], length, wait))
            self._topology[key] = adjacent
        return self._topology[key]

    def arcs(self, node_id, point, speed, default_wait):
        # Each directed arc belongs to its starting endpoint's cell, including
        # long roads copied into many intervening cells by the package writer.
        rows = (arc for key in _cells(self._bounds(point, 2e-6))
                for arc in self._cell_arcs(key).get(node_id, ()))
        for _, other, end, edge_id, length, wait in sorted(rows, key=lambda arc: arc[0]):
            yield other, end, edge_id, length / speed + (default_wait if wait is None else wait)

    def route_graph(self, payload):
        """Select the compact, source-ordered graph passed to the existing C++ solver."""
        origin = payload['originMeters']
        point = (origin['xMeters'], origin['yMeters'])
        radius = payload['maxOriginSnapMeters']
        half_width = self.store.max_shared_width_meters / 2
        if not payload['allowOffNetworkOrigin']:
            # A shared walkway accepts an origin up to 3 m from its surface.
            radius = max(radius, half_width + 3)
        origin_edges = origin_snap_candidates(payload, self.nearby_edges(point, radius))
        selected = payload.get('originEdgeId')
        if selected is not None and not any(edge['id'] == selected for edge in origin_edges):
            raise EngineError('指定的起点道路不在当前起点的吸附范围内。', code='ORIGIN_NOT_ON_WALKWAY')

        destination_edges = self.entrance_edges(payload['destination']['entrances'])
        path = select_route_edges(self, payload, origin_edges, destination_edges)
        return self._restore_graph([*origin_edges, *destination_edges, *path])

    def entrance_edges(self, entrances):
        # The C++ facility contract permits a street access point up to 1 m
        # outside its walkway surface. Entrances of one POI can lie in different cells.
        half_width = self.store.max_shared_width_meters / 2
        destination_rows = {}
        for entrance in entrances:
            edge_id = entrance['accessEdgeId']
            if edge_id not in destination_rows:
                for key in _cells(self._bounds(entrance['streetAccessPointMeters'], half_width + 1)):
                    cell = self._cell(key)
                    if cell is not None and edge_id in cell.edges:
                        _add_row(destination_rows, cell.edges[edge_id])
                if edge_id not in destination_rows:
                    raise ValueError(f'设施接入边未覆盖入口: {edge_id}')

        return _in_source_order(destination_rows)

    def _restore_graph(self, selected):
        # Read the original node records, even if search evicted their cells.
        by_cell = defaultdict(dict)
        for edge in selected:
            key = _cell_key(edge['pathMeters'][0])
            by_cell[key][edge['id']] = edge
        nodes, edges = {}, {}
        for key, group in by_cell.items():
            cell = self._cell(key)
            for identity, edge in group.items():
                if cell is None or identity not in cell.edges or cell.edges[identity][1] != edge:
                    raise ValueError(f'空间图道路与端点分块不一致: {identity}')
                _add_row(edges, cell.edges[identity])
                _add_row(nodes, cell.nodes[edge['from']])
                _add_row(nodes, cell.nodes[edge['to']])
        check_graph_counts(len(nodes), len(edges), ENGINE_GRAPH_LIMITS)
        return {'nodes': _in_source_order(nodes), 'edges': _in_source_order(edges)}
