# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
# SPDX-License-Identifier: MIT OR Apache-2.0

cmake_minimum_required(VERSION 3.28.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(extdict_core_test)

target_sources(app PRIVATE src/main.c)

# The image builder reuses the module's packed image structs and the
# FNV-1a-64 helper, so the private source directory is on the include path.
target_include_directories(app PRIVATE ${CMAKE_CURRENT_LIST_DIR}/../../src)
