/* Stage markers for cachegrind, called from harness.py via ctypes.
 * Build: cc -O2 -shared -fPIC -o vgmark.so vgmark.c   (needs valgrind >= 3.22 headers: apt install valgrind)
 * Run under `valgrind --tool=cachegrind --instr-at-start=no`: only code between start and stop is
 * instrumented and counted. Outside valgrind these client requests are no-ops. */
#include <valgrind/cachegrind.h>

void bench_start(void) { CACHEGRIND_START_INSTRUMENTATION; }
void bench_stop(void) { CACHEGRIND_STOP_INSTRUMENTATION; }
