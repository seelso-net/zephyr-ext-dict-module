# extdict core tests

Unit tests for `src/log_extdict_core.c`. The suite is split across several
twister scenarios because the core deliberately latches its verdict:
`log_extdict_init()` treats `NO_DICT`, `READY` and `MISMATCH` as final - a bad
image does not heal and a good one is not re-read - so a single test binary
can only ever observe one of them. `log_extdict_panic()` is a one-way switch
with the same problem. Every scenario that needs its own verdict therefore
gets its own binary; `testcase.yaml` is the list.

```
west build -p always -b native_sim -d build/extdict_core extdict/tests/core \
	-- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict && ./build/extdict_core/zephyr/zephyr.exe
west twister -p native_sim -T extdict/tests/core -x=EXTRA_ZEPHYR_MODULES=$PWD/extdict
```

A single scenario can be built by hand with the same cmake variables twister
passes; `EXTDICT_SUITE` and `EXTDICT_CASE` are cache variables, so switching
between scenarios needs `-p always`:

```
west build -p always -b native_sim -d build/extdict_bad_crc extdict/tests/core -- \
	-DEXTRA_ZEPHYR_MODULES=$PWD/extdict -DEXTRA_CONF_FILE=custom_io.conf \
	-DEXTDICT_SUITE=image -DEXTDICT_CASE=BAD_CRC
```

## Layout

| File | Scenario | Storage |
|---|---|---|
| `src/main.c` | `core` - the happy path on a valid image | flash map, `prj.conf` |
| `src/test_image.c` | one per `EXTDICT_CASE`: what the core makes of a given image | custom reader |
| `src/test_io.c` | `custom_io` - storage failures, reader registration, recovery | custom reader |
| `src/test_panic.c` | `panic`, `panic_fetch` - lookups after `log_extdict_panic()` | custom reader |
| `src/test_panic_uninit.c` | `panic_uninit` - panic before the first init | custom reader |
| `src/extdict_image.{c,h}` | the reference image and the reader everything above shares | - |

`src/main.c` reads the image out of the `log_dict_partition` of the native_sim
flash simulator, which is the real integration. Everything else uses
`CONFIG_LOG_EXTDICT_IO_CUSTOM` (`custom_io.conf`): only a test-owned reader can
express "the image is 32 bytes long", "every read fails", "the read fails
halfway through the CRC pass" and "this reader must not be called at all", and
only a custom reader can be re-registered after an `IO_ERROR` latch.

## What the negative scenarios assert

Every image scenario checks the same contract against its own image: the
resulting state, the sign or value of the `log_extdict_init()` return, that
the verdict survives a second `log_extdict_init()`, that the reader was never
asked for bytes outside the image it declared, what `log_extdict_build_id()`
and `log_extdict_build_str()` report, and - the part that matters most - that
lookups degrade instead of faulting:

- while the dictionary is served, a lookup must return the string from
  *storage*;
- once the image has been rejected there is no region table left, so the same
  address is an ordinary readable one again and the lookup must fall back to
  reading it directly;
- when the dictionary covers the address but must not be trusted (`MISMATCH`
  with `CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH`, or panic mode without
  `CONFIG_LOG_EXTDICT_PANIC_FETCH`), the lookup must return `-EAGAIN` and count
  a placeholder rather than dereference the address.

Both halves of that are checked at the *same* address, which is why the region
base is the address of a real RAM array (`extdict_test_mirror`) holding
different text from the storage copy. On a target with
`CONFIG_LOG_FMT_SECTION_STRIP` those bytes would not exist in the firmware
image at all and dereferencing them faults; native_sim has no
`LINKER_DEVNULL_SUPPORT`, so the module runs in its passthrough mode and the
fallback can be observed instead of guessed. That is also why these scenarios
are native_sim only.

The image cases are written so that exactly one rule objects to each image:
where a corruption would otherwise also break `payload_len` or the CRC, the
case fixes those up, so a scenario that keeps passing after its rule is
removed from the core would be a genuine gap rather than a second check
covering for the first.
