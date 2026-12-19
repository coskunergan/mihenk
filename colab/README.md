# Google Colab L4 Sunucu Kurulumu (Tek Hücre · Basalt-RTX40 · Qwen4 + Inkling 2 Mini)

Bu klasör, Mihenk'i Google Colab üzerindeki bir **NVIDIA L4 (24 GB)** GPU ile `Basalt-RTX40 v0.3.10` üzerinde iki modelle (**Qwen4-35B-A3B** + **Inkling 2 Mini**) tek tıkla çalıştırmak için gereken dosyaları içerir.

Mihenk'te `single` dışındaki tüm profiller (`heavy`, `medium`, `light`, `review`) iki modelle çalışır. `heavy` profilinde iki model de test ve çözüm yazar, birbirinin kodunu sınar ve sonucu birlikte seçer.

## 1. Colab Tarafı (Tek Hücre — Terminal Gerekmez)

1. Defteri doğrudan Colab'da açın:
   - **NVIDIA L4 (24 GB · İki Model):** https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_inkling_basalt_l4.ipynb
2. **Runtime → Change runtime type** bölümünden **L4** GPU seçip bağlanın.
3. Defterdeki **tek kod hücresini** çalıştırın. Hücre sırayla:
   - Eksikse `Basalt-RTX40 v0.3.10`, Python bağımlılıkları, `cloudflared`, `Qwen4-35B-A3B-NVFP4.basalt` (33 GB) ve `Inkling-2-Mini-NVFP4-MX8.basalt` (18,3 GB) dosyalarını indirir,
   - İki modeli Basalt sunucusunda başlatır, hız/araç testlerini yapar,
   - Cloudflare tünelini kurar, canlı `"OK"` doğrulamasını kendisi yapar ve ekrana tek satırlık yerel bağlantı komutunu basar. Adres ayrıca `/content/tunnel_url.txt` dosyasına yazılır; çıktıda göremezseniz Colab Terminal'inde `cat /content/tunnel_url.txt` yeterlidir.
4. Hücreyi **durdurmayın**; tünel kopsa bile otomatik yeni tünel açar. Aynı L4 oturumunda hücreyi tekrar çalıştırırsanız modelleri yeniden indirmez.

## 2. Yerel Makine Tarafı

Hücre çıktısında yazan komutu yerel terminalde çalıştırın:

```bash
bash colab/connect.sh https://XXXX.trycloudflare.com
```

Betik `/health` doğrulayıp `~/.config/opencode/opencode.jsonc` içindeki `colab` sağlayıcısını ve sunucudaki iki modeli (`qwen4`, `inkling`) otomatik günceller.

## 3. Projede Kullanım

Herhangi bir projenin `mihenk.json` dosyasında (C, C++, Rust, ESP32 vb.) şu alanları kullanın (`second_model` yazılmazsa da canlı sunucudan otomatik keşfedilir):

```json
{
  "model": "colab/qwen4",
  "model_parallel": "colab/qwen4",
  "second_model": "colab/inkling",
  "parallel": 2,
  "context": 262144,
  "context_parallel": 262144,
  "upstream_wait_minutes": 720
}
```

Başlatın (`--profile` verilmezse planlayıcı göreve göre `heavy`/`medium`/`light`/`review` seçer):

```bash
python3 mihenk.py run /proje/yolu --profile heavy --minutes 0 --sandbox
```

Hazır örnek ayar: `benchmark/kvstore/colab-hibrit.json` (`--config` ile verilir).

| | Qwen4-35B-A3B | Inkling 2 Mini |
|---|---|---|
| Dosya | `Qwen4-35B-A3B-NVFP4.basalt` (33 GB) | `Inkling-2-Mini-NVFP4-MX8.basalt` (18,3 GB) |
| KV / slot | int8 / 3 x 256K | fp8 / 2 x 256K |
| Karta yükleme (L4, 16 Aralık 2026) | 78-121 sn | 40-60 sn |
| Üretim hızı, tek istek | 75-89 jeton/sn | 74-80 jeton/sn |
| Kart belleği | 21,8 GB | 19,1 GB |

Inkling 2 Mini, Apache 2.0 lisansının yanında üreticisinin kullanım kurallarına da tabidir; kullanmadan önce model sayfasına bakın.
