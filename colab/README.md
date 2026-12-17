# Google Colab L4 Sunucu Kurulumu (Tek Hücre · Basalt-RTX40 + Qwen4-35B-A3B)

Bu klasör, Mihenk'i Google Colab üzerindeki bir **NVIDIA L4 (24 GB)** GPU ile `Basalt-RTX40 v0.3.10` (`kv=int8`, `3 × 256K` bağlam, `spec=8`) üzerinden **tek tıkla** çalıştırmak için gereken dosyaları içerir.

## 1. Colab Tarafı (Tek Hücre — Terminal Gerekmez)

Kullanacağınız GPU'ya göre defteri doğrudan Colab'da açın:
- **NVIDIA L4 (24 GB · Basalt-RTX40 v0.3.10):** https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_basalt_l4.ipynb
- **NVIDIA G4 (RTX PRO 6000 Blackwell 96 GB · Basalt v0.7.3):** https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_basalt_g4.ipynb

1. **Runtime → Change runtime type** bölümünden ilgili GPU'yu (**L4** veya **G4**) seçip bağlanın.
2. Defterdeki **tek kod hücresini** çalıştırın. Hücre sırayla:
   - Eksikse `Basalt-RTX40 v0.3.10`, Python bağımlılıkları, `cloudflared` ve `Qwen4-35B-A3B-NVFP4.basalt` (33 GB) dosyasını indirir,
   - `basalt_config.json` (`kv=int8`, `max-context=262144`, `max-running=SLOTS`, varsayılan 3) ile sunucuyu `--allowed-host .trycloudflare.com` açarak başlatır,
   - Cloudflare tünelini kurar, canlı `"OK"` doğrulamasını kendisi yapar ve ekrana kopyalanacak tünel adresini + tek satırlık yerel komutu basar. Adres ayrıca `/content/tunnel_url.txt` dosyasına yazılır; çıktıda göremezseniz Colab Terminal'inde `cat /content/tunnel_url.txt` yeterlidir.
   - Hücre bir Python hücresidir: kabuk betiğini `/content/mihenk_server.sh` olarak yazar ve çıktısını geldiği anda gösterir (önceki `%%bash` hücresi bitmeyen döngü yüzünden çıktı göstermiyordu).
   - Hücrenin başındaki `SLOTS = 3` paralel istek sayısıdır. Bellek yetmezse `2` yapın ve `mihenk.json` içinde `"parallel"` değerini aynı sayıya ayarlayın (Mihenk, sunucu daha az slot bildirirse kendiliğinden ona iner).
3. Hücreyi **durdurmayın**; tünel kopsa bile 35 sn sonra otomatik yeni tünel açar. Aynı L4 oturumunda hücreyi tekrar çalıştırırsanız 33 GB modeli yeniden indirmez.

## 2. Yerel Makine Tarafı

Hücre çıktısında yazan komutu yerel terminalde çalıştırın:

```bash
bash colab/connect.sh https://XXXX.trycloudflare.com
```

Betik `/health` doğrulayıp `~/.config/opencode/opencode.jsonc` içindeki `colab` sağlayıcısını otomatik günceller.

## 3. Projede Kullanım

Herhangi bir projenin `mihenk.json` dosyasında (C, C++, Rust, ESP32 vb.) şu alanları kullanın:

```json
{
  "model": "colab/qwen4",
  "model_parallel": "colab/qwen4",
  "parallel": 3,
  "context": 262144,
  "context_parallel": 262144
}
```

Tek modelli kurulumda yalnızca `--profile single` (ham tek ajan kıyaslaması) çalışır; `heavy`, `medium`, `light` ve `review` profilleri için aşağıdaki iki modelli kurulumu kullanın:

```bash
python3 mihenk.py run /proje/yolu --profile single --minutes 0 --sandbox
```

## 4. İki model (standart Mihenk: `heavy`, `medium`, `light`, `review`)

Mihenk 4.7'de `single` dışındaki tüm profiller iki modelle (ör. Qwen4 + Inkling 2 Mini) çalışır. `heavy` profilinde iki model de test ve çözüm yazar, birbirinin kodunu sınar ve sonucu birlikte seçer.

1. Defteri açıp L4 ile tek hücresini çalıştırın: https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_inkling_basalt_l4.ipynb
2. Hücrenin yazdığı adresi bağlayın. `connect.sh` iki modeli de OpenCode ayarına ekler:
   ```bash
   bash colab/connect.sh https://XXXX.trycloudflare.com
   ```
3. `mihenk.json` içine ikinci modeli ekleyin (eklemezseniz de canlı sunucudan otomatik keşfedilir):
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
4. Başlatın (`--profile` verilmezse planlayıcı göreve göre `heavy`/`medium`/`light`/`review` seçer):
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
