# gpuEndpointbenchMark

Benchmark local LLM servers, hosted APIs such as OpenRouter, and Azure AI
Foundry endpoints with NVIDIA AIPerf.

AIPerf runs behind a small local proxy that supplies the endpoint's
credentials, so every kind of endpoint is run the same way and AIPerf never
holds a key or token.

> **Windows: WSL is not required.** AIPerf and the proxy run natively. The
> examples below are for PowerShell; see [Linux, macOS, and WSL](#linux-macos-and-wsl)
> for the others.

| Endpoint | API key you give | What the proxy sends |
| --- | --- | --- |
| Local or self-hosted | nothing, or `none` | no credentials |
| Local, self-hosted, or hosted API (OpenRouter) | a key | `Authorization: Bearer KEY` |
| Foundry | a key | `api-key: KEY` (managed compute: `Authorization: Bearer KEY`) |
| Foundry | nothing | an Entra token from `az`, renewed during the run |

An explicit `none` always means no credentials, on any endpoint.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then in
this folder:

```powershell
uv sync
```

This installs AIPerf, and a suitable Python if you do not have one. Windows was
tested on ARM64.

## Running

```powershell
uv run scripts/foundry-auth-proxy.py --target-url TARGET_URL -- aiperf profile ...
```

Do not pass AIPerf's `--url` or `-u`; the proxy adds its own. Without a command
after `--`, the proxy keeps running for use by any other client. Results go to
AIPerf's `artifacts` folder.

### Local: Ollama, no key

```powershell
ollama pull gemma4:12b
```

```powershell
uv run scripts/foundry-auth-proxy.py --target-url http://localhost:11434 -- `
  aiperf profile --model gemma4:12b --tokenizer google/gemma-4-12B-it `
  --endpoint-type chat --streaming --use-legacy-max-tokens `
  --synthetic-input-tokens-mean 128 --output-tokens-mean 64 `
  --request-count 10 --concurrency 1
```

`--use-legacy-max-tokens` matters: without it Ollama ignores AIPerf's output
limit, and each response runs until the model stops by itself.

Adding `--api-key none` or setting `ENDPOINT_API_KEY` to `none` does the same as
giving no key.

### Foundry with an API key

```powershell
$env:ENDPOINT_API_KEY = 'YOUR-KEY'
uv run scripts/foundry-auth-proxy.py --target-url https://YOUR-RESOURCE.services.ai.azure.com -- `
  aiperf profile --model google--gemma-4-26b-a4b-it --tokenizer google/gemma-4-26B-A4B-it `
  --endpoint-type chat --streaming --request-count 10
```

`--model` is your deployment name. `--api-key KEY` in the AIPerf command also
works; the proxy takes it out before starting AIPerf, but the key is then
visible in the process list.

### Foundry without keys (Entra ID or managed identity)

Use this when the endpoint has API keys disabled. Sign in once:

- On your own machine: `az login`.
- On an Azure VM with a managed identity: `az login --identity` (add
  `--client-id ID` for a user-assigned identity). Leave `FOUNDRY_TENANT` unset.

The identity needs a role that allows inference on the resource, such as
Cognitive Services OpenAI User or Cognitive Services User. Owner or Contributor
alone is not enough. Then run without a key:

```powershell
Remove-Item Env:ENDPOINT_API_KEY -ErrorAction Ignore
uv run scripts/foundry-auth-proxy.py --target-url https://YOUR-RESOURCE.services.ai.azure.com -- `
  aiperf profile --model google--gemma-4-26b-a4b-it --tokenizer google/gemma-4-26B-A4B-it `
  --endpoint-type chat --streaming --request-count 10
```

Token handling during the run:

- The first token is fetched before AIPerf starts, so a sign-in problem stops
  the run immediately.
- Renewal happens in the background before expiry. `az` can take several
  seconds, and no measured request waits for it while a token is still valid.
- If renewal fails, the current token stays in use while the proxy retries.
- If the endpoint answers 401, the proxy asks `az` again and replays the request
  once when that gives a different token.
- The Azure CLI's own auto-upgrade is disabled for these calls. Otherwise it can
  replace the CLI in the middle of a run.

### OpenRouter and other hosted APIs

```powershell
$env:ENDPOINT_API_KEY = 'YOUR-KEY'
uv run scripts/foundry-auth-proxy.py --target-url https://openrouter.ai/api/v1 -- `
  aiperf profile --model VENDOR/MODEL --tokenizer HUGGING-FACE-TOKENIZER `
  --endpoint-type chat --streaming --request-count 10
```

### Linux, macOS, and WSL

The wrapper runs the same thing through uv. Set `ENDPOINT_API_KEY` with `export`
where a key is needed.

```bash
./scripts/run-aiperf-with-foundry-auth.sh http://localhost:11434 \
  aiperf profile --model gemma4:12b --tokenizer google/gemma-4-12B-it \
  --endpoint-type chat --streaming --use-legacy-max-tokens \
  --synthetic-input-tokens-mean 128 --output-tokens-mean 64 \
  --request-count 10 --concurrency 1
```

In WSL, `localhost` may not reach an Ollama running on Windows. Run from
PowerShell instead, or use WSL mirrored networking.

## Supported target URLs

Paste the base URL or the full URL shown in the Foundry portal.

| Target URL | Token scope |
| --- | --- |
| `http://localhost:PORT` or `http://localhost:PORT/v1` | |
| `https://openrouter.ai/api/v1` | |
| `https://R.openai.azure.com` or `.../openai/v1` | `https://ai.azure.com/.default` |
| `https://R.services.ai.azure.com` or `.../openai/v1` | `https://ai.azure.com/.default` |
| `https://R.services.ai.azure.com/api/projects/P` or `.../openai/v1` | `https://ai.azure.com/.default` |
| `https://R.services.ai.azure.com/models?api-version=...` | `https://cognitiveservices.azure.com/.default` |
| `https://R.openai.azure.com/openai/deployments/D?api-version=...` | `https://cognitiveservices.azure.com/.default` |
| `https://E.REGION.inference.ml.azure.com` or `.../score` | `https://ml.azure.com/.default` |

`R.cognitiveservices.azure.com` and the `.azure.us` equivalents work the same
way; US Government needs `FOUNDRY_TOKEN_SCOPE` set. A custom domain or API
Management gateway is not recognized as Foundry, so a token is sent there only
with `ENDPOINT_AUTH` set to `azure-cli`.

## Settings

Each variable has an equivalent proxy option; see
`uv run scripts/foundry-auth-proxy.py --help`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ENDPOINT_API_KEY` | | API key, or `none` |
| `ENDPOINT_AUTH` | `auto` | `auto`, `none`, `api-key`, or `azure-cli` |
| `ENDPOINT_API_KEY_HEADER` | `auto` | `auto`, `api-key`, or `bearer` |
| `ENDPOINT_TIMEOUT_SECONDS` | `600` | Longest silence allowed from the endpoint |
| `FOUNDRY_PROXY_PORT` | `18080` | Local port; `0` picks a free one |
| `FOUNDRY_TOKEN_SCOPE` | by URL | Overrides the token scope above |
| `FOUNDRY_TENANT` | | Entra tenant, if not the `az` default |
| `FOUNDRY_TOKEN_REFRESH_MARGIN_SECONDS` | `300` | Start renewing this early |

The proxy only listens on `127.0.0.1`. While it runs, any local process can use
the endpoint through it.

## Tests

```powershell
uv run python -m unittest discover tests
```

## Important AIPerf timing notes

AgentX validates a benchmark only when `--benchmark-duration` is at least
900 seconds. The original `--scenario inferencex-agentx-mvp` lasts 1,800
seconds by default. The newer convenience preset, `--scenario agentx`, lasts
3,600 seconds. The proxy refreshes credentials throughout either duration.

The proxy solves authentication expiry. It does not make a shortened AgentX run
valid and does not change AIPerf's scenario checks.
