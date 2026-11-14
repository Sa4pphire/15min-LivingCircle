#pragma once

#include <cstddef>
#include "isochrone/engine.hpp"

namespace isochrone {
namespace paged { class GraphView; }

// These are per-query limits, independent of the stored region's size. The
// workspace allocator charges actual allocations; output/legacy geometric
// adapters additionally have explicit record, point and raster-cell limits.
struct PagedComputeLimits {
  std::size_t workspace_bytes{64 * 1024 * 1024};
  std::size_t max_expanded_nodes{250000};
  std::size_t max_queue_entries{500000};
  std::size_t max_touched_edges{300000};
  std::size_t max_result_points{500000};
  std::size_t max_display_cells{250000};
};

[[nodiscard]] EngineResult compute_paged_reachability(
    paged::GraphView& graph, const AnalysisRequest& request,
    const ExecutionControl& control = ExecutionControl{},
    const PagedComputeLimits& limits = PagedComputeLimits{});

[[nodiscard]] RouteResult compute_paged_route(
    paged::GraphView& graph, const RouteRequest& request,
    const ExecutionControl& control = ExecutionControl{},
    const PagedComputeLimits& limits = PagedComputeLimits{});

[[nodiscard]] ComputationResult compute_paged(
    paged::GraphView& graph, const EngineInput& input,
    const ExecutionControl& control = ExecutionControl{},
    const PagedComputeLimits& limits = PagedComputeLimits{});

}  // namespace isochrone
