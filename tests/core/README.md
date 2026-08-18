# extdict core tests

Unit tests for `src/log_extdict_core.c`: a synthetic v1 dictionary image is
written to the `log_dict_partition` of the native_sim flash simulator and the
public API is exercised against it.

```
west build -p always -b native_sim -d build/extdict_core extdict/tests/core \
	-- -DZEPHYR_EXTRA_MODULES=$PWD/extdict && ./build/extdict_core/zephyr/zephyr.exe
west twister -p native_sim -T extdict/tests/core -x=ZEPHYR_EXTRA_MODULES=$PWD/extdict
```
