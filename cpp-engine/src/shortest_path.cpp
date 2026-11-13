#include "detail/shortest_path.hpp"

#include <algorithm>
#include <cmath>
#include <functional>
#include <limits>
#include <queue>
#include <stdexcept>
#include <tuple>

#include "detail/path_geometry.hpp"

namespace isochrone::detail {

std::vector<double> shortest_times(
    const std::vector<std::vector<Arc>>& adjacency,
    const std::vector<std::pair<std::size_t, double>>& sources,
    const ExecutionControl& control,
    std::vector<std::size_t>* previous_nodes,
    std::vector<std::size_t>* previous_edges,
    std::optional<double> max_arrival_seconds) {
  control.Checkpoint();
  const double limit = max_arrival_seconds.value_or(
      std::numeric_limits<double>::infinity());
  if (previous_nodes) previous_nodes->assign(adjacency.size(), adjacency.size());
  if (previous_edges) previous_edges->assign(adjacency.size(), adjacency.size());
  std::vector<double> times(adjacency.size(),
                            std::numeric_limits<double>::infinity());
  control.Checkpoint();
  using Item = std::pair<double, std::size_t>;
  std::priority_queue<Item, std::vector<Item>, std::greater<Item>> queue;
  for (const auto& [node, cost] : sources) {
    control.Poll();
    if (cost > limit + kEpsilon) continue;
    if (cost < times[node]) {
      times[node] = cost;
      queue.emplace(cost, node);
    }
  }
  while (!queue.empty()) {
    control.Poll();
    const auto [time, node] = queue.top();
    queue.pop();
    if (time > times[node] + kEpsilon) continue;
    if (time > limit + kEpsilon) break;
    for (const Arc arc : adjacency[node]) {
      control.Poll();
      const double candidate = time + arc.cost;
      // Do not expose tentative, over-budget distances as exact arrivals.
      if (candidate > limit + kEpsilon) continue;
      if (candidate < times[arc.to]) {
        times[arc.to] = candidate;
        if (previous_nodes) (*previous_nodes)[arc.to] = node;
        if (previous_edges) (*previous_edges)[arc.to] = arc.edge_index;
        queue.emplace(times[arc.to], arc.to);
      }
    }
  }
  return times;
}

std::vector<double> shortest_route_times(
    const ComputationGraph& graph, double origin_access_seconds,
    const std::vector<std::pair<std::size_t, double>>& targets,
    double walking_speed_meters_per_second, const ExecutionControl& control,
    std::vector<std::size_t>& previous_nodes,
    std::vector<std::size_t>& previous_edges) {
  control.Checkpoint();
  const auto size = graph.adjacency.size();
  const double infinity = std::numeric_limits<double>::infinity();
  previous_nodes.assign(size, size);
  previous_edges.assign(size, size);
  std::vector<double> times(size, infinity);
  times[graph.origin_index] = origin_access_seconds;
  if (targets.empty()) throw std::invalid_argument("A* requires a destination entrance");

  // Node coordinates may differ slightly from polyline endpoints under the
  // input tolerance. Derive a lower bound from the actual arcs rather than
  // assuming that straight-line distance / speed is always admissible.
  double seconds_per_meter = 1.0 / walking_speed_meters_per_second;
  for (std::size_t from = 0; from < size; ++from) {
    for (const auto& arc : graph.adjacency[from]) {
      control.Poll();
      const double chord = distance(graph.graph_points[from], graph.graph_points[arc.to]);
      if (chord > 0.0) {
        seconds_per_meter = std::min(seconds_per_meter, arc.cost / chord);
      }
    }
  }
  seconds_per_meter = std::nextafter(seconds_per_meter, 0.0);
  std::vector<double> remaining(size, -1.0), final_access(size, infinity);
  for (const auto& [node, access] : targets) {
    control.Poll();
    final_access[node] = std::min(final_access[node], access);
  }
  const auto heuristic = [&](std::size_t node) {
    if (remaining[node] >= 0.0) return remaining[node];
    double estimate = infinity;
    for (const auto& [target, access] : targets) {
      control.Poll();
      estimate = std::min(estimate, seconds_per_meter *
          distance(graph.graph_points[node], graph.graph_points[target]) + access);
    }
    remaining[node] = estimate;
    return estimate;
  };
  // f = elapsed time + lower bound on remaining time; g is kept separately so
  // stale queue entries cannot overwrite a better predecessor chain.
  using Item = std::tuple<double, double, std::size_t>;
  std::priority_queue<Item, std::vector<Item>, std::greater<Item>> queue;
  queue.emplace(origin_access_seconds + heuristic(graph.origin_index),
                origin_access_seconds, graph.origin_index);
  double best_total = infinity;
  while (!queue.empty()) {
    control.Poll();
    const auto [estimate, time, node] = queue.top();
    queue.pop();
    if (time != times[node]) continue;
    // Visiting an entrance is insufficient: another entrance may have a
    // cheaper final connector. Keep equal-cost candidates for stable entrance
    // selection by the caller (which uses input order).
    if (estimate > best_total + kEpsilon) break;
    best_total = std::min(best_total, time + final_access[node]);
    for (const auto& arc : graph.adjacency[node]) {
      control.Poll();
      const double candidate = time + arc.cost;
      if (candidate < times[arc.to]) {
        times[arc.to] = candidate;
        previous_nodes[arc.to] = node;
        previous_edges[arc.to] = arc.edge_index;
        queue.emplace(candidate + heuristic(arc.to), candidate, arc.to);
      }
    }
  }
  return times;
}

}  // namespace isochrone::detail
