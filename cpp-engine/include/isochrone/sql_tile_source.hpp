#pragma once

#include <memory>
#include <string>
#include "isochrone/paged_graph.hpp"

namespace isochrone::paged {
struct SqlTileConfig {
  std::string host{"127.0.0.1"}, user, password, database;
  unsigned port{3306}, pool_size{2}, io_timeout_seconds{2};
  // Total page-cache budget includes borrowed entries and one in-flight decode.
  std::size_t cache_bytes{128 * 1024 * 1024};
  std::size_t decode_reservation_bytes{24 * 1024 * 1024};
};
struct PageReadLimits {
  std::uint64_t max_read_bytes{64 * 1024 * 1024};
  std::uint64_t max_page_loads{4096};
  std::uint64_t max_sql_queries{8192};
  std::uint64_t max_spatial_cells{4096};
};

// Optional adapter. One source owns a bounded pool and shared immutable cache.
// A view owns only one pinned identity, read counters and bounded metadata.
class SqlTileSource {
 public:
  explicit SqlTileSource(SqlTileConfig);
  ~SqlTileSource();
  SqlTileSource(const SqlTileSource&) = delete;
  SqlTileSource& operator=(const SqlTileSource&) = delete;
  std::unique_ptr<GraphView> open(GraphIdentity, PageReadLimits,
                                const ExecutionControl&);
 private:
  struct Impl;
  std::shared_ptr<Impl> impl_;
};
}  // namespace isochrone::paged
