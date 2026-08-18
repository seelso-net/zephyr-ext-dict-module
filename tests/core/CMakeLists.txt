# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
# SPDX-License-Identifier: MIT OR Apache-2.0

cmake_minimum_required(VERSION 3.28.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(extdict_core_test)

# log_extdict_init() latches NO_DICT/READY/MISMATCH on the first call, so a
# single binary can only ever observe one verdict. Every scenario in
# testcase.yaml therefore selects the suite it needs, and the image cases
# additionally select which corruption they apply. Changing either needs a
# fresh build directory (west build -p always), as they are cache variables.
set(EXTDICT_SUITE "core" CACHE STRING "test suite to build: see testcase.yaml")
set(EXTDICT_CASE "" CACHE STRING "image corruption for EXTDICT_SUITE=image")

if(EXTDICT_SUITE STREQUAL "core")
  target_sources(app PRIVATE src/main.c)
else()
  if(NOT EXISTS ${CMAKE_CURRENT_LIST_DIR}/src/test_${EXTDICT_SUITE}.c)
    message(FATAL_ERROR "unknown EXTDICT_SUITE '${EXTDICT_SUITE}'")
  endif()

  target_sources(app PRIVATE src/extdict_image.c src/test_${EXTDICT_SUITE}.c)

  if(EXTDICT_SUITE STREQUAL "image")
    if(EXTDICT_CASE STREQUAL "")
      message(FATAL_ERROR "EXTDICT_SUITE=image needs -DEXTDICT_CASE=<NAME>")
    endif()
    # src/test_image.c turns the name into one of its EXTDICT_CASE_* values.
    target_compile_definitions(app PRIVATE EXTDICT_CASE=EXTDICT_CASE_${EXTDICT_CASE})
  endif()
endif()

# The image builders reuse the module's packed image structs and the
# FNV-1a-64 helper, so the private source directory is on the include path.
target_include_directories(app PRIVATE ${CMAKE_CURRENT_LIST_DIR}/../../src)
