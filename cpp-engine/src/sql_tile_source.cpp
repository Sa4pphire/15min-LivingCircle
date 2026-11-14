#include "isochrone/sql_tile_source.hpp"

#include <mysql.h>
#include <openssl/evp.h>

#include <algorithm>
#include <charconv>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <list>
#include <mutex>
#include <unordered_map>
#include <utility>

namespace isochrone::paged {
namespace {
using Clock = std::chrono::steady_clock;
std::string digest(std::string_view input) {
  unsigned char out[EVP_MAX_MD_SIZE]; unsigned length{};
  if (!EVP_Digest(input.data(), input.size(), out, &length, EVP_sha256(), nullptr) || length != 32)
    throw GraphError("ROUTING_STORAGE_ERROR", "Routing digest unavailable");
  constexpr char hex[] = "0123456789abcdef";
  std::string result(64, '0');
  for (unsigned i = 0; i < length; ++i) {
    result[2*i] = hex[out[i] >> 4]; result[2*i+1] = hex[out[i] & 15];
  }
  return result;
}
void validate_identity(const GraphIdentity& id) {
  if (id.region_id.empty() || id.region_id.size() > 80 || id.version_id.size() != 64 || id.model_version != 1 ||
      !std::all_of(id.region_id.begin(), id.region_id.end(), [](char c) {
        return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-' || c == '_'; }) ||
      !std::all_of(id.version_id.begin(), id.version_id.end(), [](char c) {
        return (c >= 'a' && c <= 'f') || (c >= '0' && c <= '9'); }))
    throw GraphError("INVALID_GRAPH_ID", "Invalid SQL routing identity");
}
std::uint64_t unsigned_number(std::string_view text) {
  std::uint64_t value{};
  const auto parsed = std::from_chars(text.data(), text.data()+text.size(), value);
  if (parsed.ec != std::errc{} || parsed.ptr != text.data()+text.size())
    throw GraphError("ROUTING_DATA_INVALID", "Invalid routing SQL number");
  return value;
}
std::string where_identity(const GraphIdentity& id) {
  // All identity characters were validated before constructing this clause.
  return "region_id='" + id.region_id + "' AND version_id='" + id.version_id +
         "' AND model_version=" + std::to_string(id.model_version);
}
void check_ref(std::uint64_t id, std::uint64_t page) {
  if (!id || !page || id > kMaxReference || page > kMaxReference)
    throw GraphError("ROUTING_DATA_INVALID", "Invalid routing reference");
}
struct ReadState {
  PageReadLimits limits;
  PageReadStats stats;
  std::uint64_t spatial_cells{};
  void query() {
    if (stats.sql_queries >= limits.max_sql_queries)
      throw GraphError("ROUTING_BUDGET_EXCEEDED", "SQL query budget exhausted");
    ++stats.sql_queries;
  }
  void require_bytes(std::uint64_t count) const {
    if (count > limits.max_read_bytes - std::min(stats.read_bytes, limits.max_read_bytes))
      throw GraphError("ROUTING_BUDGET_EXCEEDED", "Routing read byte budget exhausted");
  }
};
}

struct SqlTileSource::Impl {
  struct Slot { MYSQL* connection{}; bool busy{}; };
  struct Lease {
    Impl* owner; std::size_t index;
    Lease(Impl* source, std::size_t slot) : owner(source), index(slot) {}
    Lease(const Lease&) = delete;
    Lease& operator=(const Lease&) = delete;
    Lease(Lease&& other) noexcept : owner(std::exchange(other.owner, nullptr)), index(other.index) {}
    ~Lease() { if (owner) owner->release(index); }
    MYSQL* get() const { return owner->slots[index].connection; }
  };
  struct Entry {
    std::shared_ptr<const DecodedPage> page;
    std::list<std::string>::iterator recent;
    std::size_t bytes;
  };
  SqlTileConfig config;
  std::mutex pool_mutex, cache_mutex;
  std::condition_variable available;
  std::vector<Slot> slots;
  // A miss uses bounded decode scratch. Serialize misses rather than allowing
  // every compute handler to simultaneously materialize a JSON DOM.
  std::timed_mutex loading;
  std::list<std::string> recent;
  std::unordered_map<std::string, Entry> cache;
  std::size_t cached_bytes{};
  std::size_t reserved_bytes{};

  explicit Impl(SqlTileConfig options) : config(std::move(options)) {
    if (config.user.empty() || config.database.empty() || config.password.empty() || config.host.empty() ||
        config.port == 0 || config.port > 65535 || config.pool_size == 0 || config.pool_size > 64 ||
        config.io_timeout_seconds == 0 || config.io_timeout_seconds > 30 ||
        config.decode_reservation_bytes < 24*1024*1024 ||
        config.decode_reservation_bytes > config.cache_bytes)
      throw std::invalid_argument("Invalid SQL routing resource configuration");
    slots.resize(config.pool_size);
    static std::once_flag initialized;
    std::call_once(initialized, [] {
      if (mysql_library_init(0, nullptr, nullptr))
        throw GraphError("ROUTING_STORAGE_ERROR", "MySQL client initialization failed");
    });
  }
  ~Impl() { for (auto& slot : slots) if (slot.connection) mysql_close(slot.connection); }

  Lease acquire(const ExecutionControl& control) {
    control.Checkpoint();
    // A pool handle can move between framework threads, but never concurrently.
    struct ThreadScope {
      ThreadScope() { if (mysql_thread_init()) throw GraphError("ROUTING_STORAGE_ERROR", "MySQL thread initialization failed"); }
      ~ThreadScope() { mysql_thread_end(); }
    };
    thread_local ThreadScope thread_scope;
    (void)thread_scope;
    std::unique_lock lock(pool_mutex);
    const auto until = Clock::now() + std::chrono::seconds(config.io_timeout_seconds);
    while (true) {
      for (std::size_t i = 0; i < slots.size(); ++i) {
        if (slots[i].busy) continue;
        slots[i].busy = true;
        lock.unlock();
        Lease lease{this, i};
        if (!slots[i].connection) {
          MYSQL* connection = mysql_init(nullptr);
          if (!connection) throw GraphError("ROUTING_STORAGE_ERROR", "MySQL client allocation failed");
          slots[i].connection = connection;
          const unsigned timeout = config.io_timeout_seconds;
          const unsigned long packet_limit = 512 * 1024;
          if (mysql_options(connection, MYSQL_OPT_CONNECT_TIMEOUT, &timeout) ||
              mysql_options(connection, MYSQL_OPT_READ_TIMEOUT, &timeout) ||
              mysql_options(connection, MYSQL_OPT_WRITE_TIMEOUT, &timeout) ||
              mysql_options(connection, MYSQL_OPT_MAX_ALLOWED_PACKET, &packet_limit) ||
              mysql_options(connection, MYSQL_SET_CHARSET_NAME, "utf8mb4")) {
            mysql_close(connection); slots[i].connection = nullptr;
            throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing options unavailable");
          }
          if (!mysql_real_connect(connection, config.host.c_str(), config.user.c_str(), config.password.c_str(),
                config.database.c_str(), config.port, nullptr, 0)) {
            mysql_close(connection); slots[i].connection = nullptr;
            throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing connection unavailable");
          }
          if (mysql_autocommit(connection, true)) {
            mysql_close(connection); slots[i].connection = nullptr;
            throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing transaction configuration failed");
          }
        }
        control.Checkpoint();
        // Lease is movable only through this explicit return; ownership transfers.
        return lease;
      }
      control.Checkpoint();
      if (Clock::now() >= until)
        throw GraphError("ROUTING_STORAGE_BUSY", "SQL routing pool wait budget exhausted");
      available.wait_for(lock, std::chrono::milliseconds(20));
    }
  }
  void release(std::size_t index) {
    std::lock_guard lock(pool_mutex);
    auto& slot = slots[index];
    if (slot.connection && mysql_errno(slot.connection)) {
      mysql_close(slot.connection); slot.connection = nullptr;
    }
    slot.busy = false;
    available.notify_one();
  }
  using Rows = std::vector<std::vector<std::string>>;
  Rows select(std::string sql, std::size_t row_limit, std::size_t byte_limit,
              ReadState& state, const ExecutionControl& control) {
    state.require_bytes(byte_limit);
    state.query();
    auto lease = acquire(control);
    MYSQL* connection = lease.get();
    if (mysql_real_query(connection, sql.data(), static_cast<unsigned long>(sql.size())))
      throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing query failed");
    MYSQL_RES* raw = mysql_use_result(connection);
    if (!raw) throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing result unavailable");
    const auto deleter = [](MYSQL_RES* result) { mysql_free_result(result); };
    std::unique_ptr<MYSQL_RES, decltype(deleter)> result(raw, deleter);
    Rows rows;
    std::size_t bytes{};
    while (MYSQL_ROW row = mysql_fetch_row(raw)) {
      control.Checkpoint();
      if (rows.size() == row_limit)
        throw GraphError("ROUTING_DATA_INVALID", "SQL routing result row limit exceeded");
      const auto* lengths = mysql_fetch_lengths(raw);
      const auto fields = mysql_num_fields(raw);
      std::vector<std::string> values;
      values.reserve(fields);
      for (unsigned i = 0; i < fields; ++i) {
        if (!row[i] || lengths[i] > byte_limit - bytes)
          throw GraphError("ROUTING_DATA_INVALID", "SQL routing result byte limit exceeded");
        bytes += lengths[i];
        values.emplace_back(row[i], lengths[i]);
      }
      rows.push_back(std::move(values));
    }
    if (mysql_errno(connection))
      throw GraphError("ROUTING_STORAGE_ERROR", "SQL routing read interrupted");
    state.stats.read_bytes += bytes;
    control.Checkpoint();
    return rows;
  }

  std::shared_ptr<const DecodedPage> hit(const std::string& key) {
    std::lock_guard lock(cache_mutex);
    const auto found = cache.find(key);
    if (found == cache.end()) return {};
    recent.splice(recent.begin(), recent, found->second.recent);
    return found->second.page;
  }
  // Called with cache_mutex held. Borrowed pages remain charged and cannot be
  // evicted just to make accounting look smaller while clients still use them.
  void make_room(std::size_t bytes) {
    if (bytes > config.cache_bytes)
      throw GraphError("ROUTING_BUDGET_EXCEEDED", "Routing allocation exceeds cache budget");
    while (cached_bytes > config.cache_bytes - bytes) {
      bool evicted = false;
      for (auto it = recent.end(); it != recent.begin();) {
        --it;
        auto entry = cache.find(*it);
        if (entry->second.page.use_count() != 1) continue;
        cached_bytes -= entry->second.bytes;
        cache.erase(entry); recent.erase(it); evicted = true; break;
      }
      if (!evicted)
        throw GraphError("ROUTING_STORAGE_BUSY", "Routing cache pages are currently borrowed");
    }
  }
  struct DecodeReservation {
    Impl& owner;
    std::unique_lock<std::timed_mutex> load;
    DecodeReservation(Impl& source, const ExecutionControl& control)
        : owner(source), load(source.loading, std::defer_lock) {
      const auto until = Clock::now() + std::chrono::seconds(owner.config.io_timeout_seconds);
      while (!load.try_lock_for(std::chrono::milliseconds(20))) {
        control.Checkpoint();
        if (Clock::now() >= until)
          throw GraphError("ROUTING_STORAGE_BUSY", "Routing page decode queue is full");
      }
      control.Checkpoint();
      std::lock_guard lock(owner.cache_mutex);
      owner.make_room(owner.config.decode_reservation_bytes);
      owner.reserved_bytes = owner.config.decode_reservation_bytes;
    }
    ~DecodeReservation() {
      std::lock_guard lock(owner.cache_mutex);
      owner.reserved_bytes = 0;
    }
  };
  std::shared_ptr<const DecodedPage> page(const GraphIdentity& identity, std::string_view kind,
      std::uint64_t id, ReadState& state, const ExecutionControl& control) {
    check_ref(id, id);
    const std::string key = identity.region_id + "/" + identity.version_id + "/" +
        std::to_string(identity.model_version) + "/" + std::string(kind) + "/" + std::to_string(id);
    control.Checkpoint();
    if (auto cached = hit(key)) { ++state.stats.cache_hits; return cached; }
    DecodeReservation reservation(*this, control);
    if (auto cached = hit(key)) { ++state.stats.cache_hits; return cached; }
    if (state.stats.page_loads >= state.limits.max_page_loads)
      throw GraphError("ROUTING_BUDGET_EXCEEDED", "Routing page load budget exhausted");
    const auto rows = select("SELECT payload_bytes,sha256,payload FROM region_routing_pages WHERE " +
        where_identity(identity) + " AND kind='" + std::string(kind) + "' AND page_id=" + std::to_string(id) +
        " AND payload_bytes<=262144 AND OCTET_LENGTH(payload)<=262144 LIMIT 1",
        1, kMaxPageBytes + 128, state, control);
    if (rows.empty()) throw GraphError("ROUTING_PAGE_MISSING", "Published routing page is missing or oversized");
    const auto& row = rows.front();
    if (row.size() != 3 || unsigned_number(row[0]) != row[2].size() || digest(row[2]) != row[1])
      throw GraphError("ROUTING_DATA_INVALID", "Routing page checksum or size differs");
    auto decoded = std::make_shared<DecodedPage>(decode_page(kind, id, row[2]));
    ++state.stats.page_loads;
    control.Checkpoint();
    const std::size_t cost = decoded->resident_bytes + key.size()*2 + 512;
    std::lock_guard lock(cache_mutex);
    if (cost > reserved_bytes)
      throw GraphError("ROUTING_BUDGET_EXCEEDED", "One routing page exceeds cache capacity");
    recent.push_front(key);
    try { cache.emplace(key, Entry{decoded, recent.begin(), cost}); }
    catch (...) { recent.pop_front(); throw; }
    // Transfer this page's accounting from the in-flight reservation to LRU.
    reserved_bytes -= cost;
    cached_bytes += cost;
    return decoded;
  }

  class View final : public GraphView {
   public:
    std::shared_ptr<Impl> source;
    GraphMetadata meta;
    ReadState state;
    View(std::shared_ptr<Impl> owner, GraphMetadata data, ReadState budget)
        : source(std::move(owner)), meta(std::move(data)), state(std::move(budget)) {}
    const GraphMetadata& metadata() const noexcept override { return meta; }
    PageReadStats stats() const noexcept override { return state.stats; }
    NodeInfo node(NodeRef ref, const ExecutionControl& control) override {
      check_ref(ref.id, ref.page);
      const auto page = source->page(meta.identity, "topology", ref.page, state, control);
      for (const auto& node : page->nodes) if (node.info.ref == ref) return node.info;
      throw GraphError("ROUTING_DATA_INVALID", "Routing node absent from its owner page");
    }
    void visit_arcs(NodeRef ref, const ArcVisitor& visitor, const ExecutionControl& control) override {
      check_ref(ref.id, ref.page);
      const auto page = source->page(meta.identity, "topology", ref.page, state, control);
      for (const auto& node : page->nodes) if (node.info.ref == ref) {
        for (const auto& arc : node.arcs) { control.Poll(); visitor(arc); }
        return;
      }
      throw GraphError("ROUTING_DATA_INVALID", "Routing node adjacency is unavailable");
    }
    EdgeInfo edge(EdgeRef ref, const ExecutionControl& control) override {
      check_ref(ref.id, ref.page);
      const auto page = source->page(meta.identity, "geometry", ref.page, state, control);
      for (const auto& edge : page->edges) if (edge.ref == ref) return edge;
      throw GraphError("ROUTING_DATA_INVALID", "Routing edge absent from its owner page");
    }
    std::optional<EdgeRef> find_edge(std::string_view id, const ExecutionControl& control) override {
      if (id.empty() || id.size() > 1024) throw std::invalid_argument("Invalid edge identity");
      const auto rows = source->select("SELECT source_id,edge_id,page_id FROM region_routing_edges WHERE " +
          where_identity(meta.identity) + " AND source_id_sha256='" + digest(id) +
          "' AND OCTET_LENGTH(source_id)<=1024 LIMIT 1", 1, 1152, state, control);
      if (rows.empty()) return std::nullopt;
      if (rows[0].size() != 3 || rows[0][0] != id)
        throw GraphError("ROUTING_DATA_INVALID", "Routing edge locator identity differs");
      EdgeRef ref{unsigned_number(rows[0][1]), unsigned_number(rows[0][2])};
      check_ref(ref.id, ref.page); return ref;
    }
    void visit_spatial_edges(Bounds bounds, const EdgeVisitor& visitor,
                             const ExecutionControl& control) override {
      const double values[] = {bounds.min_x,bounds.max_x,bounds.min_y,bounds.max_y};
      for (double value : values) if (!std::isfinite(value) || std::abs(value) > 1e9)
        throw std::invalid_argument("Invalid spatial lookup bounds");
      if (bounds.min_x > bounds.max_x || bounds.min_y > bounds.max_y)
        throw std::invalid_argument("Invalid spatial lookup ordering");
      // Outside the published spatial extent is known empty. Every cell inside
      // it has a header, including deliberately empty cells (page_count = 0).
      bounds.min_x = std::max(bounds.min_x, meta.spatial_bounds.min_x);
      bounds.max_x = std::min(bounds.max_x, meta.spatial_bounds.max_x);
      bounds.min_y = std::max(bounds.min_y, meta.spatial_bounds.min_y);
      bounds.max_y = std::min(bounds.max_y, meta.spatial_bounds.max_y);
      if (bounds.min_x > bounds.max_x || bounds.min_y > bounds.max_y) return;
      const auto lo_x = static_cast<std::int64_t>(std::floor(bounds.min_x/meta.cell_meters));
      const auto hi_x = static_cast<std::int64_t>(std::floor(bounds.max_x/meta.cell_meters));
      const auto lo_y = static_cast<std::int64_t>(std::floor(bounds.min_y/meta.cell_meters));
      const auto hi_y = static_cast<std::int64_t>(std::floor(bounds.max_y/meta.cell_meters));
      const auto remaining = state.limits.max_spatial_cells -
          std::min(state.spatial_cells, state.limits.max_spatial_cells);
      const auto width = static_cast<std::uint64_t>(hi_x-lo_x+1);
      const auto height = static_cast<std::uint64_t>(hi_y-lo_y+1);
      if (width > remaining || height > remaining / width)
        throw GraphError("ROUTING_BUDGET_EXCEEDED", "Spatial lookup cell budget exhausted");
      state.spatial_cells += width * height;
      for (auto x = lo_x; x <= hi_x; ++x) for (auto y = lo_y; y <= hi_y; ++y) {
        const auto cell = where_identity(meta.identity) + " AND cell_x=" + std::to_string(x) +
                         " AND cell_y=" + std::to_string(y);
        const auto header = source->select("SELECT page_count FROM region_routing_cell_headers WHERE " +
            cell + " LIMIT 1", 1, 32, state, control);
        if (header.empty() || header[0].size() != 1)
          throw GraphError("ROUTING_PAGE_MISSING", "Published spatial cell header is missing");
        const auto expected = unsigned_number(header[0][0]);
        if (expected > state.limits.max_page_loads)
          throw GraphError("ROUTING_BUDGET_EXCEEDED", "Spatial cell exceeds page read budget");
        std::uint64_t after = 0;
        while (after < expected) {
          control.Checkpoint();
          const auto rows = source->select("SELECT page_no,page_id FROM region_routing_cells WHERE " +
              cell + " AND page_no>=" + std::to_string(after) +
              " ORDER BY page_no LIMIT 32", 32, 2048, state, control);
          if (rows.empty())
            throw GraphError("ROUTING_PAGE_MISSING", "Published spatial page directory is missing");
          for (const auto& row : rows) {
            if (row.size() != 2) throw GraphError("ROUTING_DATA_INVALID", "Invalid spatial directory");
            const auto number = unsigned_number(row[0]);
            if (number != after || number >= expected)
              throw GraphError("ROUTING_PAGE_MISSING", "Spatial page sequence differs from its header");
            const auto page = source->page(meta.identity, "spatial", unsigned_number(row[1]), state, control);
            for (auto edge : page->spatial) { control.Poll(); visitor(edge); }
            after = number + 1;
          }
        }
      }
    }
  };
};

SqlTileSource::SqlTileSource(SqlTileConfig options) : impl_(std::make_shared<Impl>(std::move(options))) {}
SqlTileSource::~SqlTileSource() = default;
std::unique_ptr<GraphView> SqlTileSource::open(GraphIdentity identity, PageReadLimits limits,
                                             const ExecutionControl& control) {
  validate_identity(identity);
  ReadState state{limits, {}};
  Impl::DecodeReservation reservation(*impl_, control);
  const auto rows = impl_->select("SELECT metadata_sha256,metadata_bytes FROM region_routing_models WHERE " +
      where_identity(identity) + " AND ready=TRUE AND OCTET_LENGTH(metadata_bytes)<=65536 LIMIT 1",
      1, 65536 + 64, state, control);
  if (rows.empty()) throw GraphError("ROUTING_MODEL_NOT_READY", "Published routing model is unavailable");
  if (rows[0].size() != 2 || digest(rows[0][1]) != rows[0][0])
    throw GraphError("ROUTING_DATA_INVALID", "Routing metadata checksum differs");
  auto metadata = decode_metadata(rows[0][1], std::move(identity));
  return std::make_unique<Impl::View>(impl_, std::move(metadata), state);
}
}  // namespace isochrone::paged
