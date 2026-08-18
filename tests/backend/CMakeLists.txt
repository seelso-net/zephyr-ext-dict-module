# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
# SPDX-License-Identifier: MIT OR Apache-2.0

cmake_minimum_required(VERSION 3.28.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(extdict_backend_test)

target_sources(app PRIVATE src/main.c)

# log_panic() is a one-way switch: once the log core is in panic mode every
# later test would run in it. The panic tests therefore get their own binary,
# selected here. It is a cache variable, so switching needs a fresh build
# directory (west build -p always).
set(EXTDICT_BACKEND_PANIC OFF CACHE BOOL "build the panic-mode tests instead")
if(EXTDICT_BACKEND_PANIC)
  target_compile_definitions(app PRIVATE EXTDICT_BACKEND_PANIC=1)
endif()

# The dictionary image built by the test reuses the module's packed image
# structs and its FNV-1a-64 helper, so the private source directory is on the
# include path (same arrangement as tests/core).
target_include_directories(app PRIVATE ${CMAKE_CURRENT_LIST_DIR}/../../src)
