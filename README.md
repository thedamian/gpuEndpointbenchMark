# gpuEndpointbenchMark

Benchmark Azure AI Foundry model endpoints with NVIDIA AIPerf.

## Run AIPerf with Azure CLI authentication

The AIPerf command accepts one bearer token for an entire run. Foundry tokens
are short-lived, so a 30-minute run can approach token expiry and a 60-minute
run can fail halfway through. The included wrapper avoids that problem by
running a local authentication proxy. The proxy caches an Azure CLI token and
refreshes it before it expires.

Prerequisites:

- Sign in with `az login`.
- Install AIPerf.
- Ensure the signed-in identity can invoke the target Foundry endpoint.
- Leave the Foundry endpoint base URL out of `endpoints.yaml` secrets; it may
  be stored as ordinary configuration. The wrapper does not need an API key.

Run AIPerf through the wrapper:

```bash
./scripts/run-aiperf-with-foundry-auth.sh \
  https://YOUR-RESOURCE.services.ai.azure.com/api/projects/YOUR-PROJECT/openai/v1 \
  aiperf profile \
  --model YOUR-DEPLOYMENT-NAME \
  --tokenizer YOUR-HUGGING-FACE-TOKENIZER \
  --endpoint-type chat \
  --streaming \
  --request-count 1
```

The wrapper adds `--url http://127.0.0.1:18080` for AIPerf. Any path AIPerf
appends, such as `/v1/chat/completions`, is sent relative to the target base
URL. AIPerf never receives an Azure token.

Use a different local port if 18080 is already in use:

```bash
FOUNDRY_PROXY_PORT=18081 \
  ./scripts/run-aiperf-with-foundry-auth.sh ENDPOINT aiperf profile ...
```

The environment variable names are:

- `FOUNDRY_PROXY_PORT`: local proxy port, default `18080`.
- `FOUNDRY_TOKEN_SCOPE`: token scope, default `https://ai.azure.com/.default`.
- `FOUNDRY_TOKEN_REFRESH_MARGIN_SECONDS`: refresh early by this many seconds,
  default `300`.

The proxy only listens on `127.0.0.1`. It uses
`az account get-access-token`; the laptop's Azure CLI sign-in is therefore the
only source of the access token.

## Important AIPerf timing notes

AgentX validates a benchmark only when `--benchmark-duration` is at least
900 seconds. The original `--scenario inferencex-agentx-mvp` lasts 1,800
seconds by default. The newer convenience preset, `--scenario agentx`, lasts
3,600 seconds. The proxy refreshes credentials throughout either duration.

The wrapper solves authentication expiry. It does not make a shortened AgentX
run valid and does not change AIPerf's scenario checks.
