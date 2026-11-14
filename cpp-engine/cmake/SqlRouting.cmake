# Opt-in only: the portable computation core has no SQL/crypto dependency.
if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
  message(FATAL_ERROR "BUILD_SQL_ROUTING currently supports Linux only.")
endif()
find_package(PkgConfig REQUIRED)
pkg_check_modules(MARIADB REQUIRED IMPORTED_TARGET libmariadb)
find_package(OpenSSL 3.0 REQUIRED COMPONENTS Crypto)
find_package(Threads REQUIRED)
add_library(isochrone_sql_routing src/sql_tile_source.cpp)
target_link_libraries(isochrone_sql_routing
    PUBLIC isochrone_json PRIVATE PkgConfig::MARIADB OpenSSL::Crypto Threads::Threads)
isochrone_target_defaults(isochrone_sql_routing)
