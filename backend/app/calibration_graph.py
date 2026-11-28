"""Offline walking graph for calibration, with positions pinned to a particular sidewalk."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import accumulate
import math
from pathlib import Path

from .region_package import load_region
from .route_components import node_components
from .spatial_graph import _validate_graph_records


@dataclass(frozen=True)
class Sample:
    id: str
    edge_id: str | None
    offset_m: float
    point: tuple[float, float]
    node_id: str | None = None


class CalibrationGraph:
    @classmethod
    def load(cls, package_dir, speed=1.3, wait=20.0):
        # Explicit offline materialization. The package reader verifies each native
        # cell when read, checks repeated records and restores native source order.
        region = load_region(Path(package_dir), verify=True, verify_chunks=False)
        return cls(region, region.graph(), speed, wait)

    def __init__(self, region, graph, speed=1.3, wait=20.0):
        if not math.isfinite(speed) or speed <= 0 or not math.isfinite(wait) or wait < 0:
            raise ValueError("步速须为有限正数，默认过街等待须为有限非负数")
        # Validate both package versions against the same walking-graph contract.
        graph, _ = _validate_graph_records(graph, allow_empty=graph.get("authoringWorkspace") is True)
        self.region = region
        self.speed = speed
        self.wait = wait
        self.header = {k: v for k, v in graph.items() if k not in ("nodes", "edges")}
        self.nodes = {n["id"]: n for n in graph["nodes"]}
        self.edges = {e["id"]: e for e in graph["edges"]}
        self.lengths = {}
        self._offsets = {}
        self._waits = {}
        self.incident = {n: [] for n in self.nodes}
        self._adjacent = {n: [] for n in self.nodes}
        for eid in sorted(self.edges):
            edge = self.edges[eid]
            path = edge["pathMeters"]
            offsets = list(accumulate((math.dist(a, b) for a, b in zip(path, path[1:])), initial=0.0))
            self._offsets[eid] = offsets
            length = self.lengths[eid] = offsets[-1]
            delay = edge.get("waitSeconds", wait) if edge["kind"] == "crossing" else 0.0
            self._waits[eid] = delay
            cost = length / speed + delay
            a, b = edge["from"], edge["to"]
            self.incident[a].append(eid)
            self.incident[b].append(eid)
            self._adjacent[a].append((b, eid, cost))
            self._adjacent[b].append((a, eid, cost))

        labels = node_components(self.edges.values())
        # Canonical component IDs are independent of chunk or JSON row order.
        names = {}
        for n in self.nodes:
            root = labels.get(n, n)
            names[root] = min(n, names.get(root, n))
        self.components = {n: names[labels.get(n, n)] for n in self.nodes}

    def summary(self):
        counts = Counter(self.components.values())
        components = {name: {"componentId": name, "nodeCount": size, "edgeCount": 0,
                             "walkwayMeters": 0.0, "representativeEdgeId": None}
                      for name, size in counts.items()}
        for eid in sorted(self.edges):
            e = self.edges[eid]
            row = components[self.components[e["from"]]]
            row["edgeCount"] += 1
            if row["representativeEdgeId"] is None:
                row["representativeEdgeId"] = eid
            if e["kind"] == "walkway":
                row["walkwayMeters"] += self.lengths[eid]
        rows = sorted(components.values(), key=lambda r: (-r["edgeCount"], r["componentId"]))
        return {"nodeCount": len(self.nodes), "edgeCount": len(self.edges),
                "componentCount": len(rows), "isolatedNodeCount": sum(not r["edgeCount"] for r in rows),
                "edgeBearingComponentCount": sum(r["edgeCount"] > 0 for r in rows),
                "walkwayMeters": sum(r["walkwayMeters"] for r in rows),
                "largestComponent": rows[0] if rows else None, "components": rows}

    def pin(self, edge_id, offset_m, sample_id=None):
        edge = self.edges.get(edge_id)
        if edge is None or edge["kind"] != "walkway":
            raise ValueError(f"标定采样点需要明确的步道边：{edge_id}")
        offsets = self._offsets[edge_id]
        if not math.isfinite(offset_m) or not 0 <= offset_m <= offsets[-1]:
            raise ValueError(f"采样位置超出步道长度：{edge_id} @ {offset_m}")
        path = edge["pathMeters"]
        if offset_m == offsets[-1]:
            point = tuple(path[-1])
        else:
            i = bisect_right(offsets, offset_m) - 1
            fraction = (offset_m - offsets[i]) / (offsets[i+1] - offsets[i])
            point = tuple(a + (b-a) * fraction for a, b in zip(path[i], path[i+1]))
        return Sample(sample_id or f"edge:{edge_id}:{offset_m:.17g}", edge_id, offset_m, point)

    def node_sample(self, node_id, sample_id=None):
        node = self.nodes[node_id]
        return Sample(sample_id or f"node:{node_id}", None, 0.0,
                      (node["xMeters"], node["yMeters"]), node_id)

    def component(self, sample):
        n = sample.node_id if sample.node_id is not None else self.edges[sample.edge_id]["from"]
        return self.components[n]

    def samples(self, spacing):
        """Systematic sampling by walkway length in each component, not node density."""
        if not math.isfinite(spacing) or spacing <= 0:
            raise ValueError("路长采样间距须为有限正数")
        groups = defaultdict(list)
        for eid in sorted(self.edges):
            edge = self.edges[eid]
            if edge["kind"] == "walkway":
                groups[self.components[edge["from"]]].append(eid)
        result = []
        for component in sorted(groups):
            eids = groups[component]
            ends = list(accumulate(self.lengths[eid] for eid in eids))
            count = max(1, math.ceil(ends[-1] / spacing))
            stride = ends[-1] / count
            for index in range(count):
                along = (index + 0.5) * stride
                i = min(bisect_right(ends, along), len(eids) - 1)
                offset = along - (ends[i-1] if i else 0.0)
                result.append(self.pin(eids[i], min(self.lengths[eids[i]], offset)))
        return result

    def _attachments(self, sample):
        """Endpoint and walk distance for each possible approach to a sample."""
        if sample.node_id is not None:
            return [(sample.node_id, 0.0)]
        e = self.edges[sample.edge_id]
        remaining = self.lengths[sample.edge_id] - sample.offset_m
        if sample.offset_m == 0:
            return [(e["from"], 0.0)]
        if remaining == 0:
            return [(e["to"], 0.0)]
        return [(e["from"], sample.offset_m), (e["to"], remaining)]

    def routes(self, origin, targets, max_settled=None):
        """One Dijkstra search to requested terminals, with partial first/last walk edges.

        Interior targets are virtual *sinks*. Reaching an endpoint of their edge
        only proposes a distance; the target is final when popped. Samples on the
        origin edge can also reach one another directly without visiting an endpoint.
        """
        if max_settled is not None and (type(max_settled) is not int or max_settled < 1):
            raise ValueError("每个起点的搜索节点预算须为正整数")
        result = {}
        pending = {}
        component = self.component(origin)
        for t in targets:
            if self.component(t) != component:
                result[t.id] = {"status": "unreachable"}
            else:
                pending[t.id] = t
        if not pending:
            return result

        # Track a virtual terminal separately from real graph node IDs. At equal
        # cost, settle terminals first so budget limits don't hide proven routes.
        terminal, node = 0, 1
        heap = []
        target_cost = {}
        via = {}  # None is the direct partial-edge path, otherwise a graph node.
        targets_at = defaultdict(list)
        for t in pending.values():
            if t.edge_id is not None and t.edge_id == origin.edge_id:
                time = abs(t.offset_m - origin.offset_m) / self.speed
                target_cost[t.id], via[t.id] = time, None
                heappush(heap, (time, terminal, t.id))
            for n, length in self._attachments(t):
                targets_at[n].append((t.id, length))
        distance = {}
        parent = {}

        def offer_node(n, time, predecessor):
            distance[n] = time
            parent[n] = predecessor
            heappush(heap, (time, node, n))
            # Enqueue the terminal together with its endpoint. In particular, a
            # zero-length terminal at the next node is already optimal when it
            # reaches the heap minimum, even if the node-expansion budget is full.
            for tid, length in targets_at.get(n, ()):
                cost = time + length / self.speed
                if tid in pending and cost < target_cost.get(tid, math.inf):
                    target_cost[tid], via[tid] = cost, (n, length)
                    heappush(heap, (cost, terminal, tid))

        for n, length in self._attachments(origin):
            offer_node(n, length / self.speed, (None, origin.edge_id, length))
        settled = 0
        while heap and pending:
            time, kind, key = heappop(heap)
            if kind == terminal:
                if key not in pending or time != target_cost[key]:
                    continue
                target = pending.pop(key)
                result[key] = self._route_witness(origin, target, via[key], parent, time)
                continue
            if time != distance[key]:
                continue
            if max_settled is not None and settled >= max_settled:
                break
            settled += 1
            for other, eid, weight in self._adjacent[key]:
                cost = time + weight
                if cost < distance.get(other, math.inf):
                    offer_node(other, cost, (key, eid, self.lengths[eid]))
        for tid in pending:
            result[tid] = {"status": "budget_exhausted", "settledNodes": settled}
        return result

    def _route_witness(self, origin, target, last, parent, time):
        legs = []
        if last is None:
            length = abs(target.offset_m - origin.offset_m)
            if length:
                legs.append((origin.edge_id, length))
        else:
            n, remaining = last
            if remaining:
                legs.append((target.edge_id, remaining))
            while n is not None:
                n, eid, length = parent[n]
                if length:
                    legs.append((eid, length))
            legs.reverse()
        return {"status": "reachable", "travelSeconds": time,
                "lengthMeters": sum(length for _, length in legs),
                "waitSeconds": sum(self._waits[eid] for eid, _ in legs),
                "crossingCount": sum(self.edges[eid]["kind"] == "crossing" for eid, _ in legs),
                "edgeIds": [eid for eid, _ in legs]}
