<!--
Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
SPDX-License-Identifier: MIT OR Apache-2.0
-->

# Running the extdict tests

**Nothing in this directory needs hardware.** The device-side suites run on
`native_sim`, the sample scenarios are build-only, and the host-tool suites are
plain pytest. The nRF5340 DK runs that back the numbers in `doc/design.md` are
manual validation, documented in [`doc/flashing.md`](../doc/flashing.md), and
are deliberately not part of any automated run — a suite here that needed a
board would be a suite nobody runs.

## Layout

| Path | Kind | Runner | Under test |
|---|---|---|---|
| [`core/`](core/) | ztest, `native_sim` | twister or `zephyr.exe` | `src/log_extdict_core.c` — image validation, address→string lookup, cache, stats |
| [`tooling/`](tooling/) | pytest, host | pytest | `scripts/extdictgen.py`, `scripts/extdict_load.py` |
| [`../samples/extdict_blinky`](../samples/extdict_blinky) | build-only, `nrf5340dk` | twister | the real string-strip path: linker elision, post-build image generation, hex merge |

Twister discovers a suite by its `testcase.yaml`, and pytest discovers one by
its filename, so a directory added under `tests/` is picked up by the commands
below with no change here.

The sample lives outside `tests/`, but it is the only automated coverage of
what happens on a target where `CONFIG_LOG_FMT_SECTION_STRIP` actually applies
(`LINKER_DEVNULL_SUPPORT` is `default y if CPU_CORTEX_M || (RISCV && !64BIT)` —
`native_sim` is neither, so there the module runs in passthrough mode). Run it
together with the tests, not instead of them.

## Prerequisites

- A west workspace with Zephyr (this module is developed against
  `v4.4.0-12086-g86dd2f3b0295`) and the Zephyr SDK. The commands below assume
  the workspace top directory as the working directory and the module checked
  out at `extdict/` inside it.
- For the host-tool suites: Python (Zephyr's own 3.10 minimum applies, 3.12
  is what this was verified on) with `pytest`, plus the dependencies of the
  scripts themselves — `pyelftools` and `intelhex` (`extdictgen.py`),
  `pyserial` (`extdict_load.py`).

The module does not have to live in the workspace: every twister command below
also works with an absolute path to a checkout somewhere else entirely, which
is exactly what CI does.

## Everything, in two commands

```sh
# 1. device-side suites + the Cortex-M sample builds
west twister -p native_sim -p nrf5340dk/nrf5340/cpuapp \
	-T extdict -x=EXTRA_ZEPHYR_MODULES=$PWD/extdict

# 2. host tooling
cd extdict && python3 -m pytest tests/tooling -v
```

Recorded output of the first command (Zephyr v4.4.99, west 1.5.0, SDK 1.0.1;
the counts are a snapshot, the shape is the point):

```
INFO    - 29 test scenarios (58 configurations) selected, 29 configurations filtered (29 by static filter, 0 at runtime).
INFO    - 27 of 29 executed test configurations passed (93.10%), 2 built (not run), 0 failed, 0 errored, with no warnings in 52.78 seconds.
INFO    - 190 of 190 executed test cases passed (100.00%) on 1 out of total 1694 platforms (0.06%).
```

Read that as: 27 runnable configurations (the `native_sim` scenarios, 190 test
cases between them), two build-only configurations (the sample scenarios on
`nrf5340dk/nrf5340/cpuapp`), and 29 configurations filtered out because each
scenario allows only one of the two platforms — twister pairs every scenario
with every `-p`, and the `platform_allow` in each `testcase.yaml`/`sample.yaml`
discards the half that does not apply. `0 failed, 0 errored` is the line that
matters; the exit status is 0.

Twister's percentages are counted over *runnable* configurations, so a
build-only run looks alarming and is not: the sample builds on their own report

```
INFO    - 2 test scenarios (2 configurations) selected, 0 configurations filtered (0 by static filter, 0 at runtime).
INFO    - 0 of 2 executed test configurations passed (0.00%), 2 built (not run), 0 failed, 0 errored, with no warnings in 17.50 seconds.
```

and exit 0. Read `failed`, `errored` and `$?`, never the percentage.

## The C suites via twister

```sh
west twister -p native_sim -T extdict/tests -x=EXTRA_ZEPHYR_MODULES=$PWD/extdict
```

Same run as above minus the sample builds, so nothing is `built (not run)` and
every configuration is a real execution.

Notes on the spelling, since both halves of that flag have a trap:

- `-x=NAME=VALUE` (or `-x NAME=VALUE`) is twister's `--extra-args`; it forwards
  the setting to CMake as `-DNAME=VALUE` for every build in the run.
- The CMake variable is `EXTRA_ZEPHYR_MODULES`. `ZEPHYR_EXTRA_MODULES` is the
  legacy alias and is merged into the same list
  (`zephyr/cmake/modules/zephyr_module.cmake`), so both work; prefer the
  documented one. Anything else is not an error CMake reports: a misspelled
  variable is merely "not used by the project", the module is left out, and
  the run dies later with a pile of `attempt to assign the value 'y' to the
  undefined symbol LOG_EXTDICT` warnings and
  `CMake build failure - undefined symbol LOG_EXTDICT_CACHE_SLOT_SIZE`. If you
  ever see that, the module path is what is wrong, not the test.
- The value must be an absolute path (`$PWD/extdict`, not `extdict`). A
  relative one is resolved against `ZEPHYR_BASE`, because that is the working
  directory Zephyr runs its module scan in — `-x=EXTRA_ZEPHYR_MODULES=extdict`
  fails with `extdict, given in ZEPHYR_EXTRA_MODULES, is not a valid zephyr
  module` (the message names the legacy variable whichever spelling you used).

Useful variations:

```sh
# only the extdict test roots, reports in a directory of your choosing
west twister -p native_sim -T extdict/tests --outdir /tmp/twister-extdict \
	-x=EXTRA_ZEPHYR_MODULES=$PWD/extdict

# show the build/run log inline instead of pointing at a file
west twister -p native_sim -T extdict/tests --inline-logs \
	-x=EXTRA_ZEPHYR_MODULES=$PWD/extdict

# the module checked out outside the workspace (the CI layout)
west twister -p native_sim -T /path/to/extdict/tests \
	-x=EXTRA_ZEPHYR_MODULES=/path/to/extdict
```

By default twister drops its reports and build trees in `twister-out/` in the
current directory and renames a previous one to `twister-out.1`. The JUnit XML
lands in `twister-out/twister.xml`, the machine-readable summary in
`twister-out/twister.json`.

## One suite, without twister

Faster to iterate on, and it gives you the raw ztest output:

```sh
west build -p always -b native_sim -d build/extdict_core extdict/tests/core \
	-- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict
./build/extdict_core/zephyr/zephyr.exe
```

```
SUITE PASS - 100.00% [extdict_core]: pass = 13, fail = 0, skip = 0, total = 13 duration = 0.000 seconds
 - PASS - [extdict_core.test_addr_in_dict] duration = 0.000 seconds
 ...
PROJECT EXECUTION SUCCESSFUL
```

`core/` builds more than one binary. `log_extdict_init()` latches its verdict
on the first call and `log_extdict_panic()` is a one-way switch, so a scenario
that needs a different image or a different init outcome needs its own
executable; each selects itself through the `EXTDICT_SUITE` / `EXTDICT_CASE`
cache variables in [`core/CMakeLists.txt`](core/CMakeLists.txt), and the full
list lives in [`core/testcase.yaml`](core/testcase.yaml).

Twister passes all of that per scenario on its own. A manual build has to
repeat it — **including the scenario's `extra_conf_files`**, which is easy to
forget and fails at link time, not at configure time
(`undefined reference to 'log_extdict_set_io'` means `custom_io.conf` was
missing). Cache variables also mean a fresh `-p always` build directory:

```sh
west build -p always -b native_sim -d build/extdict_io extdict/tests/core \
	-- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict \
	   -DEXTDICT_SUITE=io -DEXTRA_CONF_FILE=custom_io.conf
./build/extdict_io/zephyr/zephyr.exe
```

```
SUITE PASS - 100.00% [extdict_io]: pass = 10, fail = 0, skip = 0, total = 10 duration = 0.000 seconds
PROJECT EXECUTION SUCCESSFUL
```

`zephyr.exe` takes the usual native_sim arguments; `--help` lists them. The
flash simulator writes its backing store to `flash.bin` in the current
directory — that file is a build byproduct, it is in `.gitignore`, and deleting
it between runs is safe (each suite writes the image it needs during setup).

To build a single sample scenario the same way:

```sh
west build -p always -b nrf5340dk/nrf5340/cpuapp -d build/extdict_blinky \
	extdict/samples/extdict_blinky -- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict
```

That one is worth running by hand at least once: the post-build step prints
what it packed, and `build/extdict_blinky/zephyr/log_dict.json` is the manifest
described in [`doc/tooling.md`](../doc/tooling.md).

```
Generating extdict dictionary image
extdictgen: log_strings: 14464 B payload, 14720 B image (incl. 0 B 0xff pad to a 4 B multiple), 1 region(s), build_id 0x896ea87f89bd7856 'v4.4.0-12086-g86dd2f3b0295'
```

## The host-tool suites

```sh
cd extdict
python3 -m pytest tests/tooling        # -v adds one line per test
```

```
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.1.1, pluggy-1.6.0
rootdir: /workdir/extdict/tests/tooling
configfile: pytest.ini
collected 282 items
...
=========================== short test summary info ============================
XFAIL tests/tooling/test_extdict_load.py::test_resolve_chunk_from_the_builds_ring_size[config6-32] - DEFECT: ...
XFAIL tests/tooling/test_extdict_load.py::test_the_repad_retry_is_bounded - DEFECT: ...
XFAIL tests/tooling/test_extdictgen.py::TestAddressBoundary::test_generator_accepts_a_region_ending_exactly_at_4_gib - DEFECT: ...
================== 279 passed, 3 xfailed in 79.40s (0:01:19) ===================
```

Two things to look at in that output. `configfile: pytest.ini` in the header
means the configuration was found (see below). The `XFAIL` lines are known
defects in the host tools, each carrying its analysis as the xfail reason —
they are printed on every run because `pytest.ini` sets `-ra`, precisely so a
documented defect cannot quietly become invisible. An `XPASS` there means
somebody fixed one and the marker should go.

These suites need no Zephyr, no west and no toolchain. They do need the
dependencies of the scripts they test:

```sh
python3 -m pip install pytest pyelftools intelhex pyserial
```

**Name the path.** `tests/tooling/pytest.ini` is the configuration, and pytest
finds a config file by walking up from its arguments — so it is picked up only
when the arguments are inside `tests/tooling`:

| invocation | rootdir | configfile |
|---|---|---|
| `python3 -m pytest tests/tooling` (from the repo root) | `tests/tooling` | `pytest.ini` |
| `cd tests/tooling && python3 -m pytest` | `tests/tooling` | `pytest.ini` |
| `python3 -m pytest` (from the repo root) | repo root | none |

The third form currently passes too — every suite repeats the `sys.path` entry
for `scripts/` itself, defensively — but it runs without this module's
settings: no `-ra` summary, and no `norecursedirs` guard against collecting out
of a stray build directory. Use one of the first two.

The configuration sits next to the tests rather than in the repository root on
purpose: this module gets dropped into somebody else's application tree, where
a root-level `pytest.ini` of ours would shadow theirs.

Single file or single test, the usual pytest selectors work:

```sh
python3 -m pytest tests/tooling/test_extdictgen.py -v
python3 -m pytest tests/tooling -k crc -v
```

## What needs hardware

Nothing. The rule for this directory is that every suite runs on a workstation
with no board attached — the serial provisioning loader is exercised against a
stub port, not a real one.

Two things can therefore only be checked on a DK, and both are manual:

1. **Output parity** — that the extdict backend renders byte-identical lines to
   the stock text backend. The evidence is checked in:
   `samples/extdict_blinky/sample_output.log` versus
   `reference_text_backend.log` (88/88 lines).
2. **Provisioning over the console** — `scripts/extdict_load.py` against a real
   `flash load`, including the throughput constraints described in
   `doc/flashing.md`.

See [`doc/flashing.md`](../doc/flashing.md) for how those runs are done.

## CI

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs exactly the
commands above on every push and pull request: a `tooling` job (plain Ubuntu
runner, pytest) and a `twister` job (the official
`ghcr.io/zephyrproject-rtos/ci` container, which ships the SDK, with the
workspace built by `west init` + `west update` and the module passed in with
`EXTRA_ZEPHYR_MODULES`). No self-hosted runner and no board are involved.
