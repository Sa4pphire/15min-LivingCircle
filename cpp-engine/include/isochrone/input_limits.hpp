#pragma once

#include <cstddef>

namespace isochrone::input_limits {

// Limits for one assembled engine-v2 input, including a local graph selected
// from a chunked region. The region's total stored size is a separate concern.
// These constrain input bytes/source records, not the expanded computation
// graph, JSON DOM, concurrent requests or resident process memory.
inline constexpr std::size_t kMaxJsonBytes = 20'000'000;
inline constexpr std::size_t kMaxGraphNodes = 30'000;
inline constexpr std::size_t kMaxGraphEdges = 50'000;

}  // namespace isochrone::input_limits
