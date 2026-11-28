#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 TARGET_URL COMMAND [ARGS...]" >&2
  echo "Example: $0 https://example.openai.azure.com/openai/v1 aiperf profile --model MODEL" >&2
  exit 2
fi

target_url=$1
shift

proxy_port=${FOUNDRY_PROXY_PORT:-18080}
token_scope=${FOUNDRY_TOKEN_SCOPE:-https://ai.azure.com/.default}
refresh_margin=${FOUNDRY_TOKEN_REFRESH_MARGIN_SECONDS:-300}
proxy_url="http://127.0.0.1:${proxy_port}"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

for arg in "$@"; do
  if [[ $arg == --url || $arg == --url=* || \
        $arg == --api-key || $arg == --api-key=* || $arg == -u ]]; then
    echo "Do not pass --url, -u, or --api-key; the wrapper supplies a localhost proxy URL." >&2
    exit 2
  fi
done

command -v az >/dev/null 2>&1 || {
  echo "Azure CLI (`az`) is required. Install it and run `az login`." >&2
  exit 1
}
command -v curl >/dev/null 2>&1 || {
  echo "curl is required to verify the local proxy." >&2
  exit 1
}

python3 "$script_dir/foundry-auth-proxy.py" \
  --target-url "$target_url" \
  --listen-port "$proxy_port" \
  --scope "$token_scope" \
  --refresh-margin-seconds "$refresh_margin" &
proxy_pid=$!

cleanup() {
  kill "$proxy_pid" 2>/dev/null || true
  wait "$proxy_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in {1..50}; do
  if curl --silent --fail --max-time 1 \
    "$proxy_url/__proxy_health" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$proxy_pid" 2>/dev/null; then
    wait "$proxy_pid"
    echo "Foundry authentication proxy failed to start." >&2
    exit 1
  fi
  sleep 0.1
done

if ! curl --silent --fail --max-time 1 \
  "$proxy_url/__proxy_health" >/dev/null 2>&1; then
  echo "Timed out waiting for the Foundry authentication proxy." >&2
  exit 1
fi

"$@" --url "$proxy_url"
