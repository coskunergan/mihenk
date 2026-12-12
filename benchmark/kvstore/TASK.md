# Görev: elektrik kesintisine dayanıklı anahtar-değer deposu (NOR flash)

`kv.c` dosyasını yaz. Diğer dosyaları değiştirme (kendi testlerini ayrı dosyalara yazabilirsin).
Flash sürücüsü `flash.h` (4 sektör x 2048 bayt), benzetimi `flash_sim.c`. `kv.c` yalnız `flash.h` ve standart C başlıklarını kullanır.
C11, `-Wall -Wextra -Werror` ile uyarısız derlenmeli. malloc yok. `kv.c`nin statik RAM'i (.data + .bss) en fazla 2048 bayt.
Temel testler kasıtlı olarak az; çözüm aşağıdaki şartnamenin TAMAMINA göre, kesintiyi her yazma/silme adımına koyan kapsamlı gizli testlerle puanlanacak.

## Flash kuralları
- `flash_write` tek 32 bit sözcük yazar, adres 4'ün katıdır ve hedef sözcük 0xFFFFFFFF olmalıdır. Aksi ihlaldir; hiçbir ihlal yapılmamalı.
- Kesinti bir yazma ya da silme sırasında gelebilir: yazılan sözcüğün bitlerinin yalnız bir kısmı programlanmış olabilir; yarım silinen sektörde her sözcük eski hâlinde, silinmiş ya da arada kalmış olabilir. Sonra cihaz yeniden başlar ve `kv_init` çağrılır (RAM içeriğine güvenilmez).
- Kesinti kurtarma sırasında (`kv_init` içinde) tekrar, istenildiği kadar çok kez gelebilir.

## API
- `kv_init`: depoyu açar/kurtarır. Boş ya da tanınmayan içerikte boş depo kurar. Sağlam ve düzgün kapanmış depoda flash'a HİÇBİR yazma/silme yapmaz. Açık işlem varsa düşer. Başarıda KV_OK.
- `kv_set(key, data, len)`: key 0..0xFFFE, len 0..64; aksi KV_EINVAL (flash'a dokunmaz). Anahtarın değeri zaten aynıysa flash'a yazmadan KV_OK.
- `kv_get(key, buf, cap)`: değerin uzunluğunu döndürür, en fazla `cap` bayt kopyalar; yoksa KV_ENOENT.
- `kv_del(key)`: siler; yoksa KV_ENOENT (flash'a dokunmaz).
- `kv_keys(out, max)`: var olan anahtarların TOPLAM sayısını döndürür; küçükten büyüğe sıralı ilk `max` tanesini `out`a yazar.
- Yer: işlemden SONRAKİ durumda anahtar sayısı <= KV_MAX_KEYS ve toplam canlı yük (her anahtar için 8 + len'in 4'e yuvarlanmışı) <= KV_MAX_LIVE ise işlem mutlaka başarılı olmalı (çöp toplama senin işin). Aşıyorsa KV_ENOSPC; durum değişmez.

## İşlemler
- `kv_begin`: işlem açar; zaten açıksa KV_ETXN. `kv_commit` / `kv_abort`: açık işlem yoksa KV_ETXN.
- İşlem açıkken `kv_set`/`kv_del` yalnız RAM'de tutulur (flash'a yazılmaz); `kv_get` ve `kv_keys` bekleyen değişiklikleri görür. Aynı anahtarın son hâli geçerlidir. 8'den fazla FARKLI anahtar olursa o çağrı KV_ETXN döner, işlem açık ve önceki değişiklikler geçerli kalır. Yer denetimi `kv_commit`te yapılır; KV_ENOSPC dönerse işlem düşer ve depo değişmez.
- `kv_commit` hep-ya-hiçtir: kesintiden sonra değişikliklerin ya tamamı ya hiçbiri görünür.
- `kv_abort` bekleyenleri atar.

## Dayanıklılık
- KV_OK dönmüş her değişiklik sonraki bütün kesintilerde korunur. Kesilen değişiklik, açılıştan sonra ya tümüyle eski ya tümüyle yeni hâldedir ve sonraki açılışlarda da öyle kalır. Başka anahtarlar asla etkilenmez (çöp toplama sırasındaki kesintiler dahil).
- Depolanmış bir değerin verisinde sonradan tek bit bozulursa: `kv_init` yine KV_OK döner, bozuk veri asla geri verilmez (o anahtar için eski bir geçerli değer ya da KV_ENOENT kabul), ayrı çağrılarla yazılmış diğer anahtarlar korunur.

## Aşınma
- Silmeler sektörlere dengeli dağılmalı: çok sayıda güncellemeden sonra en çok silinen sektör, en az silinenin 2 katı + 5'ini aşmamalı; uzun süre hiç değişmeyen (statik) veriler varken de.
- Gereksiz silme yapma: küçük değerleri güncellerken her güncellemede sektör silmek kabul edilmez.

Doğrulama: `make test`
