# dns-triage-agent

A small DNS alert triage agent traced with Sentry Agent Tracing, built for the dev.to Sentry Agent Tracing Challenge.

It reads a synthetic DNS alert, investigates with three public-data tools (`resolve` over public DNS, `rdap` via rdap.org, `cert_history` via crt.sh), and calls `submit_verdict`. It runs on Claude Haiku over the API, or on a local model (Qwen3 1.7B) through `mlx_lm.server` on Apple Silicon.

All alerts in `triage/alerts.json` are made up and use public domains only.

## Run it

```bash
uv sync
echo "SENTRY_DSN=<your project DSN>" > .env
export ANTHROPIC_API_KEY=...            # for the Claude backend

# local model (Apple Silicon)
uv run mlx_lm.server --model Qwen/Qwen3-1.7B --port 8899

uv run python run.py --backend claude --runs 3 --tag v1
uv run python run.py --backend mlx    --runs 3 --tag v1
uv run python analyze.py v1
```

Flags: `--fixes` (v2: compact tool output, retry with short timeout, per-run cache), `--breaker` (v3: skip crt.sh for 5 minutes after it fails), `--no-thinking` (turn off Qwen3 thinking).

## What gets traced

- `gen_ai.chat`: every model call, auto-instrumented by Sentry's OpenAI and Anthropic integrations (tokens, model, latency)
- `gen_ai.execute_tool`: one manual span per tool call, with arguments, result and error status
- `gen_ai.invoke_agent`: one manual span per triage run, grouped into a Conversation per alert run

Every step is also written to `results/<tag>-<backend>-<ts>.jsonl` so the numbers can be checked without Sentry.

Write-up: https://dev.to/nishchaymahor/my-retry-fix-made-my-dns-triage-agent-twice-as-slow-and-the-traces-said-so-5hj
