#!/usr/bin/env bash
# Kullanim:
#   bash colab/connect.sh https://XXXX.trycloudflare.com
#
# Colab'daki qwen4_basalt_l4.ipynb (Hucre 2) ciktisindaki trycloudflare.com adresini
# ~/.config/opencode/opencode.jsonc dosyasindaki "colab" saglayicisina yazar ve
# /health uzerinden baglantiyi dogrular. Sunucunun /v1/models listesindeki butun modeller (ornegin
# qwen4 ve inkling) saglayiciya eklenir; daha once yazilmis model ayarlarina dokunulmaz.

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
MODELS="$(curl -fsS --max-time 15 "${BASE_URL}/models" || echo '{}')"
COUNT="$(echo "$MODELS" | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("data") or []))' || echo 0)"
# with several models the server loads one only when it is asked for, so "loaded" may be false on a ready server
if [ "$COUNT" -lt 2 ] && ! echo "$HEALTH" | grep -qE '"loaded":\s*true'; then
  echo "ERROR: the server is not ready yet (loaded != true)."
  exit 1
fi

python3 - "$CFG" "$BASE_URL" "$MODELS" <<'PY'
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
for row in json.loads(sys.argv[3]).get("data") or []:
    name = row.get("id")
    if name and name not in colab.setdefault("models", {}):
        colab["models"][name] = {"name": f"Colab L4 · Basalt-RTX40 · {name}",
                                 "limit": {"context": 262144, "output": 32768}}
        print(f">>> Model added: colab/{name}")
cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f">>> Updated: {cfg_path} -> {base_url}")
PY

echo ""
echo "Ready. To run any project on the Colab L4, put this in its mihenk.json:"
echo '  "model": "colab/qwen4", "model_parallel": "colab/qwen4", "parallel": 3, "context": 262144, "context_parallel": 262144'
echo '  ("parallel" must match SLOTS in the Colab cell: 3 or 2)'
if [ "$COUNT" -gt 1 ]; then
  echo '  Two models: both models are picked up automatically (or set "second_model": "colab/inkling" in mihenk.json)'
fi
echo "A mihenk 4.2 run that is waiting for the server picks this address up by itself."
