#include "isochrone/engine.hpp"
#include "isochrone/graph_snapshot.hpp"

#include <chrono>
#include <cmath>
#include <limits>
#include <stdexcept>

#include "detail/computation_graph.hpp"
#include "detail/facility_analysis.hpp"
#include "detail/input_validation.hpp"
#include "detail/origin_snap.hpp"
#include "detail/path_geometry.hpp"
#include "detail/shortest_path.hpp"

namespace isochrone {
namespace detail {

// Reuse the existing geometry/parameter validators and split-graph builder.
// Analysis-only defaults are never read by navigation search or its stopping rule.
AnalysisRequest route_geometry_request(const RouteRequest& route) {
  AnalysisRequest request;
  request.origin = route.origin;
  request.origin_edge_id = route.origin_edge_id;
  request.walking_speed_meters_per_second = route.walking_speed_meters_per_second;
  request.crossing_wait_seconds = route.crossing_wait_seconds;
  request.max_origin_snap_meters = route.max_origin_snap_meters;
  request.allow_off_network_origin = route.allow_off_network_origin;
  request.facilities = {route.destination};
  return request;
}

}  // namespace detail
namespace {

RouteResult compute_validated_route(const RoadGraph& graph, const AnalysisRequest& request,
                                    const ExecutionControl& control,
                                    std::chrono::steady_clock::time_point started) {
  RouteResult result;
  auto checkpoint = started;
  const auto stage = [&](const char* name) {
    control.Checkpoint();
    const auto now = std::chrono::steady_clock::now();
    result.stage_timings_ms.emplace_back(name,
        std::chrono::duration<double, std::milli>(now - checkpoint).count());
    checkpoint = now;
  };
  stage("graphValidation");
  const auto snap = detail::snap_origin(graph, request, control);
  const double access_seconds = snap.distance_meters / request.walking_speed_meters_per_second;
  result.snapped_origin = snap.point;
  result.snap_distance_meters = snap.distance_meters;
  result.origin_access_seconds = access_seconds;
  if (request.allow_off_network_origin && snap.distance_meters > detail::kEpsilon)
    result.warnings.push_back("UNVERIFIED_STRAIGHT_LINE_ORIGIN_ACCESS");
  if (snap.distance_meters > 10.0) result.warnings.push_back("ORIGIN_SNAP_OVER_10_METERS");
  stage("originSnap");
  const auto state = detail::build_computation_graph(graph, request, snap, control);
  stage("graphBuild");
  std::vector<std::size_t> previous_nodes, previous_edges;
  std::vector<std::pair<std::size_t, double>> targets;
  const detail::EntranceBinding* best_binding = nullptr;
  double best_time = std::numeric_limits<double>::infinity();
  for (const auto& binding : state.bindings) {
    control.Poll();
    targets.emplace_back(binding.node, binding.extra_seconds);
    if (!best_binding && !binding.has_path &&
        binding.access_edge_id == graph.edges[snap.edge_index].id &&
        detail::distance(binding.street_point, request.origin) <= detail::kEpsilon) {
      best_binding = &binding;
      best_time = 0.0;
    }
  }
  if (targets.empty()) throw std::invalid_argument("destination must have a valid entrance");
  // Same-place navigation is explicit: no empty-target convention in A*.
  if (!best_binding) {
    const auto arrival = detail::shortest_route_times(state, access_seconds, targets,
        request.walking_speed_meters_per_second, control, previous_nodes, previous_edges);
    for (const auto& binding : state.bindings) {
      control.Poll();
      const double candidate = arrival[binding.node] + binding.extra_seconds;
      if (candidate < best_time) {
        best_time = candidate;
        best_binding = &binding;
      }
    }
  }
  stage("astar");
  result.route = detail::build_facility_route(graph, request, snap, access_seconds, state,
      previous_nodes, previous_edges, request.facilities.front(), best_binding,
      best_time, "astar", control);
  stage("routeRestore");
  return result;
}

}  // namespace

RouteResult compute_route(const RoadGraph& graph, const RouteRequest& route,
                          const ExecutionControl& control) {
  control.Checkpoint();
  const auto started = std::chrono::steady_clock::now();
  const auto request = detail::route_geometry_request(route);
  detail::validate_input(graph, request, control);
  return compute_validated_route(graph, request, control, started);
}

RouteResult compute_route(const GraphSnapshot& snapshot, const RouteRequest& route,
                          const ExecutionControl& control) {
  control.Checkpoint();
  const auto started = std::chrono::steady_clock::now();
  const auto request = detail::route_geometry_request(route);
  detail::validate_snapshot_request(snapshot, request, control);
  return compute_validated_route(snapshot.graph(), request, control, started);
}

ComputationResult compute(const EngineInput& input, const ExecutionControl& control) {
  detail::validate_schema_version(input.schema_version);
  if (input.route_request) return compute_route(input.graph, *input.route_request, control);
  return compute_reachability(input.graph, input.request, control);
}

ComputationResult compute(const GraphSnapshot& snapshot, const EngineInput& input,
                          const ExecutionControl& control) {
  detail::validate_schema_version(input.schema_version);
  if (input.route_request) return compute_route(snapshot, *input.route_request, control);
  return compute_reachability(snapshot, input.request, control);
}

}  // namespace isochrone
