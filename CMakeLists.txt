# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
# SPDX-License-Identifier: MIT OR Apache-2.0

if(CONFIG_LOG_EXTDICT)

# --- Preflight: is the string strip actually on? -------------------------
# LOG_EXTDICT only *implies* LOG_FMT_SECTION_STRIP, so any unmet dependency
# turns the strip off silently: the build succeeds, the dictionary image is
# generated and provisioned, the console output is identical - and every
# format string is still sitting in the firmware image. Kconfig says
# LOG_FMT_SECTION_STRIP depends on LOG_DICTIONARY_DB && LOG_FMT_SECTION &&
# LINKER_DEVNULL_SUPPORT && !LOG_ALWAYS_RUNTIME && !LOG_OUTPUT
# (zephyr/subsys/logging/Kconfig.misc:60-66). LOG_EXTDICT selects the first
# two itself, so what is left is the three below. Warn, never fail: reading
# the strings out of memory is a supported mode, it is just not the one most
# people came here for.
if(NOT CONFIG_LOG_FMT_SECTION_STRIP)
  set(extdict_strip_reason "")

  if(NOT CONFIG_LINKER_DEVNULL_SUPPORT)
    string(APPEND extdict_strip_reason
      "\n"
      "  CAUSE: this target has no CONFIG_LINKER_DEVNULL_SUPPORT.\n"
      "    Zephyr only offers it on Cortex-M and 32-bit RISC-V\n"
      "    (zephyr/Kconfig.zephyr:341-343). Nothing is wrong and nothing\n"
      "    needs fixing: extdict degrades to passthrough and reads the\n"
      "    format strings straight out of memory. The console output is\n"
      "    unchanged; you just do not get the flash savings here.\n")
  endif()

  if(CONFIG_LOG_OUTPUT)
    # Any LOG_BACKEND_<X>_OUTPUT_TEXT selects LOG_OUTPUT via
    # zephyr/subsys/logging/Kconfig.template.log_format_config, so find them
    # by shape rather than keeping a list of in-tree backends up to date.
    set(extdict_log_output_from "")
    get_cmake_property(extdict_cmake_vars VARIABLES)
    foreach(extdict_var IN LISTS extdict_cmake_vars)
      # string(REGEX MATCH) rather than if(... MATCHES ...): the latter would
      # dereference the quoted argument under CMP0054 OLD and match against
      # the value instead of the symbol name.
      string(REGEX MATCH "^CONFIG_LOG_BACKEND_[A-Z0-9_]+_OUTPUT_TEXT$"
             extdict_var_match "${extdict_var}")
      if(extdict_var_match AND ${extdict_var})
        list(APPEND extdict_log_output_from "${extdict_var}=y")
      endif()
    endforeach()
    # Selectors that are not backend format choices.
    foreach(extdict_sym SHELL_LOG_BACKEND LOG_BACKEND_WS LOG_MIPI_SYST_ENABLE
                        BT_MONITOR DEBUG_NRF_ETR_DECODE)
      if(CONFIG_${extdict_sym})
        list(APPEND extdict_log_output_from "CONFIG_${extdict_sym}=y")
      endif()
    endforeach()
    list(JOIN extdict_log_output_from "\n           " extdict_log_output_list)
    if(NOT extdict_log_output_list)
      set(extdict_log_output_list
          "<none of the usual suspects - grep Kconfig for 'select LOG_OUTPUT'>")
    endif()

    string(APPEND extdict_strip_reason
      "\n"
      "  CAUSE: something in this build set CONFIG_LOG_OUTPUT=y.\n"
      "    This one is a real problem - it is the case that silently\n"
      "    wastes the entire point of the module. The strings stay in the\n"
      "    image AND you pay for a dictionary partition on top.\n"
      "    Selected by:\n"
      "           ${extdict_log_output_list}\n"
      "    Usual culprits: CONFIG_LOG_BACKEND_UART, CONFIG_LOG_BACKEND_RTT\n"
      "    and CONFIG_SHELL_LOG_BACKEND - the last is 'default y if LOG',\n"
      "    so merely enabling CONFIG_SHELL is enough to trip it\n"
      "    (zephyr/subsys/shell/Kconfig:288-293). Set the offender to n;\n"
      "    CONFIG_LOG_EXTDICT_BACKEND prints the same text without\n"
      "    LOG_OUTPUT.\n")
  endif()

  if(CONFIG_LOG_ALWAYS_RUNTIME)
    string(APPEND extdict_strip_reason
      "\n"
      "  CAUSE: CONFIG_LOG_ALWAYS_RUNTIME=y, which LOG_FMT_SECTION_STRIP\n"
      "    also excludes. Runtime-packaged messages keep their format\n"
      "    string pointers alive in the image.\n")
  endif()

  if(NOT extdict_strip_reason)
    string(APPEND extdict_strip_reason
      "\n"
      "  CAUSE: unknown. Check every 'depends on' of LOG_FMT_SECTION_STRIP\n"
      "    in zephyr/subsys/logging/Kconfig.misc against build/zephyr/.config.\n")
  endif()

  message(WARNING
    "\n"
    "================================================================\n"
    " extdict: CONFIG_LOG_EXTDICT=y but CONFIG_LOG_FMT_SECTION_STRIP\n"
    " is NOT set. Log format strings are still in the firmware image.\n"
    "================================================================\n"
    "${extdict_strip_reason}"
    "\n"
    "  To tell the two apart, look at build/zephyr/.config:\n"
    "    grep -E 'LINKER_DEVNULL_SUPPORT|LOG_OUTPUT' build/zephyr/.config\n"
    "  'CONFIG_LINKER_DEVNULL_SUPPORT is not set' means the platform\n"
    "  cannot strip and passthrough is the expected, supported result.\n"
    "  'CONFIG_LOG_OUTPUT=y' means a backend dragged it in and you should\n"
    "  turn that backend off.\n"
    "\n"
    "  Either way the build continues and the module works: lookups fall\n"
    "  back to reading the strings from memory.\n"
    "================================================================\n")
endif()

zephyr_library_named(log_extdict)
zephyr_include_directories(include)
zephyr_library_sources(src/log_extdict_core.c)
zephyr_library_sources_ifdef(CONFIG_LOG_EXTDICT_BACKEND src/log_backend_extdict.c)

if(CONFIG_LOG_EXTDICT_GEN)
  set(EXTDICT_BIN ${PROJECT_BINARY_DIR}/log_dict.bin)
  # --allow-empty: on targets without LOG_FMT_SECTION_STRIP support the
  # linker folds log_strings into rodata and no such output section exists;
  # the build then ships a valid empty image and the device reads strings
  # directly from memory.
  # log_dict.json describes the image and where it belongs, so a third-party
  # production programmer never has to parse the devicetree or the .config.
  set(EXTDICT_MANIFEST ${PROJECT_BINARY_DIR}/log_dict.json)
  set(extdict_gen_args
      ${PROJECT_BINARY_DIR}/${KERNEL_ELF_NAME}
      --out-bin ${EXTDICT_BIN}
      --out-manifest ${EXTDICT_MANIFEST}
      --build-header ${PROJECT_BINARY_DIR}/include/generated/zephyr/version.h
      --allow-empty
  )
  set(extdict_byproducts ${EXTDICT_BIN} ${EXTDICT_MANIFEST})

  # Partition geometry goes into the manifest for every flash-map build,
  # memory-mapped or not: a programmer always needs offset and size.
  if(CONFIG_LOG_EXTDICT_IO_FLASH_MAP)
    dt_nodelabel(extdict_part_path NODELABEL "log_dict_partition")
    if(DEFINED extdict_part_path)
      dt_reg_addr(extdict_part_off PATH ${extdict_part_path})
      dt_reg_size(extdict_part_size PATH ${extdict_part_path})
      list(APPEND extdict_gen_args
           --partition-offset ${extdict_part_off}
           --max-size ${extdict_part_size})

      # Name of the flash device holding the partition, for tools that address
      # it by name (the shell's 'flash load', a custom programmer). The
      # partition sits under a 'partitions' node under the device, so the
      # device path is the grandparent; its last path element is the name
      # Zephyr registers the device under.
      string(REGEX REPLACE "/[^/]+/[^/]+$" "" extdict_flash_path "${extdict_part_path}")
      string(REGEX REPLACE "^.*/" "" extdict_flash_name "${extdict_flash_path}")
      if(extdict_flash_name)
        list(APPEND extdict_gen_args --partition-device ${extdict_flash_name})
      endif()
    endif()
  endif()

  if(CONFIG_LOG_EXTDICT_GEN_HEX)
    if(NOT DEFINED extdict_part_path)
      message(FATAL_ERROR "LOG_EXTDICT_GEN_HEX: no 'log_dict_partition' "
                          "fixed partition in the devicetree")
    endif()
    math(EXPR EXTDICT_HEX_ADDR
         "${CONFIG_LOG_EXTDICT_XIP_BASE} + ${extdict_part_off}"
         OUTPUT_FORMAT HEXADECIMAL)
    set(EXTDICT_HEX ${PROJECT_BINARY_DIR}/log_dict.hex)
    list(APPEND extdict_gen_args --out-hex ${EXTDICT_HEX} --hex-addr ${EXTDICT_HEX_ADDR})
    list(APPEND extdict_byproducts ${EXTDICT_HEX})

    if(CONFIG_LOG_EXTDICT_GEN_MERGED_HEX)
      set(EXTDICT_MERGED_HEX ${PROJECT_BINARY_DIR}/extdict_merged.hex)
      list(APPEND extdict_gen_args
           --merge-hex ${PROJECT_BINARY_DIR}/${KERNEL_HEX_NAME}
           --out-merged-hex ${EXTDICT_MERGED_HEX})
      list(APPEND extdict_byproducts ${EXTDICT_MERGED_HEX})
    endif()
  endif()

  set_property(GLOBAL APPEND PROPERTY extra_post_build_commands
    COMMAND ${CMAKE_COMMAND} -E echo "Generating extdict dictionary image"
    COMMAND ${PYTHON_EXECUTABLE} ${CMAKE_CURRENT_LIST_DIR}/scripts/extdictgen.py
            ${extdict_gen_args}
  )
  set_property(GLOBAL APPEND PROPERTY extra_post_build_byproducts
    ${extdict_byproducts}
  )
endif()

endif()
