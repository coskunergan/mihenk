/* Elektrik kesintisine dayanıklı anahtar-değer deposu — API'yi DEĞİŞTİRME */
#ifndef KV_H
#define KV_H
#include <stdint.h>
#include <stddef.h>
#define KV_MAX_LEN   64      /* en uzun değer (bayt) */
#define KV_MAX_KEYS  64      /* en fazla anahtar */
#define KV_MAX_TXN   8       /* bir işlemde en fazla farklı anahtar */
#define KV_MAX_LIVE  3584    /* toplam canlı yük: her anahtar için 8 + (len 4'ün katına yuvarlanmış) */
#define KV_OK 0
#define KV_ENOENT (-1)
#define KV_EINVAL (-2)
#define KV_ENOSPC (-3)
#define KV_ETXN   (-4)
int kv_init(void);
int kv_set(uint16_t key, const void *data, size_t len);
int kv_get(uint16_t key, void *buf, size_t cap);
int kv_del(uint16_t key);
int kv_keys(uint16_t *out, int max);
int kv_begin(void);
int kv_commit(void);
int kv_abort(void);
#endif
