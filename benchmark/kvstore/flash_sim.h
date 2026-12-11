/* Test yardımcıları (yalnız testler kullanır) — DEĞİŞTİRME */
#ifndef FLASH_SIM_H
#define FLASH_SIM_H
#include "flash.h"
#include <setjmp.h>
extern uint8_t  sim_mem[FLASH_SIZE];
extern uint32_t sim_writes, sim_erases, sim_erase_cnt[FLASH_SECTORS], sim_violations;
extern jmp_buf  sim_jmp;
void sim_reset(uint32_t seed);       /* flash'ı siler, sayaçları sıfırlar */
void sim_cut_after(long n);          /* bundan sonraki n. yazma/silme işlemi yarım kalır, sonra longjmp(sim_jmp, 1); n<=0: kapalı */
#endif
