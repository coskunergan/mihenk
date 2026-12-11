#include "kv.h"
#include "flash_sim.h"
#include <stdio.h>
#include <string.h>
#define CHK(k) do { if (!(k)) { printf("TEMEL TEST KALDI: satir %d: %s\n", __LINE__, #k); return 1; } } while (0)
int main(void) {
    char b[64];
    sim_reset(1);
    CHK(kv_init() == KV_OK);
    CHK(kv_get(1, b, sizeof b) == KV_ENOENT);
    CHK(kv_set(1, "merhaba", 7) == KV_OK);
    CHK(kv_get(1, b, sizeof b) == 7 && !memcmp(b, "merhaba", 7));
    CHK(kv_init() == KV_OK);
    CHK(kv_get(1, b, sizeof b) == 7 && !memcmp(b, "merhaba", 7));
    CHK(kv_begin() == KV_OK && kv_set(2, "x", 1) == KV_OK && kv_del(1) == KV_OK && kv_commit() == KV_OK);
    CHK(kv_get(1, b, sizeof b) == KV_ENOENT && kv_get(2, b, sizeof b) == 1);
    if (setjmp(sim_jmp) == 0) { sim_cut_after(2); kv_set(2, "yeni", 4); }
    sim_cut_after(0);
    CHK(kv_init() == KV_OK);
    int n = kv_get(2, b, sizeof b);
    CHK((n == 1 && b[0] == 'x') || (n == 4 && !memcmp(b, "yeni", 4)));
    CHK(sim_violations == 0);
    puts("TEMEL TESTLER GECTI");
    return 0;
}
