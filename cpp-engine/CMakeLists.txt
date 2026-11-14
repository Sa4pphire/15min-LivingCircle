cmake_minimum_required(VERSION 3.20)

project(isochrone_engine VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
if(MSVC)
  # Preserve encoding/exception settings for optional local test targets too.
  add_compile_options(/utf-8 /EHsc)
endif()

# Apply language and warning policy per target, including optional entry points.
function(isochrone_target_defaults target)
  target_compile_features(${target} PUBLIC cxx_std_20)
  set_target_properties(${target} PROPERTIES CXX_EXTENSIONS OFF)
  if(MSVC)
    target_compile_options(${target} PRIVATE /W4 /permissive-)
  else()
    target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
  endif()
endfunction()

add_library(isochrone_geometry
  src/grid.cpp
  src/idw.cpp
  src/marching_squares.cpp
  src/road_enclosure.cpp
  src/ring_builder.cpp
  src/simplify.cpp
)
target_include_directories(isochrone_geometry PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include)
isochrone_target_defaults(isochrone_geometry)

# The computation library has no JSON, filesystem, gRPC or Protobuf dependency.
add_library(isochrone_core
  src/engine.cpp
  src/route.cpp
  src/road_graph.cpp
  src/graph_snapshot.cpp
  src/path_geometry.cpp
  src/origin_snap.cpp
  src/input_validation.cpp
  src/graph_builder.cpp
  src/shortest_path.cpp
  src/facility_analysis.cpp
  src/reachability.cpp
  src/display_geometry.cpp
  src/coverage_analysis.cpp
  src/paged_engine.cpp
)
target_link_libraries(isochrone_core PUBLIC isochrone_geometry)
isochrone_target_defaults(isochrone_core)

# Link this adapter when using json_io.hpp. It carries the computation library
# transitively; pure C++ callers can link isochrone_core on its own.
add_library(isochrone_json src/json_io.cpp src/json_parser.cpp)
target_link_libraries(isochrone_json PUBLIC isochrone_core)
isochrone_target_defaults(isochrone_json)

add_executable(isochrone_engine src/main.cpp)
target_link_libraries(isochrone_engine PRIVATE isochrone_json)
isochrone_target_defaults(isochrone_engine)
target_compile_definitions(isochrone_engine PRIVATE
  ISOCHRONE_SYNTHETIC_NETWORK_PATH="${CMAKE_CURRENT_SOURCE_DIR}/../data/networks/synthetic-preview.json"
)

option(BUILD_GRAPH_SNAPSHOT_LOADER "Build the optional file/SHA-256 snapshot loader" OFF)
if(BUILD_GRAPH_SNAPSHOT_LOADER)
  # Explicit opt-in: the core, JSON adapter and default CLI do not acquire a
  # crypto dependency. No dependency is fetched or installed automatically.
  find_package(OpenSSL 3.0 REQUIRED COMPONENTS Crypto)
  add_library(isochrone_snapshot_io src/graph_snapshot_loader.cpp)
  target_link_libraries(isochrone_snapshot_io
      PUBLIC isochrone_json PRIVATE OpenSSL::Crypto)
  isochrone_target_defaults(isochrone_snapshot_io)
endif()

option(BUILD_SQL_ROUTING "Build the bounded SQL routing page source" OFF)
if(BUILD_SQL_ROUTING)
  include(cmake/SqlRouting.cmake)
endif()

option(BUILD_RPC_SERVER "Build the optional Linux gRPC server and client" OFF)
if(BUILD_RPC_SERVER)
  include(cmake/EngineRpc.cmake)
endif()

option(BUILD_TESTING "Build local engine tests when present" OFF)
include(CTest)
if(BUILD_TESTING AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/tests/CMakeLists.txt")
  add_subdirectory(tests)
elseif(BUILD_TESTING)
  message(STATUS "Local tests are absent; building the engine only.")
endif()
