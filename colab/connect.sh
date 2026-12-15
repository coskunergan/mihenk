#!/usr/bin/env bash
# Kullanim:
#   bash colab/connect.sh https://XXXX.trycloudflare.com
#
# Colab'daki qwen4_basalt_l4.ipynb (Hucre 2) ciktisindaki trycloudflare.com adresini
# ~/.config/opencode/opencode.jsonc dosyasindaki "colab" saglayicisina yazar ve
# /health uzerinden baglantiyi dogrular.

set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: bash $0 <https://XXXX.trycloudflare.com>"
  exit 1
fi

RAW_URL="$1"
URL="${RAW_URL%/}"
URL="${URL%/v1}"
BASE_URL="${URL}/v1"
CFG="$HOME/.config/opencode/opencode.jsonc"

echo ">>> Health check: ${URL}/health"
HEALTH="$(curl -fsS --max-time 15 "${URL}/health")"
echo "$HEALTH"
if ! echo "$HEALTH" | grep -qE '"loaded":\s*true'; then
  echo "ERROR: the server is not ready yet (loaded != true)."
  exit 1
fi

python3 - "$CFG" "$BASE_URL" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
base_url = sys.argv[2]
cfg_path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
providers = data.setdefault("providers", {})
colab = providers.setdefault("colab", {
    "name": "Colab L4 (Basalt)",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": {"baseURL": base_url, "apiKey": "yok"},
    "models": {
        "qwen4": {
            "name": "Colab L4 · Basalt-RTX40 · Qwen4 35B · 3x256K · NVFP4",
            "limit": {"context": 262144, "output": 32768},
        }
    },
})
colab.setdefault("settings", {})["baseURL"] = base_url
colab["settings"].setdefault("apiKey", "yok")
cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f">>> Updated: {cfg_path} -> {base_url}")
PY

echo ""
echo "Ready. To run any project on the Colab L4, put this in its mihenk.json:"
echo '  "model": "colab/qwen4", "model_parallel": "colab/qwen4", "parallel": 3, "context": 262144, "context_parallel": 262144'
echo '  ("parallel" must match SLOTS in the Colab cell: 3 or 2)'
echo "A mihenk 4.2 run that is waiting for the server picks this address up by itself."
