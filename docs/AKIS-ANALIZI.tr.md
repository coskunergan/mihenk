# Mihenk akış analizi

Tarih: 2026-12-12. Mihenk'in `heavy` akışının baştan sona değerlendirmesi: her aşamanın amacı, kararı, ölçülmüş kanıtı, hata türleri, alınan önlemler ve kalan risk. Kanıtlar `benchmark/kvstore` koşularından ve sürücü testlerinden (`tests/test_driver.py`) geliyor. NOR flash görevi yalnızca bir ölçüm aracıdır; aşağıdaki hata türleri genel olarak yazılmıştır.

## 1. Temel gözlem: bütün kararlar tek bir doğruluk kaynağına dayanıyor

Akıştaki her karar (hangi çözüm tutulur, hangi düzeltme kabul edilir, iş ne zaman biter) **testçinin testine** bakıyor. Test, şartnamenin testçi tarafından okunmuş halidir. Bu yüzden akışın en zayıf halkası, testin şartnameyi doğru okuyup okumadığıdır.

Ölçülen örnekler:

| Testçi sürümü | Kendi modelinde | Referans çözümde (gerçek doğru) |
|---|---|---|
| İlk sürüm (kanıt yok) | denenmedi | 73 yanlış alarm |
| Kendi modelinde kanıtlı | geçti | 0 yanlış alarm |
| Altyapılı sürüm | geçti (241.067 kontrol) | yaklaşık 10.000 yanlış alarm, 4 kural |

Son satır, **kendi modelinde kanıtın yetmediğini** gösteriyor: testçi aynı yanlış okumayı hem modeline hem testine koyunca ikisi birbiriyle uyuşuyor. Bu, aynı modelden gelen rollerin **ortak kör noktası**dır ve akışın en büyük sistematik riskidir.

## 2. Doğruluk zinciri ve katmanlar

Testin doğruluğunu koruyan katmanlar, her biri bir öncekinin kaçırdığını yakalamak için:

| Katman | Yakaladığı | Yakalayamadığı | Durum |
|---|---|---|---|
| Kendi modelinde kanıt | Test ile model arasındaki tutarsızlık, derlenmeyen test, el ile yanlış hesaplanmış değer | Testçinin hem modele hem teste koyduğu yanlış okuma | Uygulandı, sürücü testi var |
| **Bağımsız model ve çapraz kontrol** | Testçi ile modelcinin şartnameyi farklı okuduğu yerler | İkisinin aynı şekilde yanlış okuduğu yerler | Yeni; gerçek modelle ölçümü sürüyor |
| **Çift hakem** | Tek hakemin rastgele yanlış kararı | İki hakemin aynı yanlışı yapması | Yeni; sürücü testi var |
| İki çözümün ortak başarısızlıkları | İki bağımsız çözümün de "kaldığı" şüpheli kontroller | Çözümlerin de aynı yanlışı yapması | Uygulandı |
| Kırıcı ve hakem | Testin hiç denemediği durumlar | Kırıcının da aklına gelmeyen durumlar | Uygulandı; altyapı ile yeni sürüm denenmedi |
| Hedef kontrolü | Testlerin hiç sınamadığı istekler | | Uygulandı |

**Kalan risk:** Testçi, modelci, hakemler ve çözücüler aynı model ağırlıklarından geliyor; yanlışları birbirinden bağımsız değil. Katmanlar riski azaltıyor ama sıfırlamıyor. Gerçek bir projede bunun son kontrolü insandır. Bu yüzden son rapor, iki modelin ayrıştığı kuralları ve bunların nasıl çözüldüğünü listelemeli; kullanıcı yalnızca o kısa listeye bakarak şüpheli yorumları görebilmeli. (Yapılacak.)

## 3. Aşama aşama değerlendirme

| Aşama | Karar | Ölçülmüş kanıt | Hata türü | Önlem | Kalan risk |
|---|---|---|---|---|---|
| Planlayıcı | Profil | 5 görevde makul seçim, 5-10 sn | Yanlış profil | `--profile` ile elle seçim | Düşük |
| Değerlendirici | Düşünme seviyesi | 3 işte beklenen sıra (0/1/3) | Fazla yüksek seviye | Rol başına üst sınır, iş başına toplam bütçe | Seviyenin kaliteye etkisi ölçülmedi |
| Testçi | Doğruluk kaynağı | Bkz. bölüm 1 | Yanlış okuma, adım sınırı, derlenmeyen altyapı | Kanıt kapısı (2 düzeltme hakkı), bağımsız model, 140 adım | Ortak kör nokta |
| Modelci | Bağımsız okuma | Yeni | Derlenmeyen model | Bir derleme kontrolü; derlenmezse çapraz kontrol atlanır | Çapraz kontrol atlanırsa koruma kalkar |
| Çözücüler | Başlangıç kodu | Gizli testte 7-23/38 | Erken durma, yarım dosya | Kendi kısa testini yazma şartı, iş bütçesi | Başlangıç kalitesi düşük kalabilir |
| Çözüm seçimi | Hangisi tutulur | Bir koşuda yanlış seçim (başarılı sayısına göre) | Ölçütün yanıltması | Hakem temizliğinden sonra seçim; önce başarısız kural sayısı | Test yanlışsa seçim de yanlış olur |
| Ayırıcı ve yargıç | Testlerin ayıramadığı farklar | Testçinin kaçırdığı çöp toplama hatasını buldu | | | Düşük |
| İşçi | Düzeltme | Kolay hatalarda hızlı (30 sn-13 dk), derin hatada 17 dk sonuçsuz | Yanlış teste uymaya çalışmak, deneme kopyası, gerileme | Tek hata, gerçek dosya, 10 adımda devir notu, kabul kuralı, **gerileme yasağı** | Yanlış test varsa boşa tur |
| Kabul kuralı | Değişiklik kalır mı | Çöken kod artık en kötü sayılıyor | Çökme, gerileme, ölçüt oyunu | Çökme = bütün kontroller başarısız; önceden geçen kural bozulursa geri al | Düşük |
| Mimar | Tasarım değişikliği | Bir kez: 26 → 32 | | Yalnızca 2 başarısız denemeden sonra | Tek örnek |
| Kırıcı | Yeni hata | Bütçeyi kendi altyapısına harcadı (eski); yeni sürüm denenmedi | Altyapı hatası, tekrar eden alan | Hazır altyapı, kapsam haritası, derlenmeyen testin silinmesi | Ölçülmedi |
| Bitiş | Ne zaman durulur | Kendi bitti (73 dk) | Sonsuz döngü | Kırıcı tur sınırı, işçi çağrısı sınırı (40), takılan hatayı atlama | Düşük |
| Rapor | Kullanıcıya özet | Doğru ve dürüst Türkçe rapor | Fazla iyimser özet | Yalnızca verilen gerçekler | Ayrışan kurallar listesi eksik |

## 4. Süre ve maliyet

| Aşama | Ölçülen süre |
|---|---|
| Testçi | 19-45 dk (en uzun aşama) |
| Çözücü | 17-30 dk |
| Hakem (kontrol başına) | 2-8 dk |
| İşçi turu | 0,5-17 dk |
| Kırıcı turu | ~12 dk |

Paralel aşama (testçi, modelci, iki çözücü; 2 yuva) ilk aşamanın duvar saatini yaklaşık yarıya indiriyor. Çift hakem iş yükünü ikiye katlıyor ama paralel çalıştığı için süreyi ikiye katlamıyor. Önbellek, aynı görev tekrar koşulduğunda testçiyi ve çözücüleri atlıyor; yalnızca kanıtlanmış ve derlenen sonuçlar önbelleğe giriyor.

## 5. Akışın kendi doğruluğu

Sürücünün kararları `tests/test_driver.py` ile sahte rollerle sınanıyor (18 test, 1 saniyenin altında). Bu akşam bulunan bütün sürücü hataları için birer test var: başarılı sayısına göre seçim, çöken kodun "az hata" sayılması, paralel işte kaybolan kapı, kanıtsız test, önbellekte yarım sonuç, yarış durumu, deneme dosyalarının kayda girmesi, gizli gerileme. Kural: her değişiklikten önce takım çalışır; yeni bir hata türü bulununca önce testi yazılır.

## 6. Öncelik sırası

1. Bağımsız model ve çapraz kontrolün gerçek modelle ölçülmesi: testçi karnesi (çalışıyor).
2. Son rapora "iki modelin ayrıştığı kurallar ve kararlar" bölümü: insanın en kısa yoldan kontrol edebileceği liste.
3. Rol karneleri: işçi (bilinçli hatalı çözümler), kırıcı (testçinin kaçırdığı hata), hakem (bilinen doğru ve yanlış kontroller, 3 tekrar).
4. Çözücünün başlangıç kalitesi: kendi kısa testini yazma şartının etkisinin ölçülmesi.
