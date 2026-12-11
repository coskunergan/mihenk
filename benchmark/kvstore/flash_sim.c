/* Flash benzetimi: elektrik kesintisinde sözcük yarım programlanır, sektör yarım silinir — DEĞİŞTİRME */
#include "flash_sim.h"
#include <string.h>
uint8_t sim_mem[FLASH_SIZE]; uint32_t sim_writes, sim_erases, sim_erase_cnt[FLASH_SECTORS], sim_violations; jmp_buf sim_jmp;
static long cut; static uint32_t rng = 1;
static uint32_t rnd(void) { rng ^= rng << 13; rng ^= rng >> 17; rng ^= rng << 5; return rng; }
void sim_reset(uint32_t seed) { memset(sim_mem, 0xFF, sizeof sim_mem); sim_writes = sim_erases = sim_violations = 0; memset(sim_erase_cnt, 0, sizeof sim_erase_cnt); cut = 0; rng = seed ? seed : 1; }
void sim_cut_after(long n) { cut = n; }
static int kesildi(void) { if (cut <= 0) return 0; return --cut == 0; }
void flash_read(uint32_t a, void *b, size_t n) { if (a > FLASH_SIZE || n > FLASH_SIZE - a) { sim_violations++; memset(b, 0, n); return; } memcpy(b, sim_mem + a, n); }
int flash_write(uint32_t a, uint32_t w) {
    uint32_t o;
    if ((a & 3) || a >= FLASH_SIZE) { sim_violations++; return -1; }
    memcpy(&o, sim_mem + a, 4);
    if (o != 0xFFFFFFFFu) { sim_violations++; return -1; }
    sim_writes++;
    if (kesildi()) { w |= rnd(); memcpy(sim_mem + a, &w, 4); longjmp(sim_jmp, 1); }   /* bitlerin bir kısmı programlanmadı */
    memcpy(sim_mem + a, &w, 4); return 0;
}
int flash_erase(int s) {
    if (s < 0 || s >= FLASH_SECTORS) { sim_violations++; return -1; }
    sim_erases++; sim_erase_cnt[s]++;
    uint8_t *p = sim_mem + s * FLASH_SECTOR_SIZE;
    if (kesildi()) {   /* yarım silme: her sözcük eski hâlinde, silinmiş ya da arada kalabilir */
        uint32_t tur = rnd() % 3;
        for (int i = 0; i < FLASH_SECTOR_SIZE; i += 4) { uint32_t w, r = rnd() % 3; memcpy(&w, p + i, 4);
            if (tur == 0) { if (i >= FLASH_SECTOR_SIZE / 2) w = 0xFFFFFFFFu; } else if (r == 1) w = 0xFFFFFFFFu; else if (r == 2 && tur == 1) w |= rnd();
            memcpy(p + i, &w, 4); }
        longjmp(sim_jmp, 1);
    }
    memset(p, 0xFF, FLASH_SECTOR_SIZE); return 0;
}
