"""Run the triage agent over the alert set.

  uv run python run.py --backend mlx --runs 3
  uv run python run.py --backend claude --runs 3
"""
import argparse
import logging
import json
import os
import pathlib
import time
import uuid

import sentry_sdk
from dotenv import load_dotenv
from sentry_sdk.integrations.logging import LoggingIntegration

from triage.agent import Backend, triage

BACKENDS = {
    "mlx": dict(kind="openai", model="Qwen/Qwen3-1.7B", base_url="http://localhost:8899/v1"),
    "claude": dict(kind="anthropic", model="claude-haiku-5-5"),
}


def main():
    load_dotenv()
    p = argparse.ArgumentParser()
    p.add_argument("--backend", choices=BACKENDS, default="claude")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--alerts", default="", help="comma-separated alert ids, default all")
    p.add_argument("--tag", default="v1")
    p.add_argument("--fixes", action="store_true", help="v2: tool fixes + cache")
    p.add_argument("--breaker", action="store_true", help="v3: circuit breaker for crt.sh")
    p.add_argument("--no-thinking", action="store_true", help="turn off Qwen3 thinking (local backend)")
    p.add_argument("--sentry-test-error", action="store_true", help="raise a test error after init")
    a = p.parse_args()

    if os.getenv("SENTRY_DSN"):
        sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=1.0,
                        environment=a.tag, release=f"dns-triage@{a.tag}",
                        integrations=[LoggingIntegration(level=logging.WARNING)])
    if a.sentry_test_error:
        raise RuntimeError(f"Sentry test error {int(time.time())}")
    alerts = json.load(open("triage/alerts.json"))
    if a.alerts:
        alerts = [x for x in alerts if x["id"] in a.alerts.split(",")]
    out = pathlib.Path("results") / f"{a.tag}-{a.backend}-{int(time.time())}.jsonl"
    out.parent.mkdir(exist_ok=True)
    f = out.open("w")

    def log(rec):
        f.write(json.dumps({**rec, "tag": a.tag, "backend": a.backend}) + "\n")
        f.flush()

    if a.breaker:
        from triage.tools import BREAKER
        BREAKER["enabled"] = True
    backend = Backend(**BACKENDS[a.backend], **({"thinking": False} if a.no_thinking else {}))
    for r in range(a.runs):
        for alert in alerts:
            try:
                s = triage(backend, alert, f"r{r}-{uuid.uuid4().hex[:6]}", log, fixes=a.fixes)
            except Exception as e:  # one failed run (e.g. local server OOM) should not end the batch
                sentry_sdk.capture_exception(e)
                print(f"{alert['id']} run{r}: FAILED {type(e).__name__}: {str(e)[:120]}", flush=True)
                continue
            print(f"{s['alert']} run{r}: {s['verdict']} ({s['confidence']}) {s['steps']} steps {s['dur']:.1f}s", flush=True)
    sentry_sdk.flush()
    print("wrote", out)


if __name__ == "__main__":
    main()
