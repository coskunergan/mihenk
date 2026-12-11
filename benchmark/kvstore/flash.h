/* Benzetilmiş NOR flash sürücüsü — DEĞİŞTİRME */
#ifndef FLASH_H
#define FLASH_H
#include <stdint.h>
#include <stddef.h>
#define FLASH_SECTORS 4
#define FLASH_SECTOR_SIZE 2048
#define FLASH_SIZE (FLASH_SECTORS * FLASH_SECTOR_SIZE)
void flash_read(uint32_t addr, void *buf, size_t n);   /* her adres ve uzunluk serbest */
int  flash_write(uint32_t addr, uint32_t word);        /* addr 4'ün katı; hedef sözcük 0xFFFFFFFF olmalı, yoksa -1 (ihlal) */
int  flash_erase(int sector);                          /* bütün sektörü 0xFF yapar */
#endif
