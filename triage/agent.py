"""A small DNS alert triage agent with Sentry Agent Tracing.

Model calls are traced by Sentry's OpenAI and Anthropic integrations (gen_ai.chat spans).
The agent run and each tool call get manual spans (gen_ai.invoke_agent, gen_ai.execute_tool).
Every step is also written to a local JSONL file so the numbers in the write-up can be checked.
"""
import json
import logging
import time
import uuid

import anthropic
import openai
import sentry_sdk
from sentry_sdk.ai.utils import set_conversation_id

from .tools import TOOLS, cert_history_v2, rdap_v2, run_tool

AGENT_NAME = "dns-triage"
log_ = logging.getLogger("triage")

SYSTEM = """You are a DNS security analyst triaging an alert from a network's DNS logs.
Use the tools to gather evidence about the domains in the alert, then call submit_verdict once.
Verdicts: benign (normal traffic), suspicious (needs a human look), malicious (block now)."""


def tool_schemas_openai():
    return [{"type": "function", "function": {"name": n, "description": s["description"], "parameters": s["parameters"]}}
            for n, s in TOOLS.items()]


def tool_schemas_anthropic():
    return [{"name": n, "description": s["description"], "input_schema": s["parameters"]} for n, s in TOOLS.items()]


class Backend:
    """Wraps one model API behind a common step() -> (text, tool_calls, usage)."""

    def __init__(self, kind: str, model: str, base_url: str | None = None, thinking: bool = True):
        self.kind, self.model, self.thinking = kind, model, thinking
        if kind == "openai":
            self.client = openai.OpenAI(base_url=base_url, api_key="local")
        else:
            self.client = anthropic.Anthropic()

    def start(self, alert_text: str):
        if self.kind == "openai":
            return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": alert_text}]
        return [{"role": "user", "content": alert_text}]

    def step(self, messages):
        if self.kind == "openai":
            r = self.client.chat.completions.create(model=self.model, messages=messages,
                                                    tools=tool_schemas_openai(), max_tokens=2048,
                                                    extra_body=None if self.thinking else
                                                    {"chat_template_kwargs": {"enable_thinking": False}})
            m = r.choices[0].message
            calls = [(c.id, c.function.name, c.function.arguments) for c in (m.tool_calls or [])]
            messages.append(m.model_dump(exclude_none=True))
            return m.content or "", calls, (r.usage.prompt_tokens, r.usage.completion_tokens)
        r = self.client.messages.create(model=self.model, system=SYSTEM, messages=messages,
                                        tools=tool_schemas_anthropic(), max_tokens=2048)
        calls = [(b.id, b.name, json.dumps(b.input)) for b in r.content if b.type == "tool_use"]
        text = "".join(b.text for b in r.content if b.type == "text")
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in r.content]})
        return text, calls, (r.usage.input_tokens, r.usage.output_tokens)

    def add_results(self, messages, results):
        if self.kind == "openai":
            for call_id, content in results:
                messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
        else:
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": cid, "content": content} for cid, content in results]})


V2_TOOLS = {"cert_history": cert_history_v2, "rdap": rdap_v2}


def triage(backend: Backend, alert: dict, run_id: str, log, max_steps: int = 10, fixes: bool = False) -> dict:
    conv = f"{alert['id']}-{backend.model.split('/')[-1]}-{run_id}"
    set_conversation_id(conv)
    messages = backend.start(alert["text"])
    verdict, steps, seen_calls, cache = None, 0, [], {}
    t0 = time.perf_counter()
    with sentry_sdk.start_span(name=f"invoke_agent {AGENT_NAME}", attributes={
            "sentry.op": "gen_ai.invoke_agent", "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME, "gen_ai.request.model": backend.model,
            "alert.id": alert["id"], "run.id": run_id}) as agent_span:
        while steps < max_steps and verdict is None:
            steps += 1
            ts = time.perf_counter()
            text, calls, (tin, tout) = backend.step(messages)
            log({"conv": conv, "alert": alert["id"], "model": backend.model, "step": steps, "kind": "chat",
                 "dur": time.perf_counter() - ts, "in_tok": tin, "out_tok": tout, "n_calls": len(calls)})
            if not calls:
                # model answered in prose without calling submit_verdict: nudge it
                messages.append({"role": "user", "content": "Use the tools, then call submit_verdict."})
                continue
            results = []
            for call_id, name, raw_args in calls:
                ts = time.perf_counter()
                with sentry_sdk.start_span(name=f"execute_tool {name}", attributes={
                        "sentry.op": "gen_ai.execute_tool", "gen_ai.operation.name": "execute_tool",
                        "gen_ai.agent.name": AGENT_NAME, "gen_ai.tool.name": name,
                        "gen_ai.tool.call.arguments": raw_args}) as tspan:
                    try:
                        args = json.loads(raw_args) if raw_args else {}
                        bad_args = not isinstance(args, dict)
                    except json.JSONDecodeError:
                        args, bad_args = {}, True
                    if bad_args:
                        out, ok = json.dumps({"error": "arguments were not valid JSON"}), False
                    elif name == "submit_verdict":
                        verdict, out, ok = args, json.dumps({"ok": True}), True
                    elif fixes and (name, json.dumps(args, sort_keys=True)) in cache:
                        out, ok = cache[(name, json.dumps(args, sort_keys=True))]
                        tspan.set_attribute("tool.cache_hit", True)
                    elif fixes and name in V2_TOOLS:
                        try:
                            out, ok = json.dumps(V2_TOOLS[name](**args)), True
                        except Exception as e:
                            out, ok = json.dumps({"error": f"{type(e).__name__}: {e}"[:300]}), False
                        ok = ok and '"unavailable": true' not in out
                    else:
                        out, ok = run_tool(name, args)
                    if fixes and name != "submit_verdict":
                        cache[(name, json.dumps(args, sort_keys=True))] = (out, ok)
                    tspan.set_attribute("gen_ai.tool.call.result", out[:2000])
                    tspan.set_attribute("tool.result.chars", len(out))
                    if not ok:
                        tspan.status = "error"
                        log_.warning("tool %s failed: %s", name, out[:200])
                log({"conv": conv, "alert": alert["id"], "model": backend.model, "step": steps, "kind": "tool",
                     "tool": name, "args": raw_args, "dur": time.perf_counter() - ts, "ok": ok,
                     "result_chars": len(out), "repeat": (name, raw_args) in seen_calls})
                seen_calls.append((name, raw_args))
                results.append((call_id, out))
            backend.add_results(messages, results)
        agent_span.set_attribute("triage.steps", steps)
        agent_span.set_attribute("triage.verdict", (verdict or {}).get("verdict", "none"))
        if verdict is None:
            agent_span.status = "error"
    summary = {"conv": conv, "alert": alert["id"], "model": backend.model, "kind": "run",
               "dur": time.perf_counter() - t0, "steps": steps,
               "verdict": (verdict or {}).get("verdict"), "confidence": (verdict or {}).get("confidence")}
    log(summary)
    return summary
