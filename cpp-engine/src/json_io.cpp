#include "isochrone/json_io.hpp"
#include "isochrone/input_limits.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <iomanip>
#include <sstream>
#include <stdexcept>
#include <type_traits>

namespace isochrone {
namespace {

std::string escape_json(const std::string_view value) {
  std::string escaped;
  escaped.reserve(value.size());
  for (const char character : value) {
    switch (character) {
      case '"':
        escaped += "\\\"";
        break;
      case '\\':
        escaped += "\\\\";
        break;
      case '\n':
        escaped += "\\n";
        break;
      case '\r':
        escaped += "\\r";
        break;
      case '\t':
        escaped += "\\t";
        break;
      default:
        if (static_cast<unsigned char>(character) < 0x20) {
          constexpr char digits[] = "0123456789abcdef";
          escaped += "\\u00";
          escaped += digits[(static_cast<unsigned char>(character) >> 4) & 0xf];
          escaped += digits[static_cast<unsigned char>(character) & 0xf];
        } else {
          escaped += character;
        }
        break;
    }
  }
  return escaped;
}

}  // namespace

std::string read_all(std::istream& input) {
  std::string bytes;
  std::array<char, 8192> buffer{};
  for (;;) {
    // The extra byte distinguishes an exactly-sized input from an oversized
    // stream without reading or retaining the rest of that stream.
    const std::size_t remaining = input_limits::kMaxJsonBytes - bytes.size();
    const std::size_t count = std::min(buffer.size(), remaining + 1);
    input.read(buffer.data(), static_cast<std::streamsize>(count));
    const std::size_t received = static_cast<std::size_t>(input.gcount());
    if (received > remaining) {
      throw std::invalid_argument("engine input is too large");
    }
    if (input.bad() || (input.fail() && !input.eof())) {
      throw std::runtime_error("Failed to read engine input.");
    }
    bytes.append(buffer.data(), received);
    if (input.eof()) return bytes;
  }
}

bool has_non_whitespace(const std::string_view input) {
  for (const unsigned char character : input) {
    if (!std::isspace(character)) {
      return true;
    }
  }
  return false;
}

std::string health_json() {
#ifdef NDEBUG
  return R"({"status":"ok","engine":"isochrone_engine","schemaVersion":2,"buildMode":"Release","facilitiesOnly":true,"walkway":true,"route":true})";
#else
  return R"({"status":"ok","engine":"isochrone_engine","schemaVersion":2,"buildMode":"Debug","facilitiesOnly":true,"walkway":true,"route":true})";
#endif
}

std::string error_json(const std::string_view code,
                       const std::string_view message) {
  return "{\"schemaVersion\":2,\"success\":false,\"error\":{\"code\":\"" +
         escape_json(code) + "\",\"message\":\"" + escape_json(message) +
         "\"}}";
}

std::string serialize_engine_result(const EngineResult& result) {
  std::ostringstream output;
  output << std::setprecision(15);
  auto write_point = [&output](Point point) {
    output << '[' << point.x << ',' << point.y << ']';
  };
  auto write_path = [&write_point, &output](const std::vector<Point>& path) {
    output << '[';
    for (std::size_t i = 0; i < path.size(); ++i) {
      if (i) output << ',';
      write_point(path[i]);
    }
    output << ']';
  };
  auto write_polygons = [&write_path, &output](
                            const std::vector<DisplayPolygon>& polygons) {
    output << '[';
    for (std::size_t i = 0; i < polygons.size(); ++i) {
      if (i) output << ',';
      const auto& polygon = polygons[i];
      output << '[';
      write_path(polygon.outer);
      for (const auto& hole : polygon.holes) {
        output << ',';
        write_path(hole);
      }
      output << ']';
    }
    output << ']';
  };
  auto write_edge = [&write_path, &output](const ReachableEdge& edge) {
    output << "{\"edgeId\":\"" << escape_json(edge.edge_id)
           << "\",\"kind\":\"" << edge_kind_name(edge.kind)
           << "\",\"pathMeters\":";
    write_path(edge.path);
    if (edge.kind == EdgeKind::walkway && edge.width_meters > 0.0) {
      output << ",\"widthMeters\":" << edge.width_meters;
    }
    output << '}';
  };
  output << "{\"schemaVersion\":2,\"success\":true,\"result\":{"
         << "\"snappedOriginMeters\":";
  write_point(result.snapped_origin);
  output << ",\"snapDistanceMeters\":" << result.snap_distance_meters
         << ",\"originAccessSeconds\":" << result.origin_access_seconds
         << ",\"reachableEdges\":[";
  for (std::size_t i = 0; i < result.reachable_edges.size(); ++i) {
    if (i) output << ',';
    write_edge(result.reachable_edges[i]);
  }
  output << "],\"frontierMeters\":";
  write_path(result.frontier);
  output << ",\"displayPolygonMeters\":";
  write_polygons(result.display_polygons);
  output << ",\"displayGeometryMeters\":{\"type\":\"MultiPolygon\",\"coordinates\":";
  write_polygons(result.display_polygons);
  output << "},\"facilityTravelTimes\":[";
  for (std::size_t i = 0; i < result.facility_travel_times.size(); ++i) {
    if (i) output << ',';
    const auto& facility = result.facility_travel_times[i];
    output << "{\"id\":\"" << escape_json(facility.id)
           << "\",\"accessEdgeId\":\"" << escape_json(facility.access_edge_id)
           << "\",\"reachable\":" << (facility.reachable ? "true" : "false")
           << ",\"travelTimeSeconds\":";
    if (facility.travel_time_seconds) output << *facility.travel_time_seconds;
    else output << "null";
    output << ",\"category\":\"" << escape_json(facility.category)
           << "\",\"bestEntranceId\":";
    if (facility.best_entrance_id) {
      output << '"' << escape_json(*facility.best_entrance_id) << '"';
    } else {
      output << "null";
    }
    output << '}';
  }
  output << "],\"grayZones\":[";
  for (std::size_t i = 0; i < result.gray_zones.size(); ++i) {
    if (i) output << ',';
    const GrayZone& zone = result.gray_zones[i];
    output << "{\"category\":\"" << escape_json(zone.category)
           << "\",\"status\":\"" << escape_json(zone.status)
           << "\",\"uncoveredEdges\":[";
    for (std::size_t j = 0; j < zone.uncovered_edges.size(); ++j) {
      if (j) output << ',';
      write_edge(zone.uncovered_edges[j]);
    }
    output << "],\"displayGeometryMeters\":{\"type\":\"MultiPolygon\",\"coordinates\":";
    write_polygons(zone.display_polygons);
    output << "},\"reachableLengthMeters\":" << zone.reachable_length_meters
           << ",\"uncoveredLengthMeters\":";
    if (zone.status == "candidate") {
      output << zone.uncovered_length_meters;
    } else {
      output << "null";
    }
    output << ",\"uncoveredLengthRatio\":";
    if (zone.status == "candidate" && zone.reachable_length_meters > 0.0) {
      output << std::clamp(
          zone.uncovered_length_meters / zone.reachable_length_meters, 0.0, 1.0);
    } else if (zone.status == "candidate") {
      output << 0;
    } else {
      output << "null";
    }
    output << '}';
  }
  output << ']';
  if (result.is_local_experiment) {
    output << ",\"localGrayZones\":[";
    for (std::size_t i = 0; i < result.local_gray_zones.size(); ++i) {
      if (i) output << ',';
      const LocalGrayZone& zone = result.local_gray_zones[i];
      output << "{\"category\":\"" << escape_json(zone.category) << '"';
      const auto write_local_edges = [&](const char* name,
                                         const std::vector<ReachableEdge>& edges) {
        output << ",\"" << name << "\":[";
        for (std::size_t j = 0; j < edges.size(); ++j) {
          if (j) output << ',';
          write_edge(edges[j]);
        }
        output << ']';
      };
      write_local_edges("coveredEdges", zone.covered_edges);
      write_local_edges("candidateUncoveredEdges", zone.candidate_uncovered_edges);
      write_local_edges("unknownEdges", zone.unknown_edges);
      output << ",\"coveredLengthMeters\":" << zone.covered_length_meters
             << ",\"candidateUncoveredLengthMeters\":"
             << zone.candidate_uncovered_length_meters
             << ",\"unknownLengthMeters\":" << zone.unknown_length_meters
             << ",\"warnings\":[";
      for (std::size_t j = 0; j < zone.warnings.size(); ++j) {
        if (j) output << ',';
        output << '"' << escape_json(zone.warnings[j]) << '"';
      }
      output << "]}";
    }
    output << ']';
  }
  if (result.facility_route) {
    const auto& route = *result.facility_route;
    output << ",\"facilityRoute\":{\"facilityId\":\"" << escape_json(route.facility_id)
           << "\",\"algorithm\":\"" << escape_json(route.algorithm)
           << "\",\"entranceId\":";
    if (route.entrance_id) output << '"' << escape_json(*route.entrance_id) << '"';
    else output << "null";
    output << ",\"connected\":" << (route.connected ? "true" : "false")
           << ",\"withinThreshold\":" << (route.within_threshold ? "true" : "false")
           << ",\"travelTimeSeconds\":";
    if (route.travel_time_seconds) output << *route.travel_time_seconds;
    else output << "null";
    output << ",\"lengthMeters\":" << route.length_meters
           << ",\"crossingWaitSeconds\":" << route.crossing_wait_seconds
           << ",\"pathMeters\":";
    write_path(route.path);
    output << ",\"segments\":[";
    for (std::size_t i = 0; i < route.segments.size(); ++i) {
      if (i) output << ',';
      const auto& segment = route.segments[i];
      output << "{\"edgeId\":\"" << escape_json(segment.edge_id)
             << "\",\"kind\":\"" << escape_json(segment.kind)
             << "\",\"travelTimeSeconds\":" << segment.travel_time_seconds
             << ",\"pathMeters\":";
      write_path(segment.path);
      output << '}';
    }
    output << "]}";
  }
  output << ",\"diagnostics\":{\"searchScope\":\"analysis\",\"reachableNodeCount\":"
         << result.reachable_node_count
         << ",\"reachableCrossingCount\":"
         << result.reachable_crossing_count
         << ",\"closedRoadFaceCount\":"
         << result.closed_road_face_count
         << ",\"roadClosureFilledCellCount\":"
         << result.road_closure_filled_cell_count << ",\"warnings\":[";
  for (std::size_t i = 0; i < result.warnings.size(); ++i) {
    if (i) output << ',';
    output << '"' << escape_json(result.warnings[i]) << '"';
  }
  output << "],\"timingsMs\":{";
  for (std::size_t i = 0; i < result.stage_timings_ms.size(); ++i) {
    if (i) output << ',';
    output << '"' << escape_json(result.stage_timings_ms[i].first) << "\":"
           << result.stage_timings_ms[i].second;
  }
#ifdef NDEBUG
  output << "},\"buildMode\":\"Release\"}}}";
#else
  output << "},\"buildMode\":\"Debug\"}}}";
#endif
  return output.str();
}

std::string serialize_route_result(const RouteResult& result) {
  std::ostringstream output;
  output << std::setprecision(15);
  const auto point = [&](Point p) { output << '[' << p.x << ',' << p.y << ']'; };
  const auto path = [&](const std::vector<Point>& points) {
    output << '[';
    for (std::size_t i = 0; i < points.size(); ++i) {
      if (i) output << ',';
      point(points[i]);
    }
    output << ']';
  };
  output << "{\"schemaVersion\":2,\"success\":true,\"result\":{\"resultType\":\"route\","
         << "\"snappedOriginMeters\":";
  point(result.snapped_origin);
  output << ",\"snapDistanceMeters\":" << result.snap_distance_meters
         << ",\"originAccessSeconds\":" << result.origin_access_seconds;
  const auto& route = result.route;
  output << ",\"route\":{\"facilityId\":\"" << escape_json(route.facility_id)
         << "\",\"algorithm\":\"" << escape_json(route.algorithm) << "\",\"entranceId\":";
  if (route.entrance_id) output << '"' << escape_json(*route.entrance_id) << '"';
  else output << "null";
  output << ",\"connected\":" << (route.connected ? "true" : "false")
         << ",\"travelTimeSeconds\":";
  if (route.travel_time_seconds) output << *route.travel_time_seconds;
  else output << "null";
  output << ",\"lengthMeters\":" << route.length_meters
         << ",\"crossingWaitSeconds\":" << route.crossing_wait_seconds
         << ",\"pathMeters\":";
  path(route.path);
  output << ",\"segments\":[";
  for (std::size_t i = 0; i < route.segments.size(); ++i) {
    if (i) output << ',';
    const auto& segment = route.segments[i];
    output << "{\"edgeId\":\"" << escape_json(segment.edge_id)
           << "\",\"kind\":\"" << escape_json(segment.kind)
           << "\",\"travelTimeSeconds\":" << segment.travel_time_seconds
           << ",\"pathMeters\":";
    path(segment.path);
    output << '}';
  }
  output << "]},\"diagnostics\":{\"searchScope\":\"route\",\"warnings\":[";
  for (std::size_t i = 0; i < result.warnings.size(); ++i) {
    if (i) output << ',';
    output << '"' << escape_json(result.warnings[i]) << '"';
  }
  output << "],\"timingsMs\":{";
  for (std::size_t i = 0; i < result.stage_timings_ms.size(); ++i) {
    if (i) output << ',';
    output << '"' << escape_json(result.stage_timings_ms[i].first) << "\":"
           << result.stage_timings_ms[i].second;
  }
#ifdef NDEBUG
  output << "},\"buildMode\":\"Release\"}}}";
#else
  output << "},\"buildMode\":\"Debug\"}}}";
#endif
  return output.str();
}

std::string serialize_computation_result(const ComputationResult& result) {
  return std::visit([](const auto& value) {
    if constexpr (std::is_same_v<std::decay_t<decltype(value)>, RouteResult>)
      return serialize_route_result(value);
    else return serialize_engine_result(value);
  }, result);
}

}  // namespace isochrone
