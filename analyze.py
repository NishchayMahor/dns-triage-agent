"""Summarize results/*.jsonl for one tag:  uv run python analyze.py v1"""
import collections
import glob
import json
import statistics
import sys


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else 0


def main(tag):
    recs = [json.loads(l) for f in glob.glob(f"results/{tag}-*.jsonl") for l in open(f)]
    for be in sorted({r["backend"] for r in recs}):
        R = [r for r in recs if r["backend"] == be]
        runs = [r for r in R if r["kind"] == "run"]
        chats = [r for r in R if r["kind"] == "chat"]
        tools = [r for r in R if r["kind"] == "tool"]
        print(f"\n=== {tag} / {be}: {len(runs)} runs")
        print(f"run time   median {statistics.median(r['dur'] for r in runs):.1f}s  p95 {pct([r['dur'] for r in runs], .95):.1f}s")
        print(f"steps      median {statistics.median(r['steps'] for r in runs)}  max {max(r['steps'] for r in runs)}")
        chat_t, tool_t = sum(r["dur"] for r in chats), sum(r["dur"] for r in tools)
        print(f"time split chat {chat_t:.0f}s ({100*chat_t/(chat_t+tool_t):.0f}%)  tools {tool_t:.0f}s")
        per_run_in = collections.Counter()
        per_run_out = collections.Counter()
        for c in chats:
            per_run_in[c["conv"]] += c["in_tok"]
            per_run_out[c["conv"]] += c["out_tok"]
        print(f"tokens/run in median {statistics.median(per_run_in.values()):.0f} max {max(per_run_in.values())}"
              f"  out median {statistics.median(per_run_out.values()):.0f} max {max(per_run_out.values())}")
        print(f"no verdict {sum(1 for r in runs if not r['verdict'])}/{len(runs)}"
              f"  prose turns (no tool call) {sum(1 for c in chats if c['n_calls'] == 0)}")
        print(f"repeated identical tool calls {sum(1 for t in tools if t['repeat'])}/{len(tools)}")
        by_tool = collections.defaultdict(list)
        for t in tools:
            by_tool[t["tool"]].append(t)
        for name, ts in sorted(by_tool.items()):
            d = [t["dur"] for t in ts]
            print(f"  {name:15s} n={len(ts):3d} err={sum(not t['ok'] for t in ts):3d}"
                  f" p50={pct(d,.5):5.2f}s p95={pct(d,.95):5.2f}s max={max(d):5.1f}s"
                  f" chars avg={statistics.mean(t['result_chars'] for t in ts):6.0f} max={max(t['result_chars'] for t in ts)}")
        verdicts = collections.defaultdict(list)
        for r in runs:
            verdicts[r["alert"]].append(r["verdict"] or "none")
        flips = {a: v for a, v in verdicts.items() if len(set(v)) > 1}
        print(f"verdicts by alert: " + "  ".join(f"{a}:{'/'.join(v)}" for a, v in sorted(verdicts.items())))
        print(f"alerts with disagreeing verdicts across runs: {len(flips)}/{len(verdicts)}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "v1")
