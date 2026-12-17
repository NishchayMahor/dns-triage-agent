# dns-triage-agent

An LLM agent that triages DNS security alerts and is fully traced with [Sentry Agent Tracing](https://docs.sentry.io/product/insights/ai/agents/).

You give it an alert such as *"41 workstations queried 30 random-looking domains and most came back NXDOMAIN"*. It gathers evidence with three public-data tools and returns a verdict: **benign**, **suspicious** or **malicious**, with a confidence and a reason.

It runs on a hosted model (Claude Haiku over the Anthropic API) or on a local model (Qwen3 1.7B through `mlx_lm.server` on Apple Silicon). Both use the same agent loop and tools, and both are traced the same way.

![Agent runs, tool calls and cost in Sentry](docs/images/0-agents-overview.jpg)

## Features

- **Three evidence tools, public data only**
  - `resolve`: live DNS lookup over public resolvers (1.1.1.1, 8.8.8.8) with dnspython
  - `rdap`: domain registration data from rdap.org (created, expires, registrar, status)
  - `cert_history`: Certificate Transparency history from crt.sh
- **Two engines, one loop:** an Anthropic backend and any OpenAI-compatible server (local MLX by default)
- **Full tracing:** an agent span per run, a tool span per call, and model spans from Sentry's built-in integrations. Each alert run is grouped into one Sentry Conversation.
- **Resilience options you can turn on one at a time:** compact tool output, a short-timeout retry, a per-run cache, and a circuit breaker for a flaky upstream
- **Local results log:** every model call and tool call is also written to JSONL, so you can check the numbers without Sentry

## Quick start

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/NishchayMahor/dns-triage-agent.git
cd dns-triage-agent
uv sync

echo "SENTRY_DSN=<your Sentry project DSN>" > .env
export ANTHROPIC_API_KEY=<your key>     # only for the Claude backend

uv run python run.py --backend claude --runs 1 --alerts A7,A4 --fixes --breaker
```

For the local backend (Apple Silicon), start the model server first:

```bash
uv run mlx_lm.server --model Qwen/Qwen3-1.7B --port 8899 \
  --prompt-cache-size 2 --decode-concurrency 1 --prompt-concurrency 1
uv run python run.py --backend mlx --runs 3
```

The cache and concurrency flags keep memory use low. Without them, long runs on a 24 GB Mac ran out of GPU memory.

## Usage

```
run.py [--backend {claude,mlx}] [--runs N] [--alerts A1,A2,...] [--tag NAME]
       [--fixes] [--breaker] [--no-thinking] [--sentry-test-error]
```

| Flag | What it does |
|---|---|
| `--backend` | `claude` (Claude Haiku, default) or `mlx` (local Qwen3 1.7B on `localhost:8899`) |
| `--runs` | How many times to run each alert (repeats show whether the agent agrees with itself) |
| `--alerts` | Comma-separated alert IDs from `triage/alerts.json` (default: all 8) |
| `--tag` | Name of the run. Used as the Sentry environment and release, and in the results file name |
| `--fixes` | Compact tool output, 8 s timeout with one retry, per-run cache of identical tool calls |
| `--breaker` | Circuit breaker: after crt.sh fails, skip it for 5 minutes and tell the agent it was skipped |
| `--no-thinking` | Turn off Qwen3 thinking on the local backend |
| `--sentry-test-error` | Send one test error to check the Sentry setup |

Compare runs by tag:

```bash
uv run python analyze.py v3
```

`analyze.py` prints, for each backend:
- run time (median and p95) and the split between model time and tool time
- tokens per run
- repeated tool calls
- per-tool error rates and latency
- verdicts by alert, and how many alerts got different verdicts across runs

## How it is traced

| Span | Source | What it carries |
|---|---|---|
| `gen_ai.invoke_agent` | manual, one per triage run | agent name, model, alert ID, step count, verdict |
| `gen_ai.execute_tool` | manual, one per tool call | arguments, result (first 2,000 chars), error status, cache hit |
| `gen_ai.chat` | automatic (Sentry's OpenAI and Anthropic integrations) | model, input and output tokens, latency |

`set_conversation_id(f"{alert}-{model}-{run}")` groups each triage into one Conversation. Failed tool calls are also logged at WARNING level through `LoggingIntegration`, so they show up next to their trace.

## Results

8 synthetic alerts, each run 3 times per engine. Median run time on Claude Haiku:

| Version | Change | Median run | p95 | Share of time in tools |
|---|---|---|---|---|
| v1 | baseline | 11.0 s | 42.8 s | 62% |
| v2 | `--fixes` | 22.5 s | 40.6 s | 75% |
| v3 | `--fixes --breaker` | **5.8 s** | 14.0 s | 20% |

- **Smaller tool output:** v2 more than halved the median input tokens per run (5,502 to 2,560). The worst run went from 20.8k tokens to 4.1k.
- **The retry backfired:** crt.sh was down during v2, so every failed lookup waited out two 8 s timeouts (16.7 s at p50).
- **The circuit breaker fixed it:** v3 skips the lookup in under a millisecond after the first failure.

| v1: a 30 s failing lookup, then a retry | v3: the breaker skips the lookup |
|---|---|
| ![v1 trace](docs/images/1-v1-cert-history-30s.jpg) | ![v3 trace](docs/images/4-v3-breaker-skip.jpg) |

On the local model, the tool fixes cut the median run from 136.9 s to 101.9 s and the worst-case context from 31k tokens to 7k. Turning thinking off made it 3.6x faster but less accurate.

A 53-second walkthrough is in [`docs/demo.mp4`](docs/demo.mp4).

## Project layout

```
triage/agent.py     agent loop, backends, Sentry spans
triage/tools.py     resolve, rdap, cert_history (+ compact and circuit-breaker variants)
triage/alerts.json  8 synthetic alerts on public domains
run.py              command-line runner, Sentry setup, JSONL results
analyze.py          run comparison by tag
results/            raw JSONL from the runs in the table above
docs/               screenshots and demo video
```

## Notes

- All alerts are synthetic and use public domains only. Internal IP addresses in them are made up.
- The verdicts come from a model and are not a substitute for an analyst. Use them to rank alerts, not to block traffic automatically.
- crt.sh is a free public service that is often slow or down. Use `--breaker` for repeated runs.
- Sentry shows a cost of $0 for local models, because it prices models by name.

## License

[MIT](LICENSE)
