# Google Colab L4 server setup (one cell · Basalt-RTX40 · Qwen4 + Inkling 2 Mini)

This folder holds what you need to run Mihenk with two models (**Qwen4-35B-A3B** + **Inkling 2 Mini**) on `Basalt-RTX40 v0.3.10` on a Google Colab **NVIDIA L4 (24 GB)** GPU.

Every Mihenk profile except `single` (`heavy`, `medium`, `light`, `review`) needs two models. In `heavy` both models write tests and solutions, test each other's code and choose the result together.

## 1. Colab side (one cell, no terminal needed)

1. Open the notebook in Colab:
   - **NVIDIA L4 (24 GB, two models):** https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_inkling_basalt_l4.ipynb
2. Choose an **L4** GPU under **Runtime → Change runtime type** and connect.
3. Run the notebook's **single code cell**. In order, it:
   - downloads what is missing: `Basalt-RTX40 v0.3.10`, the Python dependencies, `cloudflared`, `Qwen4-35B-A3B-NVFP4.basalt` (33 GB) and `Inkling-2-Mini-NVFP4-MX8.basalt` (18.3 GB);
   - starts both models on the Basalt server;
   - opens a Cloudflare tunnel, checks it with a live `"OK"` request and prints the one-line command to run on your machine. The address is also written to `/content/tunnel_url.txt`; if you cannot see it in the output, run `cat /content/tunnel_url.txt` in the Colab terminal.
4. **Do not stop** the cell: if the tunnel drops, it opens a new one by itself. Running the cell again in the same L4 session does not download the models again.

## 2. Local machine side

Run the command printed by the cell in a local terminal:

```bash
bash colab/connect.sh https://XXXX.trycloudflare.com
```

The script checks `/health`, then updates the `colab` provider in `~/.config/opencode/opencode.jsonc` with the two models on the server (`qwen4`, `inkling`).

## 3. Using it in a project

In any project's `mihenk.json` (C, C++, Rust, ESP32 and so on) use these fields (if `second_model` is left out, it is discovered from the live server):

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

Start it (without `--profile` the planner picks `heavy`, `medium`, `light` or `review` for the task):

```bash
python3 mihenk.py run /path/to/project --profile heavy --minutes 0 --sandbox
```

A ready example configuration: `benchmark/kvstore/colab-hibrit.json` (pass it with `--config`).

| | Qwen4-35B-A3B | Inkling 2 Mini |
|---|---|---|
| File | `Qwen4-35B-A3B-NVFP4.basalt` (33 GB) | `Inkling-2-Mini-NVFP4-MX8.basalt` (18.3 GB) |
| KV / slots | int8 / 3 × 256K | fp8 / 2 × 256K |
| Load time (L4, 16 December 2026) | 78–121 s | 40–60 s |
| Generation speed, one request | 75–89 tokens/s | 74–80 tokens/s |
| GPU memory | 21.8 GB | 19.1 GB |

Besides its Apache 2.0 license, Inkling 2 Mini is subject to its maker's usage policy; check the model page before using it.
