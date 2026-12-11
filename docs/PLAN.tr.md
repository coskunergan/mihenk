# Mihenk planı

**Mihenk** (mihenk taşı: altının ayarını sınamak için üstüne sürtülen taş). Yerel bir dil modelinin "bitti" dediği kodu bağımsız testçi, iki mimar, kırıcılar ve hakemle sınayan çok ajanlı çalışma düzeni (harness). GVS v1 ve v2 ölçümleri tarihçe olarak eski adlarıyla kalır.

Rol dosyaları `agents/` klasöründe (mihenk, mihenk-tester, mihenk-architect, mihenk-worker, mihenk-breaker, mihenk-judge). Rol dosyaları şimdilik v2 içeriğinde, bölüm 4'teki değişiklikler henüz uygulanmadı. Ortak çalışma klasörü `.mihenk/`.

Tarih: 2026-12-11. Durum: **taslak, uygulanmadı.** Hiçbir test proje sahibine sorulmadan başlatılmaz.

Dayanak: 11 Aralık'taki `gvs2low` koşusu (Qwen4 Radiance 4 bit, effort LOW, çıktı sınırı 65K, aynı flash KV görevi, 38 gizli kontrol). Koşu bu dosya yazılırken hâlâ sürüyor, son sonuç en alta eklenecek.

---

## 1. Kesinleşmiş kararlar (proje sahibi)

| Konu | Karar |
|---|---|
| Mimar sayısı | **İki bağımsız mimar kalıyor.** Bu koşuda silinen verinin geri gelmesi açığını A atladı, B çözdü. |
| Superpowers | **Hiçbir yere eklenmeyecek** . |
| Test kuralları | Her iki tarafa da aynı tek istem verilir, ek mesaj yok. Modeller yalıtılmış kutuda çalışır ve gizli testleri, eski çözümleri, birbirlerini göremez. Talimatlara gizli testlerden ya da eski hatalardan ipucu konmaz. |
| Tekrar | Her yeni koşudan önce proje sahibine sorulur. |

## 2. Açık karar (proje sahibi düşünüyor)

**Flash-Next tasarım denetçisi:** Tasarım bitince, kod yazılmadan önce **bir kez** çalışır.
- Okuduğu: görev metni ve tasarım. Yazdığı: en fazla 5 somut itiraz, yeni tasarım ya da kod yok.
- Düşünme, motordaki `--reasoning-budget` ile sınırlanır (örneğin 8K), ayrı bir llama-swap girişi kullanılır.
- Tahmini maliyet 7-11 dakika (ölçülmedi).
- Önce ucuz deneme: draft-A'yı ipucu vermeden Flash-Next'e okut. Silme ve aşınma açıklarını bulursa role eklenir.

---

## 3. Bu koşuda ölçülenler

| Adım | Süre | Düşünme | Not |
|---|---|---|---|
| Testçi | 18 dk | 117K | 33 KB test. **Kod gizli testte 19 hata verirken bu test tamamen yeşildi.** |
| Mimar A | 27 dk | 177K | 39 KB. Silme işaretini ele almamış, aşınma bir varsayım. |
| Mimar B | 61 dk | 373K | 88 KB. 3 kez 65K sınırına çarptı, 2 kez özetlendi. Silme açığını çözdü. |
| Karşılaştırma | 13 dk | 67K | İyi birleştirdi: B'nin iskeleti ve silme kuralı, A'nın tek kayıtlık işlemi. A'da 2 GC deliği buldu. |
| İşçi (ilk kod) | 26 dk | 161K | 19 → 20/38. Aşınma testini geçirmek için tasarımdaki GC kuralından sapmak zorunda kaldı. |
| Kırıcı 1 | 27 dk | 120K | 100 adımın hepsini kullandı. Gerçek iki hata buldu: B1 tıkanma, B2 0xFF dolgu. |
| Düzeltme turu | 71 dk | 464K | Düzeltme 25 dakikada bulundu ama koda 50 dakika sonra yazıldı. Gizli puan değişmedi. |
| **Toplam** | ~250 dk | ~1,5M | **20/38**, sürüyor |

Karşılaştırma: tek ajan LOW **31** (11 dk, 63K), tek ajan high **34** (62 dk, 415K).

**Teşhis:**
1. Sürenin yarısı tasarıma gitti. Toplam 127 KB taslak ve iki uzun düşünme oldu.
2. LOW ayarı düşünmeyi kısaltmıyor. Yalnızca bir cümle ekliyor, token sınırı koymuyor.
3. Testçinin testi kapasite sınırını ve uzun kullanımı zorlamadı, ana hata türünü kaçırdı.
4. İşçi çalışan düzeltmeyi hemen kaydetmedi. "İşi bütün yap" ve "önce kök nedeni bul" kuralları onu araştırma döngüsüne soktu.
5. Bağlam özetlenince ayrıntılar kayboldu ve iş yeniden yapıldı.
6. Kırıcıların bulduğu hatalar gerçekti, ama gizli testi düşüren asıl sorunu henüz kimse bulamadı.

---

## 4. Mihenk değişiklikleri (v2'ye göre)

> 9. bölüm (betikle yönetilen akış) 4.2 ve 4.6'nın yerini alıyor.

### 4.1 Testçi
- Şartnamedeki **her kural sınır değerinde** test edilmeli: tam kapasite, en büyük boyut, uzun süreli kullanım, her yazma adımında kesinti.
- Bu talimat genel kalır. Gizli testten veya bu koşunun hatalarından ipucu taşımaz.

### 4.2 Mimarlar (iki bağımsız, proje sahibinin kararı)
- Her taslak **en fazla 8.000 karakter**: kararlar, kritik hesaplar, riskler, kural tablosu. Elenen adaylar tek satır.
- Karşılaştıran mimar **yalnızca taslakların ayrıldığı noktaları** hesapla çözer. Ayrılık olası bir halüsinasyondur.
- İki mimarın da emin olamadığı konular doğrudan teste dönüşür.
- Her mimar önce dosyayı yazar, sonra düzeltir. Rötuş sınırı: en fazla 10 adım.

### 4.3 Düşünme sınırı
- LOW yetmiyor. Rol başına **gerçek bir token sınırı** gerekiyor.
- Radiance'ta istek başına düşünme bütçesi var mı, **doğrulanacak.** Yoksa rol başına çıktı sınırı (örneğin mimar 32K) ya da ayrı bir model girişi.

### 4.4 İşçi
- **Her işe tek hata** verilir.
- **Test geçiren düzeltme hemen `kv.c`'ye yazılır ve kaydedilir** (`git commit`). Düzeltme deneme kopyasında bekletilmez.
- Ölçülebilir ilerleme olmadan **20 dakika ya da 40 adım** geçerse işçi durur ve neyi bildiğini, neyi bilmediğini raporlar.
- Derin araştırma işçiye değil, mimara gider: "Bu hata tasarımdan mı kaynaklanıyor?"
- Kök neden bulmak doğru, ama kanıtlanmış bir düzeltme varsa önce o uygulanır, sonra araştırılır.

### 4.5 Kırıcı
- Adım sınırına çarpmadan **erken rapor**: her hata için en küçük yeniden üretme testi ve tek cümle.
- Bir seferde bir hata türü.
- **Kapsam dışında da olsa bulunan her şartname ihlali raporlanır.** Bulgu "yan konu" sayılıp etrafından dolaşılmaz. Bu koşuda ikinci kırıcı, rastgele veride çöp toplamanın tıkandığını gördü, ama görevi dar olduğu için testini düzenli veriye çevirdi.
- Yönetici kırıcıya dar görev verse bile "bulduğun her ihlali yaz" satırı her kırıcı isteminde sabit kalır.

### 4.6 Yönetici
- İtiraz edilen testi tarafsız bir kırıcıya kontrol ettirmesi iyi çalıştı, korunuyor.
- Her turda `notes.md` güncellenir, en fazla 8.000 karakter (makaledeki gibi). Özetleme sonrası kayıp azalır.

### 4.7 Doğrulanabilir bitiş ölçütü (kilometre taşı)
- Yönetici her işe **çalıştırılabilir bir bitiş ölçütü** yazar. Örnek: "`./replay` hatasız biter, `test_gvs` ve `make test` geçer, `size` ≤ 2048".
- İşçi bu ölçüt sağlanınca **durur, kaydeder, raporlar.** Ölçüt dışındaki araştırmaya kendiliğinden girmez.
- Ölçüt sağlanamazsa işçi hangi komutun neden kaldığını yazar. Yönetici işi küçültür ya da mimara gönderir.
- Hata kaydına kırıcının **bütün kanıtı** girer, yönetici kendi yorumuyla daraltmaz. Bu koşuda B3 "kesintiye bağlı" diye yazıldı, oysa kırıcı kesintisiz de oluştuğunu göstermişti.
- Kaynak: OpenAI'ın Codex uzun görev yöntemi (her kilometre taşının bir doğrulaması var) ve Anthropic'in "her seferinde tek özellik, ilerleme dosyası ve git" yaklaşımı. Cognition'ın uyarısı: ajanlar arasında kararlar dağılınca bağlam kaybolur.

### 4.8 Devir notu
- Uzun işlerde özetlemeye güvenilmez. İşçi her ara durumu `.mihenk/notes.md`'ye yazar: ne biliniyor, ne denendi, sıradaki adım.
- Bağlam dolmaya yaklaşırsa iş bitirilir, yeni bir işçi bu notla başlar. Anthropic bunu özetlemeye karşı bir seçenek olarak öneriyor.

### 4.9 Değişmeyenler
Yalıtılmış kutu (bubblewrap), İngilizce rol dosyaları, görevin aynen kopyalanması, kırıcıların iki aşaması, hakem.

---

## 5. Ölçüm planı (sormadan başlatılmaz)

1. `gvs2low` bitsin ve son puanı bu dosyaya yazılsın.
2. Flash-Next denetçisi, ancak istenirse: draft-A ile ~10 dakikalık deneme.
3. Mihenk tam koşusu: aynı görev, aynı tek istem, LOW, süre sınırı proje sahibinin kararı.
4. Ölçüt: tek ajan 31/34, GVS v1 28, GVS v2 son puan. Puanla birlikte süre ve token da yazılır.

## 6. Makale (GVS5H) ile fark

Makalede plan en fazla 4.000, notlar 8.000 karakter. Döngü: kısa plan, hemen kod, test, düzeltme. Karşılaştırıldığı rakip **tek çağrı**, araçsız. Bizim tek ajanımız derleyip test ediyor, yani daha güçlü bir rakip. Testleri LiveCodeBench, gömülü yazılım yok. Mihenk, makalenin kısa ve hızlı döngüsünü bizim bağımsız test, iki mimar ve kırıcılarımızla birleştirir.

---

## 7. gvs2low son sonucu

Koşu 2026-12-12 00:50'de, 306. dakikada durduruldu; çalışma Mihenk'e taşındı. **Son puan 20/38.** Temel testler geçiyor. Toplam yaklaşık 1,85M düşünme ve 0,36M çıktı tokeni harcandı.

Kırıcılar ve işçiler gerçek hatalar buldu: B1 (çöp toplama tıkanması), B2 (0xFF dolgusu), B3 (parçalanmış flash'ta tıkanma, kesintisiz de oluyor), ayrıca 160 satırlık silme tablosunun taşması (tasarım varsayımı çöktü, silinen veri geri gelebiliyor). B1 ve B2 düzeltildi, ama gizli puan 147. dakikadan sonra hiç değişmedi. B3 ve tablo taşması açık kaldı.

Ders: Hatalar bulundu ama hızlı düzeltme döngüsüne dönüşmedi. İşçiler deneme kopyalarında uzun araştırmalara girdi, bulgular "kapsam dışı" sayılıp etrafından dolaşıldı, tasarım varsayımı çöktüğünde iş mimara gitmedi. Bölüm 4'teki değişikliklerin gerekçesi bunlar.

---

## 8. GitHub için kaynaklar ve anahtar kelimeler

### Kaynaklar (README'de anılacak)

| Konu | Bağlantı | Mihenk'e ne kattı |
|---|---|---|
| GVS5H makalesi | https://arxiv.org/abs/2608.26480 | Temel fikir: aynı modelin temiz bağlamlı kopyaları ortak dosyalarla haberleşir |
| GVS5H kodu (MIT) | https://github.com/slee-persis/GVS5H | Plan/notlar/çözüm dosyaları, plan 4.000 ve notlar 8.000 karakter sınırı |
| LiveCodeBench | https://arxiv.org/abs/2403.07974 | Makalenin kullandığı test seti (karşılaştırma için) |
| Anthropic, uzun süren ajanlar | https://anthropic.com/engineering/effective-harnesses-for-long-running-agents | Tek seferde tek özellik, ilerleme dosyası ve git, devir notu |
| Anthropic, uzun uygulamalar için harness tasarımı | https://anthropic.com/engineering/harness-design-long-running-apps | Bağlam sıfırlama ve özetleme karşılaştırması |
| OpenAI, harness engineering | https://openai.com/index/harness-engineering/ | Ajana kitap değil harita ver, geri bildirim döngüsü |
| OpenAI, Codex ile uzun görevler | https://developers.openai.com/blog/run-long-horizon-tasks-with-codex | Her kilometre taşının çalıştırılabilir doğrulaması |
| Cognition, "Don't Build Multi-Agents" | https://cognition.ai/blog/dont-build-multi-agents | Kararlar ajanlara dağılınca bağlam kaybolur |
| Cognition, "Multi-Agents: What's Actually Working" | https://cognition.ai/blog/multi-agents-working | Çoklu ajanın işe yaradığı durumlar |
| Hermes Agent (Nous Research) | https://github.com/NousResearch/hermes-agent | İki mimar, hakem, kontrol noktası fikirleri; kanban, hedef ve çoklu model |
| obra/superpowers | https://github.com/obra/superpowers | İki aşamalı inceleme (önce şartname, sonra serbest saldırı). Mihenk'e kurulmadı, yalnızca fikir alındı. |
| OpenCode | https://opencode.ai | Ajanların çalıştığı ortam |
| llama-swap | https://github.com/mostlygeek/llama-swap | Yerel modeller arasında geçiş |
| Claude Code en iyi uygulamalar | https://code.claude.com/docs/en/best-practices | Geçti/kaldı kontrolü, kural hook'a, iki başarısız düzeltmeden sonra temizle |
| Claude Code alt ajanlar | https://code.claude.com/docs/en/sub-agents | Salt okunur inceleme izin listesiyle, ayrı bağlam |
| Claude Code hooks | https://code.claude.com/docs/en/hooks-guide | Kurallara uyumu koda taşımak (Stop hook ile bitirmeyi engelleme) |

Bağlantılar 2026-12-12'de geçerliydi.

### Anahtar kelimeler (GitHub "topics")

`llm-agents` · `multi-agent` · `agent-harness` · `self-orchestration` · `code-verification` · `adversarial-testing` · `opencode` · `local-llm` · `qwen` · `embedded-systems` · `firmware` · `nor-flash` · `power-fail-safe` · `key-value-store`

### Kısa açıklama önerileri

- İngilizce: *Mihenk — a touchstone harness for local LLMs: independent testers, twin architects, breakers and a judge keep the model honest on embedded C.*
- Türkçe: *Mihenk — yerel dil modelleri için mihenk taşı: bağımsız testçi, iki mimar, kırıcılar ve hakem, modelin "bitti" dediği gömülü C kodunu sınar.*

---

## 9. Yeni akış: betikle yönetilen Mihenk (2026-12-12)

Bu bölüm, 4. bölümdeki bazı maddelerin yerini alır. Değişen maddeler: 4.2 (iki mimar yerine iki bağımsız çözüm) ve 4.6 (yönetici artık bir dil modeli değil, betik). 4. bölümün geri kalanı geçerli.

### 9.1 Temel fikir

- **Zamanı düşünmeye değil, çalışan koda ve onu sınamaya harca.**
  - v2: ilk kod 125. dakikada. Puan getiren, kırıcıların bulduğu somut hatalardı.
  - Tek ajan LOW: 11 dakikada 31 puan.
- **Kurallara uyumu talimat değil, yazılım sağlar.** Claude Code belgelerinden:
  - Çiğnenmemesi gereken kural hook'a (koda) taşınır.
  - Büyük harfli vurgu ya kaybolur ya aşırı uygulanır. v2'de "işi BÜTÜN yap" kuralı düzeltmenin kaydedilmemesine yol açtı.

### 9.2 Yönetici bir betik

| İş | v2 | Mihenk |
|---|---|---|
| Döngüyü yönetmek | Yönetici ajan (dil modeli) | Betik |
| Testleri çalıştırmak | Ajanlar, istediklerinde | Betik, her adımdan sonra |
| Kaydet / geri al | Talimat | Betik: geçen test sayısı arttıysa `git commit`, azaldıysa `git checkout` |
| Hata kaydı | Yönetici kendi yorumuyla yazıyordu | Test çıktısı ve en kısa yeniden üretme dizisi aynen yazılır |
| Rol çağırma | Alt ajan aracı | `opencode run --agent mihenk-<rol> "<iş + bitiş ölçütü>"` |

Roller yalnızca iş yapar: test, kod, inceleme. Karar vermezler. Bu düzen GVS5H makalesindekiyle aynı: karar adımları ve test çalıştırma model çağırmıyor.

### 9.3 Akış (yeni kod kipi)

1. **Testçi** (LOW, ~15-20 dk): Şartnameden test yazar. Testin içinde şunlar olmalı:
   - Bir **RAM referans modeli**: anahtar-değer tablosunun basit, doğru sürümü
   - Binlerce rastgele işlem
   - Her yazma ve silmede elektrik kesintisi
   - Tamamen dolu depo ve uzun kullanım
   Talimat genel kalır, gizli testten ipucu taşımaz.
2. **İki bağımsız çözüm** (LOW, her biri ~11 dk): İki ajan birbirini görmeden kod yazar. Taslak yerine kod; çünkü kod çalıştırılıp karşılaştırılabilir. "İki bağımsız mimar halüsinasyonu yakalar" fikrinin daha güçlü biçimi.
3. **Fark testi** (işlemcide, dil modeli yok): İki çözüm ve RAM modeli aynı rastgele işlemlerle yarışır. Farklı sonuç çıktığı an bir hata bulunur. Betik diziyi en kısa hale indirir (shrinking). Boştaki işlemci çekirdekleri burada çalışır.
4. **İyi olan seçilir.** Ölçüt: geçen test sayısı.
5. **Düzeltme döngüsü:**
   - Her işe **tek hata** ve çalıştırılabilir bir bitiş ölçütü.
   - İşçi LOW çalışır.
   - Ölçüt sağlanınca betik kaydeder. Geçen test sayısı düşerse değişiklik geri alınır.
   - Aynı hata **iki turda** düzelmezse: bağlam temizlenir, daha iyi bir iş tanımıyla yeni işçi başlar (Claude Code'un "iki başarısız düzeltmeden sonra temizle" kuralı). Yine olmazsa yalnızca o soru için mimar çağrılır. Mimar daha yüksek effort ve sınırlı bütçeyle çalışır. Flash-Next denetçisinin doğal yeri burası olabilir.
6. **Kırıcı:**
   - Kendi testini yazar, salt okunur çalışır (izin listesiyle).
   - Erken rapor verir.
   - Bulduğu her ihlali yazar, kapsam dışı olsa bile.
7. **Bitiş:** Bütün testler geçer, son kırıcı bir şey bulamaz ve süre sınırına ulaşılmamıştır. Karar betiğindir.

### 9.4 Üç kip

| Kip | Ne zaman | Farkı |
|---|---|---|
| `yeni` | Sıfırdan modül | 9.3'teki akış: iki bağımsız çözüm, fark testi |
| `ozellik` | Var olan projeye özellik veya yeniden düzenleme | **Eski sürüm referans model olur.** Değişmemesi gereken davranış eskiyle karşılaştırılır. Ajanlara proje haritası verilir (kitap değil harita). |
| `hata` | Hata ayıklama | Önce hatayı yeniden üreten başarısız test, sonra düzeltme, geri gidiş kuralı. Hata yalnızca kartta oluşuyorsa Mihenk sınırlı kalır: bilgisayarda üretilebilir bir parçaya indirmeye yardım eder. Renode gibi simülatörler denenmedi. |

**Planlama** için bu akışın yalnızca bir kısmı geçerli: iki bağımsız plan yazılır, farkları tartışılır. İstenirse "şartnameyi yazabilecek kadar anlayana dek soru sor, sonra SPEC.md'ye yaz" yöntemi kullanılır.

### 9.5 Ne kadar genel?

- **Genel:** önce kod, geri gidiş yasak, pahalı düşünme yalnızca gereken yere.
- **Saf mantık kodunda çok güçlü:** iki bağımsız çözüm ve fark testi. Örnekler: protokol, ayrıştırıcı, durum makinesi, depolama, halka tampon, CRC, kontrol algoritması.
- **Donanıma bağlı işte zayıf:** kesme zamanlaması, DMA, yarış durumları, çevre birimi ayarı.
- **Ortak kör nokta riski:** İki çözüm aynı modelden çıkar. İkisi de aynı yanlışı yapıyorsa fark testi göremez. Bu yüzden RAM modeli ve şartnameye dayalı testçi şart.

### 9.6 Beklenti (ölçülmedi)

| Zaman | Durum |
|---|---|
| ~25 dk | İki çözüm hazır, iyisi seçilir: 31 civarı |
| ~1 saat | İlk fark testi hataları düzelir |
| 2-3 saat | Hedef 34'ün üstü (tek ajanın en iyisi) |

İlk koşuda süre sınırı 4 saat, saat başı kontrol. 2 saatte 30'un altındaysa durdurulup incelenir.

### 9.7 Ölçüm görevleri

1. `benchmark/kvstore`: NOR flash anahtar-değer deposu (kip `yeni`).
2. **İkinci görev (hazırlanacak):** İçinde hata olan bir FreeRTOS sürücüsü (kip `hata`). Örneğin UART halka tamponu ya da sürücü durum makinesi, kesme taklidi bilgisayarda. Gömülü yazılımdaki günlük işe daha yakın.

### 9.8 Yapılacaklar sırası

1. Rol dosyalarını sadeleştir: büyük harfli vurguları kaldır, kararları rollerden çıkar.
2. Betik: rol çağırma, test çalıştırma, kaydet/geri al, hata kaydı, süre ve adım sınırları.
3. Fark testi altyapısı: rastgele işlem üreteci, kesinti, en kısa diziye indirme. Göreve özgü kısım RAM modeli.
4. Radiance'ta istek başına düşünme sınırı var mı, doğrula.
5. `kvstore` ile ilk koşu (sormadan başlatılmaz).
6. İkinci görevi hazırla.
