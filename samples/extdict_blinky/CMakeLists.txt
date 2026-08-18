# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
# SPDX-License-Identifier: MIT OR Apache-2.0

cmake_minimum_required(VERSION 3.28.0)

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(extdict_blinky)

target_sources(app PRIVATE src/main.c)
