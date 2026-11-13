#pragma once

#include <istream>
#include <string>
#include <string_view>

#include "isochrone/engine.hpp"
#include "isochrone/graph_snapshot_format.hpp"

namespace isochrone {

// Reads at most the engine JSON byte budget plus one look-ahead byte. Oversize
// input throws invalid_argument before the remaining stream is materialized.
[[nodiscard]] std::string read_all(std::istream& input);
[[nodiscard]] bool has_non_whitespace(std::string_view input);
[[nodiscard]] std::string health_json();
[[nodiscard]] std::string error_json(std::string_view code,
                                     std::string_view message);

[[nodiscard]] EngineInput parse_engine_input(std::string_view input);
// Parse request-only v2 JSON, rejecting nodes/edges. Scalar business rules and
// references to the selected graph are checked by the computation entry point.
[[nodiscard]] AnalysisRequest parse_analysis_request(std::string_view input);
[[nodiscard]] EngineInput parse_engine_request(std::string_view input);
// Parse the fixed-graph artifact format and its coordinate/context contract.
// Byte identity and static graph validation belong to the snapshot loader.
[[nodiscard]] ParsedGraphSnapshot parse_graph_snapshot(std::string_view input);
// Load the existing synthetic graph without adding nodes, edges or facilities.
// Runtime coordinates are local meters; Python remains responsible for map coordinates.
[[nodiscard]] EngineInput parse_synthetic_network(
    std::string_view input, Point origin,
    std::optional<std::string> origin_edge_id = std::nullopt,
    bool local_experiment = false);
[[nodiscard]] std::string serialize_engine_result(const EngineResult& result);
[[nodiscard]] std::string serialize_route_result(const RouteResult& result);
[[nodiscard]] std::string serialize_computation_result(const ComputationResult& result);

}  // namespace isochrone
