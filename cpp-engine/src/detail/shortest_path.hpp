#pragma once

#include <cstddef>
#include <optional>
#include <utility>
#include <vector>

#include "computation_graph.hpp"

namespace isochrone::detail {

// With a limit, infinity also means outside this search budget, not proven
// disconnected. Sources already include their initial access cost.
std::vector<double> shortest_times(
    const std::vector<std::vector<Arc>>& adjacency,
    const std::vector<std::pair<std::size_t, double>>& sources,
    const ExecutionControl& control,
    std::vector<std::size_t>* previous_nodes = nullptr,
    std::vector<std::size_t>* previous_edges = nullptr,
    std::optional<double> max_arrival_seconds = std::nullopt);

// Point-to-point search with several possible destination entrances. Each
// target is (graph node, final access seconds). Only the minimum total arrival
// over these targets is guaranteed; other nodes may still have tentative times.
std::vector<double> shortest_route_times(
    const ComputationGraph& graph, double origin_access_seconds,
    const std::vector<std::pair<std::size_t, double>>& targets,
    double walking_speed_meters_per_second, const ExecutionControl& control,
    std::vector<std::size_t>& previous_nodes,
    std::vector<std::size_t>& previous_edges);

}  // namespace isochrone::detail
