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

I picked DNS because I have done this kind of triage by hand at work. It is the same three lookups every time, then a judgment call, which makes it a good fit for a small agent and an easy thing to check when the agent gets it wrong.

I ran the same agent on two engines:

- **Claude Haiku 5.5** over the API
- **Qwen3 1.7B running locally on my MacBook** through `mlx_lm.server`, which speaks the OpenAI API

The alerts are 8 synthetic cases I wrote using public domains: CI traffic to GitHub, a DGA-looking burst, DNS tunneling under long hex labels, a lookalike phishing domain, Microsoft login traffic, a crypto mining pool, a web server suddenly talking to the Telegram API, and an ngrok tunnel. Every alert ran 3 times on each engine, so I could see whether the agent agrees with itself.

## Demo

TODO: embed link for demo/dns-triage-demo.mp4 (53 s, narrated). Upload it (YouTube unlisted works with dev.to's `{% youtube %}` tag) and paste the link here.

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

| | Claude v1 | Claude v2 | Claude v3 |
|---|---|---|---|
| Median run time | 11.0 s | 22.5 s | **5.8 s** |
| p95 run time | 42.8 s | 40.6 s | 14.0 s |
| Share of time in tools | 62% | 75% | 20% |
| Median input tokens | 5,502 | 2,560 | 2,782 |
| Alerts where runs disagreed | 2 of 8 | 0 of 8 | 1 of 8 |

crt.sh was still down for the whole v3 run (31 of 34 calls failed or were skipped), and it no longer mattered: the median `cert_history` span took 0.00 seconds, because it was skipped. Only 4 of 34 calls took longer than a second. The median run went from 22.5 seconds to 5.8, about half of the v1 baseline, and now 80% of the time is the model thinking, which is where I want it.

One more thing the traces showed: even with "do not retry" in the tool result, Claude still asked for `cert_history` again 6 times. Those calls now show up as 0 ms spans with `tool.cache_hit = true`, so they cost nothing, but it is a good reminder that a polite message in a tool result is a hint, not a guarantee. The cache is what actually enforced it.

For the local model I turned thinking back on and kept the tool fixes:

| | Qwen v1 | Qwen v2 (no thinking) | Qwen v3 (thinking + fixes) |
|---|---|---|---|
| Median run time | 136.9 s | 37.5 s | 101.9 s |
| Max input tokens in one run | 31,230 | 6,536 | 7,298 |
| Turns with no tool call | 1 | 20 | 2 |
| Alerts where runs disagreed | 2 of 8 | 4 of 8 | 2 of 8 |

It is 26% faster than v1, purely from smaller tool results, and the worst-case context dropped from 31k tokens to 7k. It now calls the tunneling alert malicious in all 3 runs (v1 said suspicious), and it mostly stopped flagging the GitHub CI traffic (benign in 2 of 3 runs, v1 said suspicious every time). It still thinks a server resolving a crypto mining pool every 30 seconds overnight is benign, in all 3 runs. 97% of its time is model time, so on this laptop the only real lever left is the model itself.

### The crash I only found because of Sentry

Halfway through the first local v3 run, `mlx_lm.server` ran out of GPU memory (a Metal "Insufficient Memory" error) and every request after that came back as a 404. My script was running unattended and the terminal output got swallowed. Sentry did not miss it: all the dead runs were grouped into a single issue, `NotFoundError: Error code: 404`, with 21 events, each one linked to the trace of the run that died. Restarting the server with a capped prompt cache (`--prompt-cache-size 2`) fixed it, and the rerun finished all 24 runs.

## Traces and Screenshots

(Images live in `screenshots/` in the repo. Upload each one into the dev.to editor before publishing.)

![Agents overview](screenshots/0-agents-overview.jpg)
The Agents page for the project: 175 agent runs, 754 tool calls, and $0.07 of Claude spend across every run in this post. The pink slices in the tool chart are `cert_history`.

![v1: a 30 second failed cert_history call](screenshots/1-v1-cert-history-30s.jpg)
v1, the Telegram alert on Claude. `cert_history` hangs for 30.34 s and fails, and the agent calls it again right after. The whole triage takes 38.7 s.

![Conversations list](screenshots/2-conversations.jpg)
One conversation per alert run. Sentry writes the titles itself, and the cost column is empty for the local Qwen runs.

![v2: the retry costs 16.7 seconds](screenshots/3-v2-retry-16s.jpg)
Same alert in v2. The retry turns the failure into two 8 s timeouts (16.67 s), and the output tells the model not to retry. It listens, so the run drops to 22.3 s, but the wait is still there.

![v3: the breaker skips the call](screenshots/4-v3-breaker-skip.jpg)
Same alert in v3. crt.sh already failed a few minutes earlier, so the breaker skips the call in 0.3 ms. The run takes 5.6 s.

![Qwen v1: a one minute chat span](screenshots/5-qwen-v1-thinking-chat.jpg)
Local Qwen in v1. One `chat` span takes 1.03 minutes: 538 tokens in, 1.3K out, almost all of it thinking.

![The out of memory crash as a Sentry issue](screenshots/6-oom-issue.jpg)
When the MLX server ran out of GPU memory, every later request got a 404. Sentry grouped all 21 failures into one `NotFoundError` issue, tagged with release v3.

## Bonus

- **Wasted tokens:** raw crt.sh and RDAP output were the biggest token cost on both engines. Summarizing them inside the tool cut median input tokens by 53% on Claude.
- **Broken tool calls:** 22 of 35 `cert_history` calls failed in v1, and 6 failed calls were retried verbatim. The failures were silent from the agent's point of view until I gave the error a clear "do not retry" message.
- **Conversations:** one conversation per alert run made it easy to line up the 3 runs of the same alert and see where the verdicts split.

One thing I did not expect: Sentry shows $0 for every local Qwen run, because it prices models by name and a local model has no price. For a laptop that is honest enough, but it means the cost column only compares the hosted runs.
