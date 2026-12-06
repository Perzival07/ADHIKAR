"""CLI:  python -m eval run --target URL --tag NAME   |   python -m eval assistant --target URL --tag NAME
      python -m eval compare A.json B.json"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import assistant, report, runner

HERE = Path(__file__).parent
DEFAULT_DOCS = HERE.parent / "data" / "scheme_docs"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="eval")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the golden set against a recommendation-service")
    r.add_argument("--target", default="http://localhost:8000")
    r.add_argument("--tag", required=True, help="name of this run, e.g. baseline-qwen3b or prompt-v2")
    r.add_argument("--golden", type=Path)
    r.add_argument("--docs", type=Path, default=DEFAULT_DOCS, help="documents folder (for the unknown-id check)")
    r.add_argument("--limit", type=int)
    r.add_argument("--timeout", type=float, default=180.0)
    r.add_argument("--out", type=Path)
    r.add_argument("--metrics-token", default="", help="bearer token for GET /metrics (RECO_METRICS_TOKEN), if the server requires one")
    r.add_argument("--min-recall10", type=float, help="exit 1 if recall@10 is below this")
    r.add_argument("--max-violation", type=float, help="exit 1 if violation_rate is above this")
    r.add_argument("--max-error", type=float, help="exit 1 if error_rate is above this")

    a = sub.add_parser("assistant", help="run the assistant golden questions against POST /v1/assistant")
    a.add_argument("--target", default="http://localhost:8000")
    a.add_argument("--tag", required=True, help="name of this run; results go to results/assistant-<tag>.json")
    a.add_argument("--golden", type=Path)
    a.add_argument("--limit", type=int)
    a.add_argument("--timeout", type=float, default=180.0)
    a.add_argument("--out", type=Path)
    a.add_argument("--min-pass", type=float, help="exit 1 if pass_rate is below this")
    a.add_argument("--min-fact-recall", type=float, help="exit 1 if fact_recall is below this")
    a.add_argument("--min-decline", type=float, help="exit 1 if decline_accuracy is below this")
    a.add_argument("--max-forbidden", type=float, help="exit 1 if forbidden_rate is above this")
    a.add_argument("--max-error", type=float, help="exit 1 if error_rate is above this")

    c = sub.add_parser("compare", help="markdown table comparing two result files")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)

    args = p.parse_args(argv)
    if args.cmd == "compare":
        print(report.compare(report.load(args.a), report.load(args.b)))
        return 0
    if args.cmd == "assistant":
        return run_assistant(args)

    def progress(res):
        flag = "ok " if res.status == 200 and not res.violations and (res.recall10 in (None, 1.0)) else "!! "
        print(f"{flag}{res.id:<34} {res.mode or 'error':<10} {res.latency_ms:>7.0f} ms", file=sys.stderr)

    result = runner.run(args.target, args.tag, args.golden, args.docs, args.limit, args.timeout, progress,
                        metrics_token=args.metrics_token)
    out = args.out or HERE / "results" / f"{args.tag}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    print(report.summary(result))
    fails = report.failures(result)
    if fails:
        print("\nCases needing attention:\n" + "\n".join(fails))
    print(f"\nWrote {out}")

    m = result["metrics"]
    bad = []
    if args.min_recall10 is not None and (m["recall@10"] or 0) < args.min_recall10:
        bad.append(f"recall@10 {m['recall@10']} < {args.min_recall10}")
    if args.max_violation is not None and (m["violation_rate"] or 0) > args.max_violation:
        bad.append(f"violation_rate {m['violation_rate']} > {args.max_violation}")
    if args.max_error is not None and (m["error_rate"] or 0) > args.max_error:
        bad.append(f"error_rate {m['error_rate']} > {args.max_error}")
    if bad:
        print("THRESHOLDS FAILED: " + "; ".join(bad), file=sys.stderr)
        return 1
    return 0


def run_assistant(args) -> int:
    def progress(res):
        print(f"{'ok ' if res.passed else '!! '}{res.id:<34} {res.mode or 'error':<14} {res.latency_ms:>7.0f} ms", file=sys.stderr)

    result = assistant.run(args.target, args.tag, args.golden, args.limit, args.timeout, progress)
    out = args.out or HERE / "results" / f"assistant-{args.tag}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    print(report.summary(result))
    fails = report.failures(result, limit=50)
    if fails:
        print("\nCases needing attention (read the answers in the result file):\n" + "\n".join(fails))
    print(f"\nWrote {out}")

    m = result["metrics"]
    bad = []
    for flag, key in (("min_pass", "pass_rate"), ("min_fact_recall", "fact_recall"), ("min_decline", "decline_accuracy")):
        want = getattr(args, flag)
        if want is not None and (m[key] or 0) < want:
            bad.append(f"{key} {m[key]} < {want}")
    for flag, key in (("max_forbidden", "forbidden_rate"), ("max_error", "error_rate")):
        want = getattr(args, flag)
        if want is not None and (m[key] or 0) > want:
            bad.append(f"{key} {m[key]} > {want}")
    if bad:
        print("THRESHOLDS FAILED: " + "; ".join(bad), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
