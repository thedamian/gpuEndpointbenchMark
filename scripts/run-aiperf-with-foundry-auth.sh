#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 TARGET_URL COMMAND [ARGS...]" >&2
  echo "Example: $0 http://localhost:11434 aiperf profile --model gemma4:12b" >&2
  echo "Settings come from environment variables; see README.md." >&2
  exit 2
fi

command -v uv >/dev/null 2>&1 || {
  echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
}

target_url=$1
shift
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)

# WSL and Windows may share this folder, but cannot share an environment.
if [[ $(uname -s) == Linux ]]; then
  export UV_PROJECT_ENVIRONMENT=${UV_PROJECT_ENVIRONMENT:-.venv-linux}
fi

exec uv run --project "$project_dir" "$project_dir/scripts/foundry-auth-proxy.py" \
  --target-url "$target_url" -- "$@"
