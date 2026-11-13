#pragma once

#include "isochrone/analysis_request.hpp"
#include "isochrone/analysis_result.hpp"

namespace isochrone {

// An independent point-to-point request. There is no isochrone time budget.
struct RouteRequest {
  Point origin;
  std::optional<std::string> origin_edge_id;
  double walking_speed_meters_per_second{1.3};
  double crossing_wait_seconds{20.0};
  double max_origin_snap_meters{30.0};
  bool allow_off_network_origin{false};
  FacilityAccess destination;
};

struct RouteResult {
  Point snapped_origin;
  double snap_distance_meters{};
  double origin_access_seconds{};
  RoutePath route;
  std::vector<std::string> warnings;
  std::vector<std::pair<std::string, double>> stage_timings_ms;
};

}  // namespace isochrone
