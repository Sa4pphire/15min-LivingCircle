#include "isochrone/paged_engine.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <limits>
#include <memory_resource>
#include <optional>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include "isochrone/paged_graph.hpp"
#include "detail/computation_graph.hpp"
#include "detail/display_geometry.hpp"
#include "detail/origin_snap.hpp"
#include "detail/path_geometry.hpp"
#include "detail/reachability.hpp"
#include "detail/input_validation.hpp"

namespace isochrone {
namespace {
using paged::EdgeInfo;
using paged::EdgeRef;
using paged::NodeRef;
using detail::kEpsilon;
constexpr double infinity = std::numeric_limits<double>::infinity();
constexpr std::uint64_t virtual_bit = std::uint64_t{1} << 63;

[[noreturn]] void budget_error(const char* message) {
  throw paged::GraphError("QUERY_BUDGET_EXCEEDED", message);
}

// Hash nodes, rehash buckets, vector growth (including the old and new buffers)
// and duplicate priority-queue records all pass through this allocator BEFORE
// allocation. It is deliberately not a monotonic allocator: reverse searches
// for successive service categories release their workspace.
class Budget final : public std::pmr::memory_resource {
 public:
  explicit Budget(std::size_t limit) : limit_(limit) {}
  void charge(std::size_t bytes) {
    if (bytes > limit_ - used_) budget_error("query workspace byte limit exceeded");
    used_ += bytes;
  }
  void product(std::size_t count, std::size_t width) {
    if (width != 0 && count > (limit_ - used_) / width)
      budget_error("query geometry byte limit exceeded");
    charge(count * width);
  }
  void release(std::size_t bytes) noexcept { used_ -= bytes; }
 private:
  void* do_allocate(std::size_t bytes, std::size_t alignment) override {
    charge(bytes);
    try { return std::pmr::new_delete_resource()->allocate(bytes, alignment); }
    catch (...) { used_ -= bytes; throw; }
  }
  void do_deallocate(void* pointer, std::size_t bytes, std::size_t alignment) override {
    std::pmr::new_delete_resource()->deallocate(pointer, bytes, alignment);
    used_ -= bytes;
  }
  bool do_is_equal(const std::pmr::memory_resource& other) const noexcept override {
    return this == &other;
  }
  std::size_t limit_, used_{};
};

struct Mark { EdgeRef edge; NodeRef node; Point point; double offset{}; };
struct MarkRange { std::size_t begin{}, count{}; };
struct Binding {
  std::size_t facility{}, entrance{};
  NodeRef node;
  Point point, street;
  EdgeRef edge;
  double extra{};
  bool legacy{}, same_place{};
};
struct Step {
  NodeRef from, to;
  EdgeRef edge;
  double begin{infinity}, end{infinity}, length{}, wait{};
};
struct Label {
  NodeRef node;
  Point point;
  double time{infinity};
  Step previous;
  bool settled{}, has_previous{};
};
struct QueueItem { double priority{}, time{}; std::uint64_t node{}; };
struct QueueLater {
  bool operator()(const QueueItem& a, const QueueItem& b) const {
    if (a.priority != b.priority) return a.priority > b.priority;
    if (a.time != b.time) return a.time > b.time;
    return a.node > b.node;
  }
};
struct Search {
  explicit Search(Budget& memory) : labels(&memory), queue(&memory) {}
  std::pmr::unordered_map<std::uint64_t, Label> labels;
  std::pmr::vector<QueueItem> queue;
  double arrival(NodeRef node) const {
    const auto it = labels.find(node.id);
    return it != labels.end() && it->second.settled ? it->second.time : infinity;
  }
};

class Query {
 public:
  Query(paged::GraphView& graph, const AnalysisRequest& request,
        const ExecutionControl& control, const PagedComputeLimits& limits)
      : graph(graph), request(request), control(control), limits(limits),
        memory(limits.workspace_bytes), marks(&memory), groups(&memory),
        virtual_marks(&memory), bindings(&memory), touched(&memory) {
    // edge() returns a single bounded owning value; source/cache allocations
    // have their own budgets. Reserve transient edge copies before requesting
    // any of them, independently of the request's sparse search records.
    memory.product(graph.metadata().max_page_bytes, 4);
    memory.charge(16384);  // fixed result/header/stage bookkeeping allowance
  }

  void validate(bool navigation) {
    control.Checkpoint();
    const auto positive = [](double value) { return std::isfinite(value) && value > 0; };
    if (!detail::finite(request.origin) ||
        !positive(request.walking_speed_meters_per_second) ||
        !positive(request.max_origin_snap_meters) ||
        !std::isfinite(request.crossing_wait_seconds) || request.crossing_wait_seconds < 0)
      throw std::invalid_argument("invalid origin, walking speed, snap distance or crossing wait");
    if (!navigation && (!positive(request.threshold_seconds) ||
        !positive(request.display_buffer_meters) || !positive(request.display_area_radius_meters) ||
        !positive(request.display_grid_step_meters) ||
        !std::isfinite(request.display_min_hole_area_square_meters) ||
        request.display_min_hole_area_square_meters < 0))
      throw std::invalid_argument("invalid analysis or display parameters");
    if (request.local_experiment)
      throw paged::GraphError("UNSUPPORTED_PAGED_MODE", "localExperiment is not supported by the paged engine");
    if (request.facilities_only && (request.route_only || request.route_facility_id))
      throw std::invalid_argument("facilitiesOnly cannot be combined with route requests");
    if (request.route_only && !request.route_facility_id)
      throw std::invalid_argument("routeOnly requires routeFacilityId");
    std::pmr::unordered_set<std::string_view> ids(&memory), categories(&memory);
    for (const auto& category : request.service_categories) {
      control.Poll();
      if (category.id.empty() || !categories.insert(category.id).second ||
          (category.data_status != "reviewed_online" && category.data_status != "incomplete"))
        throw std::invalid_argument("invalid or duplicate service category");
    }
    bool found_route = !request.route_facility_id;
    for (const auto& facility : request.facilities) {
      control.Poll();
      if (facility.id.empty() || !ids.insert(facility.id).second)
        throw std::invalid_argument("invalid or duplicate facility id");
      if (!facility.category.empty() && !categories.empty() && !categories.contains(facility.category))
        throw std::invalid_argument("facility references unknown service category");
      if (request.route_facility_id == facility.id) found_route = true;
      if (!facility.entrances.empty() && !facility.access_edge_id.empty())
        throw std::invalid_argument("cannot mix legacy facility access and entrances");
      std::pmr::unordered_set<std::string_view> entrance_ids(&memory);
      for (const auto& entrance : facility.entrances) {
        control.Poll();
        if (entrance.id.empty() || !entrance_ids.insert(entrance.id).second)
          throw std::invalid_argument("invalid or duplicate entrance id");
      }
    }
    if (!found_route) throw std::invalid_argument("routeFacilityId must identify an input facility");
  }

  EdgeInfo load(EdgeRef ref) {
    control.Poll();
    auto edge = graph.edge(ref, control);
    if (edge.ref != ref || edge.edge.path.size() < 2 ||
        !std::isfinite(edge.length) || edge.length <= 0)
      throw paged::GraphError("INVALID_ROUTING_PAGE", "invalid edge returned by graph view");
    return edge;
  }

  void snap_origin() {
    const double radius = std::max(request.max_origin_snap_meters,
        graph.metadata().max_shared_width_meters * .5 + 3.0) + detail::kOriginSideAmbiguityMeters;
    const Bounds bounds{request.origin.x - radius, request.origin.x + radius,
                        request.origin.y - radius, request.origin.y + radius};
    const auto access = [&](const detail::Snap& value) {
      return request.allow_off_network_origin ? value.distance_meters : value.surface_distance_meters;
    };
    const auto in_range = [&](const EdgeInfo& edge, const detail::Snap& value) {
      return request.allow_off_network_origin
          ? value.distance_meters <= request.max_origin_snap_meters + kEpsilon
          : value.surface_distance_meters <=
                (is_shared_walkway(edge.edge) ? 3.0 : request.max_origin_snap_meters) + kEpsilon;
    };
    double best = infinity;
    std::optional<EdgeRef> selected;
    graph.visit_spatial_edges(bounds, [&](EdgeRef ref) {
      auto edge = load(ref);
      if (edge.edge.kind != EdgeKind::walkway) return;
      const auto candidate = detail::project_to_edge(request.origin, edge.edge, 0, control);
      if (in_range(edge, candidate) && (access(candidate) < best - kEpsilon ||
          (std::abs(access(candidate) - best) <= kEpsilon && (!selected || ref.id < selected->id)))) {
        best = access(candidate); selected = ref; origin_snap = candidate;
      }
    }, control);
    if (!selected) throw OriginNotOnWalkway("origin has no compatible walkway within snap distance");
    if (request.origin_edge_id) {
      const auto ref = graph.find_edge(*request.origin_edge_id, control);
      if (!ref) throw OriginNotOnWalkway("originEdgeId does not identify a walkway");
      auto edge = load(*ref);
      const auto candidate = detail::project_to_edge(request.origin, edge.edge, 0, control);
      if (edge.edge.kind != EdgeKind::walkway || !in_range(edge, candidate) ||
          access(candidate) > best + detail::kOriginSideAmbiguityMeters + kEpsilon)
        throw OriginNotOnWalkway("originEdgeId is not a compatible nearby walkway");
      selected = ref; origin_snap = candidate;
    } else {
      const auto winner = load(*selected);
      graph.visit_spatial_edges(bounds, [&](EdgeRef ref) {
        if (ref == *selected) return;
        const auto edge = load(ref);
        if (edge.edge.kind != EdgeKind::walkway || edge.from == winner.from ||
            edge.from == winner.to || edge.to == winner.from || edge.to == winner.to) return;
        const auto candidate = detail::project_to_edge(request.origin, edge.edge, 0, control);
        if (in_range(edge, candidate) && access(candidate) <= best + detail::kOriginSideAmbiguityMeters + kEpsilon)
          throw AmbiguousOriginSide("origin is ambiguous between nearby walkway sides");
      }, control);
    }
    origin_edge = *selected;
    const auto edge = load(origin_edge);
    origin = add_mark(edge, origin_snap.offset_meters, origin_snap.point);
    access_seconds = origin_snap.distance_meters / request.walking_speed_meters_per_second;
  }

  NodeRef add_mark(const EdgeInfo& edge, double offset, Point point) {
    bool exists = false;
    for (const auto& mark : marks) {
      control.Poll();
      if (mark.edge != edge.ref) continue;
      exists = true;
      if (std::abs(mark.offset - offset) <= kEpsilon) return mark.node;
    }
    if (!exists) {
      marks.push_back({edge.ref, edge.from, graph.node(edge.from, control).point, 0});
      marks.push_back({edge.ref, edge.to, graph.node(edge.to, control).point, edge.length});
    }
    if (offset <= kEpsilon) return edge.from;
    if (offset >= edge.length - kEpsilon) return edge.to;
    const NodeRef node{virtual_bit | (++next_virtual), 0};
    marks.push_back({edge.ref, node, point, offset});
    return node;
  }

  void prepare_entrances() {
    for (std::size_t fi = 0; fi < request.facilities.size(); ++fi) {
      const auto& facility = request.facilities[fi];
      const std::size_t count = facility.entrances.empty() ? 1 : facility.entrances.size();
      for (std::size_t ei = 0; ei < count; ++ei) {
        control.Poll();
        const bool legacy = facility.entrances.empty();
        const auto& edge_id = legacy ? facility.access_edge_id : facility.entrances[ei].access_edge_id;
        const Point street = legacy ? facility.access_point : facility.entrances[ei].street_access_point;
        if (edge_id.empty() || !detail::finite(street)) throw std::invalid_argument("invalid facility access");
        const auto ref = graph.find_edge(edge_id, control);
        if (!ref) throw std::invalid_argument("facility accessEdgeId does not exist");
        const auto edge = load(*ref);
        if (edge.edge.kind != EdgeKind::walkway) throw std::invalid_argument("facility access edge must be a walkway");
        const auto snap = detail::project_to_edge(street, edge.edge, 0, control);
        if (snap.surface_distance_meters > detail::kFacilityAccessTolerance + kEpsilon)
          throw std::invalid_argument("facility access point is not on its walkway");
        double path_length = 0;
        const bool has_path = !legacy && !facility.entrances[ei].access_path.empty();
        if (has_path) {
          const auto& path = facility.entrances[ei].access_path;
          if (path.size() < 2 || path.size() > 1000 ||
              detail::distance(path.front(), street) > detail::kEndpointTolerance)
            throw std::invalid_argument("invalid facility access path");
          for (const auto point : path) {
            control.Poll();
            if (!detail::finite(point)) throw std::invalid_argument("non-finite facility path coordinate");
          }
          path_length = detail::path_length(path, control);
          if (!(path_length > kEpsilon)) throw std::invalid_argument("facility access path must have positive length");
        }
        const auto node = add_mark(edge, snap.offset_meters, snap.point);
        bindings.push_back({fi, ei, node, snap.point, street, *ref,
            (snap.distance_meters + path_length) / request.walking_speed_meters_per_second,
            legacy, !has_path && *ref == origin_edge &&
                    detail::distance(street, request.origin) <= kEpsilon});
      }
    }
    std::sort(marks.begin(), marks.end(), [](const Mark& a, const Mark& b) {
      return a.edge.id != b.edge.id ? a.edge.id < b.edge.id : a.offset < b.offset;
    });
    for (std::size_t begin = 0; begin < marks.size();) {
      std::size_t end = begin + 1;
      while (end < marks.size() && marks[end].edge.id == marks[begin].edge.id) ++end;
      groups.emplace(marks[begin].edge.id, MarkRange{begin, end - begin});
      for (std::size_t i = begin; i < end; ++i) {
        if (marks[i].node.id & virtual_bit) virtual_marks.emplace(marks[i].node.id, i);
      }
      begin = end;
    }
  }

  double wait(EdgeKind kind, std::optional<double> value) const {
    const double result = kind == EdgeKind::crossing ? value.value_or(request.crossing_wait_seconds) : 0;
    if (!std::isfinite(result) || result < 0)
      throw paged::GraphError("INVALID_ROUTING_PAGE", "negative or non-finite edge wait");
    return result;
  }

  template<class Visitor>
  void overlay_neighbors(NodeRef from, MarkRange range, const Visitor& visit) {
    for (std::size_t i = range.begin; i < range.begin + range.count; ++i) {
      control.Poll();
      const auto& mark = marks[i];
      if (mark.node.id != from.id) continue;
      const auto emit = [&](std::size_t j) {
        const auto& next = marks[j];
        const double length = std::abs(mark.offset - next.offset);
        if (length <= kEpsilon) return;
        visit(next.node, next.point, Step{from, next.node, mark.edge, mark.offset, next.offset, length, 0});
      };
      if (i > range.begin) emit(i - 1);
      if (i + 1 < range.begin + range.count) emit(i + 1);
    }
  }

  template<class Visitor>
  void neighbors(NodeRef from, const Visitor& visit) {
    if (from.id & virtual_bit) {
      const auto& mark = marks.at(virtual_marks.at(from.id));
      overlay_neighbors(from, groups.at(mark.edge.id), visit);
      return;
    }
    graph.visit_arcs(from, [&](const paged::Arc& arc) {
      control.Poll();
      const auto split = groups.find(arc.edge.id);
      if (split != groups.end()) { overlay_neighbors(from, split->second, visit); return; }
      if (!std::isfinite(arc.length) || arc.length <= 0 || !detail::finite(arc.target_point))
        throw paged::GraphError("INVALID_ROUTING_PAGE", "invalid adjacency arc");
      visit(arc.to, arc.target_point,
          Step{from, arc.to, arc.edge, infinity, infinity, arc.length, wait(arc.kind, arc.wait_seconds)});
    }, control);
  }

  void enqueue(Search& search, NodeRef node, Point point, double time,
               double heuristic, const Step* step = nullptr) {
    if (!std::isfinite(time) || time < 0 || !std::isfinite(heuristic) || heuristic < 0)
      throw paged::GraphError("INVALID_ROUTING_PAGE", "non-finite routing cost");
    auto it = search.labels.find(node.id);
    if (it != search.labels.end() && time >= it->second.time) return;
    if (search.queue.size() >= limits.max_queue_entries) budget_error("query priority queue entry limit exceeded");
    if (it == search.labels.end()) {
      if (search.labels.size() >= limits.max_expanded_nodes) budget_error("query discovered node limit exceeded");
      it = search.labels.emplace(node.id, Label{node, point}).first;
    }
    auto& label = it->second;
    label.time = time; label.settled = false; label.has_previous = step != nullptr;
    if (step) label.previous = *step;
    search.queue.push_back({time + heuristic, time, node.id});
    std::push_heap(search.queue.begin(), search.queue.end(), QueueLater{});
  }

  std::optional<Label> pop(Search& search) {
    while (!search.queue.empty()) {
      control.Poll();
      std::pop_heap(search.queue.begin(), search.queue.end(), QueueLater{});
      const auto top = search.queue.back(); search.queue.pop_back();
      auto& label = search.labels.at(top.node);
      if (label.settled || top.time != label.time) continue;
      if (++expanded > limits.max_expanded_nodes) budget_error("query expanded node limit exceeded");
      label.settled = true;
      return label;  // copy, because callbacks can rehash the sparse map
    }
    return std::nullopt;
  }

  void touch(EdgeRef edge) {
    if (!touched.contains(edge.id)) {
      if (touched.size() >= limits.max_touched_edges) budget_error("query reachable edge limit exceeded");
      touched.emplace(edge.id, edge);
    }
  }

  void dijkstra(Search& search, bool exact_facilities, bool collect_geometry) {
    enqueue(search, origin, origin_snap.point, access_seconds, 0);
    std::pmr::unordered_set<std::uint64_t> targets(&memory);
    if (exact_facilities) for (const auto& binding : bindings) {
      if (!binding.same_place) targets.insert(binding.node.id);
    }
    while (!search.queue.empty()) {
      control.Poll();
      // Settled targets have exact times, even when outside the isochrone.
      // Also finish the threshold closure for the legacy AnalysisResult node
      // counts in facilitiesOnly/routeOnly. Independent navigation uses A* and
      // has no isochrone budget or counts at all.
      if (targets.empty() && search.queue.front().time > request.threshold_seconds + kEpsilon) break;
      const auto current = pop(search);
      if (!current) break;
      targets.erase(current->node.id);
      neighbors(current->node, [&](NodeRef node, Point point, const Step& step) {
        const bool within = current->time <= request.threshold_seconds + kEpsilon;
        if (collect_geometry && within) touch(step.edge);
        const double candidate = current->time + step.length / request.walking_speed_meters_per_second + step.wait;
        // Exact facility queries can extend beyond T. A finite frontier that
        // hits a budget fails explicitly, never as an unreachable facility.
        if (!targets.empty() || candidate <= request.threshold_seconds + kEpsilon)
          enqueue(search, node, point, candidate, 0, &step);
      });
    }
  }

  void reverse_category(Search& search, std::string_view category) {
    for (const auto& binding : bindings) {
      if (request.facilities[binding.facility].category == category && binding.extra <= request.threshold_seconds + kEpsilon)
        enqueue(search, binding.node, binding.point, binding.extra, 0);
    }
    while (const auto current = pop(search)) {
      neighbors(current->node, [&](NodeRef node, Point point, const Step& step) {
        const double candidate = current->time + step.length / request.walking_speed_meters_per_second + step.wait;
        if (candidate <= request.threshold_seconds + kEpsilon) enqueue(search, node, point, candidate, 0);
      });
    }
  }

  void admit_points(std::size_t count) {
    if (count > limits.max_result_points - result_points) budget_error("query result point limit exceeded");
    result_points += count;
  }
  void admit_edge(const EdgeInfo& edge, std::size_t copies = 1) {
    const auto count = edge.edge.path.size() + 2;
    if (copies > limits.max_result_points / count) budget_error("query result point limit exceeded");
    admit_points(count * copies);
    memory.product(copies, 4 * sizeof(ReachableEdge) + edge.edge.id.size() * 4);
    memory.product(count * copies, sizeof(Point) * 8);
  }

  paged::GraphView& graph;
  const AnalysisRequest& request;
  const ExecutionControl& control;
  const PagedComputeLimits& limits;
  Budget memory;
  std::pmr::vector<Mark> marks;
  std::pmr::unordered_map<std::uint64_t, MarkRange> groups;
  std::pmr::unordered_map<std::uint64_t, std::size_t> virtual_marks;
  std::pmr::vector<Binding> bindings;
  std::pmr::unordered_map<std::uint64_t, EdgeRef> touched;
  NodeRef origin;
  EdgeRef origin_edge;
  detail::Snap origin_snap;
  double access_seconds{};
  std::size_t expanded{}, result_points{};
  std::uint64_t next_virtual{};
};

Point node_point(Query& query, NodeRef node) {
  if (node.id & virtual_bit) return query.marks.at(query.virtual_marks.at(node.id)).point;
  return query.graph.node(node, query.control).point;
}

std::pair<const Binding*, double> best_binding(Query& query, const Search& search,
                                                std::size_t facility) {
  const Binding* best = nullptr;
  double time = infinity;
  for (const auto& binding : query.bindings) {
    query.control.Poll();
    if (binding.facility != facility) continue;
    const double candidate = binding.same_place ? 0 : search.arrival(binding.node) + binding.extra;
    // Input entrance order resolves exact ties, matching the resident engine.
    if (candidate < time) { best = &binding; time = candidate; }
  }
  return {best, time};
}

void astar(Query& query, Search& search) {
  if (query.bindings.empty()) throw std::invalid_argument("destination has no entrances");
  for (const auto& binding : query.bindings) if (binding.same_place) return;
  // Publication supplies a global edge-length / endpoint-distance lower bound.
  // Recheck only request-local split arcs, whose endpoints did not exist at
  // publication. Unknown/nonpositive metadata gives admissible h=0.
  double ratio = query.graph.metadata().heuristic_ratio;
  if (!std::isfinite(ratio) || ratio <= 0 || ratio > 1) ratio = 0;
  for (const auto& [id, range] : query.groups) {
    (void)id;
    for (std::size_t i = range.begin + 1; i < range.begin + range.count; ++i) {
      query.control.Poll();
      const auto& a = query.marks[i-1]; const auto& b = query.marks[i];
      const double distance = detail::distance(node_point(query, a.node), node_point(query, b.node));
      if (distance > 0) ratio = std::min(ratio, (b.offset-a.offset) / distance);
    }
  }
  std::pmr::vector<Point> targets(&query.memory);
  for (const auto& binding : query.bindings) targets.push_back(node_point(query, binding.node));
  const auto heuristic = [&](Point point) {
    double best = infinity;
    for (std::size_t i = 0; i < targets.size(); ++i) {
      query.control.Poll();
      best = std::min(best, ratio * detail::distance(point, targets[i]) /
          query.request.walking_speed_meters_per_second + query.bindings[i].extra);
    }
    // Round down, never intentionally overestimate because of FP multiplication.
    return best > 0 ? std::max(0.0, std::nextafter(best, 0.0) - kEpsilon) : 0.0;
  };
  query.enqueue(search, query.origin, node_point(query, query.origin), query.access_seconds,
                heuristic(node_point(query, query.origin)));
  double best_total = infinity;
  while (!search.queue.empty()) {
    query.control.Poll();
    if (search.queue.front().priority > best_total + kEpsilon) break;
    const auto current = query.pop(search);
    if (!current) break;
    for (const auto& binding : query.bindings) {
      if (binding.node.id == current->node.id)
        best_total = std::min(best_total, current->time + binding.extra);
    }
    query.neighbors(current->node, [&](NodeRef node, Point point, const Step& step) {
      const double time = current->time + step.length / query.request.walking_speed_meters_per_second + step.wait;
      const double lower = heuristic(point);
      if (time + lower <= best_total + kEpsilon) query.enqueue(search, node, point, time, lower, &step);
    });
  }
}

RoutePath restore_route(Query& query, const Search& search, std::size_t facility_index,
                         const Binding* binding, double total, const char* algorithm) {
  RoutePath route;
  const auto& facility = query.request.facilities[facility_index];
  route.facility_id = facility.id; route.algorithm = algorithm;
  route.connected = std::isfinite(total);
  if (!route.connected) return route;
  if (!binding) throw paged::GraphError("INVALID_ROUTING_PAGE", "route has no destination binding");
  route.entrance_id = binding->legacy ? facility.id : facility.entrances[binding->entrance].id;
  route.travel_time_seconds = total;
  const auto append = [&](std::string id, std::string kind, std::vector<Point> path, double time) {
    const double length = detail::path_length(path, query.control);
    if (path.size() < 2 || length <= kEpsilon) return;
    route.length_meters += length;
    for (const auto point : path) {
      query.control.Poll();
      if (route.path.empty() || detail::distance(route.path.back(), point) > kEpsilon)
        route.path.push_back(point);
    }
    route.segments.push_back({std::move(id), std::move(kind), std::move(path), time});
  };
  if (total > kEpsilon) {
    query.admit_points(8); query.memory.charge(2048);
    append("", "origin_access", {query.request.origin, query.origin_snap.point}, query.access_seconds);
    std::pmr::vector<Step> reverse(&query.memory);
    NodeRef cursor = binding->node;
    while (cursor.id != query.origin.id) {
      query.control.Poll();
      const auto it = search.labels.find(cursor.id);
      if (it == search.labels.end() || !it->second.has_previous || reverse.size() >= search.labels.size())
        throw paged::GraphError("INVALID_ROUTING_PAGE", "invalid route predecessor chain");
      reverse.push_back(it->second.previous); cursor = it->second.previous.from;
    }
    for (auto it = reverse.rbegin(); it != reverse.rend(); ++it) {
      query.control.Poll();
      const auto edge = query.load(it->edge);
      query.admit_edge(edge, 2);
      const bool split = std::isfinite(it->begin);
      double begin = split ? it->begin : it->from.id == edge.from.id ? 0.0 : edge.length;
      double end = split ? it->end : it->from.id == edge.from.id ? edge.length : 0.0;
      auto path = detail::slice(edge.edge.path, std::min(begin,end), std::max(begin,end), query.control);
      if (begin > end) std::reverse(path.begin(), path.end());
      route.crossing_wait_seconds += it->wait;
      append(edge.edge.id, edge_kind_name(edge.edge.kind), std::move(path),
             it->length / query.request.walking_speed_meters_per_second + it->wait);
    }
    append("", "facility_access", {binding->point, binding->street},
        detail::distance(binding->point, binding->street) / query.request.walking_speed_meters_per_second);
    if (!binding->legacy) {
      const auto& path = facility.entrances[binding->entrance].access_path;
      query.admit_points(path.size() * 2); query.memory.product(path.size(), sizeof(Point) * 8);
      append("", "facility_access", path, detail::path_length(path, query.control) /
             query.request.walking_speed_meters_per_second);
    }
  }
  if (route.path.empty()) {
    query.admit_points(2); query.memory.charge(2 * sizeof(Point));
    route.path = {query.request.origin, query.request.origin};
  }
  return route;
}

// This is an output view of already touched edges, not another search graph.
// It contains neither the whole region nor adjacency; all shortest paths use
// the sparse SQL-backed Query above. The existing geometry formulas remain.
struct Geometry {
  explicit Geometry(Budget& memory) : refs(&memory), indices(&memory) {}
  detail::ComputationGraph state;
  std::pmr::vector<NodeRef> refs;
  std::pmr::unordered_map<std::uint64_t, std::size_t> indices;
};

void build_geometry(Query& query, Geometry& output) {
  const auto index = [&](NodeRef ref, Point point) {
    const auto found = output.indices.find(ref.id);
    if (found != output.indices.end()) return found->second;
    const auto value = output.refs.size();
    query.memory.charge(sizeof(Point) * 2 + sizeof(double) * 6);
    output.refs.push_back(ref); output.state.graph_points.push_back(point);
    output.indices.emplace(ref.id, value); return value;
  };
  std::pmr::vector<EdgeRef> ordered(&query.memory);
  for (const auto& [id, ref] : query.touched) { (void)id; ordered.push_back(ref); }
  std::sort(ordered.begin(), ordered.end(), [](EdgeRef a, EdgeRef b) { return a.id < b.id; });
  for (auto ref : ordered) {
    query.control.Poll();
    const auto edge = query.load(ref);
    const auto add = [&](NodeRef from, NodeRef to, Point a, Point b, double begin, double end) {
      if (end - begin <= kEpsilon) return;
      // Account before vectors/paths are created, including interval/result copies.
      query.admit_edge(edge, 4);
      const auto first = index(from, a), last = index(to, b);
      output.state.edges.push_back({edge.edge.id, edge.edge.kind, first, last,
          detail::slice(edge.edge.path, begin, end, query.control), end-begin, begin,
          edge.edge.width_meters, query.wait(edge.edge.kind, edge.edge.wait_seconds)});
    };
    const auto group = query.groups.find(ref.id);
    if (group == query.groups.end()) {
      add(edge.from, edge.to, edge.edge.path.front(), edge.edge.path.back(), 0, edge.length);
    } else {
      const auto range = group->second;
      for (std::size_t i = range.begin + 1; i < range.begin + range.count; ++i) {
        const auto& a = query.marks[i-1]; const auto& b = query.marks[i];
        add(a.node, b.node, a.point, b.point, a.offset, b.offset);
      }
    }
  }
}

std::vector<double> geometry_times(const Geometry& geometry, const Search& search) {
  std::vector<double> result;
  result.reserve(geometry.refs.size());
  for (const auto ref : geometry.refs) result.push_back(search.arrival(ref));
  return result;
}

class DisplayReservation {
 public:
  DisplayReservation(Budget& memory, std::size_t bytes) : memory_(memory), bytes_(bytes) {
    memory_.charge(bytes_);
  }
  ~DisplayReservation() { memory_.release(bytes_); }
  DisplayReservation(const DisplayReservation&) = delete;
  DisplayReservation& operator=(const DisplayReservation&) = delete;
 private:
  Budget& memory_;
  std::size_t bytes_;
};

std::size_t display_allowance(Query& query, const std::vector<ReachableEdge>& edges, double padding) {
  if (edges.empty()) return 0;
  Bounds bounds{infinity, -infinity, infinity, -infinity};
  double width = 0;
  for (const auto& edge : edges) {
    width = std::max(width, edge.width_meters / 2);
    for (auto p : edge.path) {
      query.control.Poll();
      bounds.min_x = std::min(bounds.min_x,p.x); bounds.max_x = std::max(bounds.max_x,p.x);
      bounds.min_y = std::min(bounds.min_y,p.y); bounds.max_y = std::max(bounds.max_y,p.y);
    }
  }
  const double step = query.request.display_grid_step_meters;
  padding = std::max(padding, width) + step * 4;
  const double cols = std::ceil((bounds.max_x-bounds.min_x+2*padding)/step)+2;
  const double rows = std::ceil((bounds.max_y-bounds.min_y+2*padding)/step)+2;
  if (!std::isfinite(cols*rows) || cols*rows > query.limits.max_display_cells ||
      cols > 1000 || rows > 1000) budget_error("query display grid limit exceeded");
  const auto cells = static_cast<std::size_t>(cols*rows);
  // Conservative workspace/output allowance for scalar grids, contour segments,
  // ring maps, flood-fill queues, plus two copies retained during JSON encoding.
  if (cells > std::numeric_limits<std::size_t>::max()/1024)
    budget_error("query display allocation overflow");
  return cells * 1024;
}

void retain_polygons(Query& query, const std::vector<DisplayPolygon>& polygons) {
  // The peak was admitted before rasterization; replace the temporary allowance
  // with retained output/serialization capacity, so categories can reuse scratch.
  for (const auto& polygon : polygons) {
    query.memory.charge(sizeof(DisplayPolygon)*2);
    const auto ring = [&](const Ring& value) {
      query.admit_points(value.size());
      query.memory.product(value.capacity(), sizeof(Point)*4);
    };
    ring(polygon.outer);
    query.memory.product(polygon.holes.capacity(), sizeof(Ring)*2);
    for (const auto& hole : polygon.holes) ring(hole);
  }
}

template<class Result>
void describe_origin(const Query& query, Result& result) {
  result.snapped_origin = query.origin_snap.point;
  result.snap_distance_meters = query.origin_snap.distance_meters;
  result.origin_access_seconds = query.access_seconds;
  if (query.request.allow_off_network_origin && query.origin_snap.distance_meters > kEpsilon)
    result.warnings.push_back("UNVERIFIED_STRAIGHT_LINE_ORIGIN_ACCESS");
  if (query.origin_snap.distance_meters > 10) result.warnings.push_back("ORIGIN_SNAP_OVER_10_METERS");
}

}  // namespace

EngineResult compute_paged_reachability(paged::GraphView& graph, const AnalysisRequest& request,
    const ExecutionControl& control, const PagedComputeLimits& limits) {
  const auto started = std::chrono::steady_clock::now();
  Query query(graph, request, control, limits);
  query.validate(false); query.snap_origin();
  if (query.access_seconds >= request.threshold_seconds - kEpsilon)
    throw OriginNotOnWalkway("reaching the nearest walkway uses the entire time budget");
  query.prepare_entrances();
  EngineResult result;
  describe_origin(query, result);
  Search search(query.memory);
  const bool geometry_needed = !request.facilities_only && !request.route_only;
  query.dijkstra(search, !request.facilities.empty(), geometry_needed);
  result.stage_timings_ms.emplace_back("pagedDijkstra",
      std::chrono::duration<double,std::milli>(std::chrono::steady_clock::now()-started).count());
  for (const auto& [id, label] : search.labels) {
    control.Poll();
    if (label.settled && label.time <= request.threshold_seconds && !(id & virtual_bit))
      ++result.reachable_node_count;
    if (label.settled && std::abs(label.time-request.threshold_seconds) <= kEpsilon) {
      query.admit_points(1); query.memory.charge(sizeof(Point)*2);
      result.frontier.push_back(label.point);
    }
  }
  for (std::size_t i = 0; i < request.facilities.size(); ++i) {
    control.Poll();
    const auto& facility = request.facilities[i];
    query.memory.charge(sizeof(FacilityTravelTime)*2 + facility.id.size()*4 + facility.category.size()*2 + 4096);
    const auto [binding, time] = best_binding(query, search, i);
    const Binding* first = binding;
    if (!first) for (const auto& value : query.bindings) if (value.facility == i) { first = &value; break; }
    const std::string access_id = first ? query.load(first->edge).edge.id : "";
    std::optional<std::string> entrance;
    if (binding) entrance = binding->legacy ? facility.id : facility.entrances[binding->entrance].id;
    result.facility_travel_times.push_back({facility.id, access_id,
        std::isfinite(time) ? std::optional<double>{time} : std::nullopt,
        time <= request.threshold_seconds + kEpsilon, facility.category, entrance});
    if (request.route_facility_id == facility.id) {
      FacilityRoute route;
      static_cast<RoutePath&>(route) = restore_route(query, search, i, binding, time, "dijkstra");
      route.within_threshold = time <= request.threshold_seconds + kEpsilon;
      result.facility_route = std::move(route);
    }
  }
  if (!geometry_needed) { control.Checkpoint(); return result; }
  Geometry geometry(query.memory);
  build_geometry(query, geometry);
  auto arrival = geometry_times(geometry, search);
  const auto reachable = detail::append_reachable_edges(geometry.state, request, arrival, result, control);
  detail::RoadClosureFillStats closure;
  {
    const DisplayReservation reservation(query.memory, display_allowance(query, result.reachable_edges,
        std::max(request.display_area_radius_meters * 3.0, request.display_buffer_meters)));
    result.display_polygons = detail::isochrone_polygons(result.reachable_edges, reachable.timed_edges,
        arrival, request.threshold_seconds, request.walking_speed_meters_per_second,
        request.display_area_radius_meters, request.display_buffer_meters,
        request.display_grid_step_meters, request.display_min_hole_area_square_meters, closure, control);
  }
  retain_polygons(query, result.display_polygons);
  result.closed_road_face_count = closure.face_count;
  result.road_closure_filled_cell_count = closure.filled_cell_count;
  for (const auto& category : request.service_categories) {
    GrayZone zone;
    zone.category = category.id;
    zone.status = category.data_status == "reviewed_online" ? "candidate" : "data_insufficient";
    zone.reachable_length_meters = reachable.reachable_street_length;
    if (category.data_status == "reviewed_online") {
      Search reverse(query.memory);
      query.reverse_category(reverse, category.id);
      const auto service = geometry_times(geometry, reverse);
      for (const auto& edge : geometry.state.edges) {
        control.Poll();
        if (edge.kind != EdgeKind::walkway) continue;
        const auto from_origin = detail::reachable_intervals(edge, arrival, request.threshold_seconds,
                                                           request.walking_speed_meters_per_second);
        const auto from_service = detail::reachable_intervals(edge, service, request.threshold_seconds,
                                                            request.walking_speed_meters_per_second);
        for (auto interval : detail::subtract_intervals(from_origin, from_service, control)) {
          query.admit_points(edge.path.size()+2);
          query.memory.product(edge.path.size()+2, sizeof(Point)*8);
          query.memory.charge(sizeof(ReachableEdge)*4 + edge.source_id.size()*4);
          zone.uncovered_edges.push_back({edge.source_id, edge.kind,
              detail::slice(edge.path, interval.from, interval.to, control), edge.width_meters});
          zone.uncovered_length_meters += interval.to-interval.from;
        }
      }
      {
        const DisplayReservation reservation(query.memory,
            display_allowance(query, zone.uncovered_edges, request.display_buffer_meters));
        zone.display_polygons = detail::display_polygons(zone.uncovered_edges,
            request.display_buffer_meters, request.display_grid_step_meters, control);
      }
      retain_polygons(query, zone.display_polygons);
    }
    result.gray_zones.push_back(std::move(zone));
  }
  if (result.frontier.empty()) result.warnings.push_back(reachable.blocked_crossing
      ? "CROSSING_NOT_COMPLETED_WITHIN_THRESHOLD" : "NETWORK_MAY_END_BEFORE_TIME_LIMIT");
  if (result.display_polygons.empty()) result.warnings.push_back("NO_DISPLAY_POLYGON");
  control.Checkpoint();
  return result;
}

RouteResult compute_paged_route(paged::GraphView& graph, const RouteRequest& route,
    const ExecutionControl& control, const PagedComputeLimits& limits) {
  const auto started = std::chrono::steady_clock::now();
  const auto request = detail::route_geometry_request(route);
  Query query(graph, request, control, limits);
  query.validate(true); query.snap_origin(); query.prepare_entrances();
  RouteResult result;
  describe_origin(query, result);
  Search search(query.memory);
  astar(query, search);
  const auto [binding, time] = best_binding(query, search, 0);
  result.route = restore_route(query, search, 0, binding, time, "astar");
  result.stage_timings_ms.emplace_back("pagedAstar",
      std::chrono::duration<double,std::milli>(std::chrono::steady_clock::now()-started).count());
  control.Checkpoint();
  return result;
}

ComputationResult compute_paged(paged::GraphView& graph, const EngineInput& input,
    const ExecutionControl& control, const PagedComputeLimits& limits) {
  detail::validate_schema_version(input.schema_version);
  if (!input.graph.nodes.empty() || !input.graph.edges.empty())
    throw std::invalid_argument("paged computation accepts request-only input");
  if (input.route_request) return compute_paged_route(graph, *input.route_request, control, limits);
  return compute_paged_reachability(graph, input.request, control, limits);
}

}  // namespace isochrone
