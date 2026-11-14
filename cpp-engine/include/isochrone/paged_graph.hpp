#pragma once

#include <cstdint>
#include <functional>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "isochrone/execution_control.hpp"
#include "isochrone/road_graph.hpp"

namespace isochrone::paged {

inline constexpr std::uint64_t kMaxReference = 9007199254740991ULL;
inline constexpr std::size_t kMaxPageBytes = 262144;
inline constexpr std::size_t kMaxPageValues = 16384;

struct NodeRef {
  std::uint64_t id{}, page{};
  bool operator==(const NodeRef&) const = default;
};
struct EdgeRef {
  std::uint64_t id{}, page{};
  bool operator==(const EdgeRef&) const = default;
};
struct GraphIdentity {
  std::string region_id, version_id;
  int model_version{1};
  bool operator==(const GraphIdentity&) const = default;
};
struct GraphMetadata {
  GraphIdentity identity;
  bool synthetic{};
  Bounds bounds;
  Bounds spatial_bounds;
  double max_shared_width_meters{};
  double heuristic_ratio{};
  double cell_meters{1000.0};
  std::uint64_t node_count{}, edge_count{};
  std::size_t max_page_bytes{kMaxPageBytes};
};
struct NodeInfo {
  NodeRef ref;
  std::string source_id;
  Point point;
};
struct Arc {
  NodeRef to;
  Point target_point;
  EdgeRef edge;
  double length{};
  EdgeKind kind{EdgeKind::walkway};
  std::optional<double> wait_seconds;
};
struct EdgeInfo {
  EdgeRef ref;
  NodeRef from, to;
  WalkEdge edge;
  double length{};
};
struct PageReadStats {
  std::uint64_t sql_queries{}, page_loads{}, read_bytes{}, cache_hits{};
};
class GraphError : public std::runtime_error {
 public:
  GraphError(std::string code, std::string message)
      : std::runtime_error(std::move(message)), code_(std::move(code)) {}
  const std::string& code() const noexcept { return code_; }
 private:
  std::string code_;
};

// One request owns its view; immutable pages can be shared by its source.
// Visitor references are borrowed only during the callback. Do not retain them.
// visit_arcs must enumerate ALL outgoing arcs or throw, never a partial node.
class GraphView {
 public:
  using ArcVisitor = std::function<void(const Arc&)>;
  using EdgeVisitor = std::function<void(EdgeRef)>;
  virtual ~GraphView() = default;
  virtual const GraphMetadata& metadata() const noexcept = 0;
  virtual NodeInfo node(NodeRef, const ExecutionControl&) = 0;
  virtual void visit_arcs(NodeRef, const ArcVisitor&, const ExecutionControl&) = 0;
  virtual EdgeInfo edge(EdgeRef, const ExecutionControl&) = 0;
  virtual std::optional<EdgeRef> find_edge(std::string_view, const ExecutionControl&) = 0;
  virtual void visit_spatial_edges(Bounds, const EdgeVisitor&, const ExecutionControl&) = 0;
  virtual PageReadStats stats() const noexcept { return {}; }
};

struct TopologyNode { NodeInfo info; std::vector<Arc> arcs; };
struct DecodedPage {
  std::vector<TopologyNode> nodes;
  std::vector<EdgeInfo> edges;
  std::vector<EdgeRef> spatial;
  std::size_t resident_bytes{};
};

// Bounded JSON decoding belongs to isochrone_json, not the search core.
GraphMetadata decode_metadata(std::string_view, GraphIdentity);
DecodedPage decode_page(std::string_view kind, std::uint64_t page_id,
                        std::string_view payload);

}  // namespace isochrone::paged
