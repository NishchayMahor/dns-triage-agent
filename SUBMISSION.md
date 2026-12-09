---
title: My retry fix made my DNS triage agent twice as slow, and the traces said so
published: false
tags: devchallenge, sentrychallenge, ai, python
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).*

## What I Built

A small agent that triages DNS security alerts. You give it an alert like "41 workstations queried 30 random-looking domains and most came back NXDOMAIN" and it investigates with three tools before it calls a verdict:

- `resolve`: a live DNS lookup over public resolvers
- `rdap`: registration data (who registered the domain, and when)
- `cert_history`: Certificate Transparency history from crt.sh

Then it calls `submit_verdict` with benign, suspicious or malicious, a confidence and a reason.

I ran the same agent on two engines:

- **Claude Haiku 5.5** over the API
- **Qwen3 1.7B running locally on my MacBook** through `mlx_lm.server`, which speaks the OpenAI API

The alerts are 8 synthetic cases I wrote using public domains: CI traffic to GitHub, a DGA-looking burst, DNS tunneling under long hex labels, a lookalike phishing domain, Microsoft login traffic, a crypto mining pool, a web server suddenly talking to the Telegram API, and an ngrok tunnel. Every alert ran 3 times on each engine, so I could see whether the agent agrees with itself.

## Demo

TODO: 60 second screen recording. Terminal run on the left, the same run showing up in Sentry's Conversations view on the right.

## Code

TODO: repo link (going public after the post is ready).

The whole thing is about 400 lines of Python: `triage/agent.py` (the loop and the spans), `triage/tools.py` (the tools), `run.py` and `analyze.py`.

## How I Traced My Agent with Sentry

Sentry's Python SDK (3.0.2) already instruments the OpenAI and Anthropic clients, so every model call shows up as a `gen_ai.chat` span with the model name and token counts without me doing anything. That includes the local model, because my client is just the OpenAI SDK pointed at `localhost`.

I wrote my own loop instead of using a framework, so I added the other two span types by hand:

```python
with sentry_sdk.start_span(name="invoke_agent dns-triage", attributes={
        "sentry.op": "gen_ai.invoke_agent",
        "gen_ai.agent.name": "dns-triage",
        "gen_ai.request.model": backend.model}) as agent_span:
    ...
    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes={
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": raw_args}) as tspan:
        out, ok = run_tool(name, args)
        tspan.set_attribute("gen_ai.tool.call.result", out[:2000])
        if not ok:
            tspan.status = "error"
```

Two more lines made it a lot more useful:

- `set_conversation_id(f"{alert_id}-{model}-{run}")` groups each triage into one Conversation. Sentry gave each one a readable title on its own, like "Web Server Periodic HTTPS Connections to Telegram".
- A `LoggingIntegration` at WARNING level, so every failed tool call also lands as a log line next to its trace.

Each version of the agent ran under its own `environment` (v1, v2, v3), so I could compare them side by side in Sentry.

## What the Traces Showed

### v1: the baseline

| | Claude Haiku | Qwen3 1.7B (local) |
|---|---|---|
| Median run time | 11.0 s | 136.9 s |
| Time spent in model calls | 38% | 95% |
| Median input tokens per run | 5,502 | 4,802 |
| Max input tokens in one run | 20,773 | 31,230 |
| Identical tool calls repeated | 6 of 139 | 0 of 99 |
| Alerts where the 3 runs disagreed | 2 of 8 | 2 of 8 |

Three things jumped out.

**1. One tool was eating the run.** On Claude, 62% of wall time was tool time, and almost all of it was `cert_history`. The `execute_tool cert_history` spans failed 22 times out of 35 (crt.sh kept returning 502s), and the slow ones sat at the 30 second timeout. In the trace view you can see a tiny `chat` span, then a 30 second red bar.

**2. Claude retried the exact call that just failed.** 6 tool calls were byte-for-byte repeats of an earlier call in the same run, and 5 of those were repeats of a `cert_history` call that had just failed. The model saw the error, decided it was transient, and asked again.

**3. Raw tool output blew up the context.** When crt.sh did answer, it answered with everything. One run pulled in 20k characters of certificate JSON for `ngrok-free.app`, and the next `chat` span's input tokens jumped to over 20k. RDAP was the same in a smaller way: about 2,500 characters of vCard to get a creation date and a registrar.

On the local model the picture was different. The tools were fine. The model was the bottleneck: Qwen3 thinks before it answers, and it produced about 1,900 output tokens per run, most of them reasoning. That is why a single `chat` span was often over 60 seconds. It also got two alerts plainly wrong in all three runs: it called the crypto mining pool benign and the GitHub CI traffic suspicious.

### v2: the fixes, and the one that backfired

Based on the traces I changed four things:

1. `cert_history` got an 8 second timeout, one retry, and returns a summary (count, first and last seen, 10 sample names) instead of the raw dump. If it still fails, it says so plainly: "crt.sh is not answering. Do not retry; decide with the other evidence."
2. `rdap` returns only the fields the agent uses.
3. A per-run cache, so an identical tool call never hits the network twice.
4. On the local model, thinking turned off.

| | Claude v1 | Claude v2 | Qwen v1 | Qwen v2 (no thinking) |
|---|---|---|---|---|
| Median run time | 11.0 s | **22.5 s** | 136.9 s | 37.5 s |
| Median input tokens | 5,502 | 2,560 | 4,802 | 3,938 |
| Max input tokens | 20,773 | 4,072 | 31,230 | 6,536 |
| Repeated tool calls | 6 | 0 | 0 | 0 |
| Alerts where runs disagreed | 2 of 8 | 0 of 8 | 2 of 8 | 4 of 8 |

The token fix worked: median input tokens per run dropped by more than half and the worst case went from 20k to 4k. The repeats went to zero. And Claude stopped flip-flopping: all 8 alerts got the same verdict in all 3 runs.

But the median Claude run got **twice as slow**. The trace explained it right away. During the v2 run crt.sh was down hard (26 of 28 calls failed), and my "sensible" retry meant a typical `cert_history` span now waited out an 8 second timeout, retried, and waited out another one: 16.7 seconds at p50 before it gave up. Nearly every run paid that, because each run is a fresh agent that does not know crt.sh was down 30 seconds ago.

Turning off thinking on Qwen was a different trade. It made the local agent 3.6x faster, but it got worse at the job. It called the DNS tunneling alert and the phishing lookalike benign, its verdicts disagreed across runs on 4 of 8 alerts, and it answered in prose instead of calling a tool 20 times, so the loop had to nudge it back. The `chat` spans got short, and the conversations got sloppy.

### v3: a circuit breaker

The fix for the slow tool was not a better retry. It was remembering. Once crt.sh fails, the tool skips it for 5 minutes and tells the agent it was skipped, so only the first run pays the timeout.

TODO: v3 table (Claude with breaker; Qwen with breaker and thinking back on).

## Traces and Screenshots

TODO screenshots:
1. A v1 trace waterfall: short `chat` spans next to the 30 second red `execute_tool cert_history` span.
2. The Conversations list: titles, tokens and cost per triage, with Qwen at $0.
3. A v2 trace with the 16.7 second retry pattern.
4. A v3 trace where `cert_history` is skipped in milliseconds.
5. A Qwen v1 trace with a 60 second `chat` span from thinking tokens.

## Bonus

- **Wasted tokens:** raw crt.sh and RDAP output were the biggest token cost on both engines. Summarizing them inside the tool cut median input tokens by 53% on Claude.
- **Broken tool calls:** 22 of 35 `cert_history` calls failed in v1, and 6 failed calls were retried verbatim. The failures were silent from the agent's point of view until I gave the error a clear "do not retry" message.
- **Conversations:** one conversation per alert run made it easy to line up the 3 runs of the same alert and see where the verdicts split.

One thing I did not expect: Sentry shows $0 for every local Qwen run, because it prices models by name and a local model has no price. For a laptop that is honest enough, but it means the cost column only compares the hosted runs.
