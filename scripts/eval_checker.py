"""Smoke test of the checker on the sample ads in seed/labels.yaml. Not a benchmark.

Runs each ad through pipeline.evaluate, the same code a real check runs (AI call, verify,
code rules), with no database. Real API calls: costs money.

    .venv/bin/python scripts/eval_checker.py                       # every ad, once
    .venv/bin/python scripts/eval_checker.py --only fine_print --out /tmp/run.json
    CLAUDE_MODEL=claude-sonnet-5-5 .venv/bin/python scripts/eval_checker.py
    .venv/bin/python scripts/eval_checker.py --save seed/fixtures/  # raw responses, for flask seed --reset
"""
import argparse
import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import files  # noqa: E402
from app.checker import ai, pipeline  # noqa: E402
from app.checker.verify import find_span  # noqa: E402

LABELS = ROOT / "seed" / "labels.yaml"
RULES = ROOT / "rules" / "starter_rules.yaml"
# $ per token (input, output). Unknown models print tokens without a cost.
PRICES = {"claude-opus-5-5": (4 / 1e6, 20 / 1e6), "claude-sonnet-5-5": (2 / 1e6, 10 / 1e6)}


def rules_for(all_rules, product, content_type):
    """Same filter as pipeline.applicable_rules, read from the YAML instead of the database.
    The rule key stands in for the rule version id, so flags come back keyed by rule."""
    return [{"id": r["key"], "key": r["key"], "name": r["name"], "kind": r["kind"],
             "description": r["description"], "quote_policy": r["quote_policy"]}
            for r in all_rules if product in r["applies_to"] and content_type in r["content_types"]]


def check_ad(ad, all_rules):
    if ad.get("file"):
        upload = files.check_upload((ROOT / "seed" / ad["file"]).read_bytes())
        content_type, page_count, data, text = upload.content_type, upload.page_count, upload.data, None
    else:
        content_type, page_count, data, text = "text", 1, None, files.check_text(ad["text"])
    job = {"product": ad["product"], "channel": ad["channel"], "content_type": content_type,
           "text_body": text, "file_path": None, "page_count": page_count}
    rules = rules_for(all_rules, ad["product"], content_type)
    return pipeline.evaluate(job, rules, data), content_type


def safe_check(ad, all_rules):
    try:
        return check_ad(ad, all_rules)
    except Exception as e:  # run_check records a crash as a failed check; so does the eval
        return {"status": "failed", "error_code": "invalid_response", "error": f"Internal error: {e}"}, "?"


def score(ad, outcome, kinds):
    """Match expected flags to actual ones, first fit. Returns per-kind counts and the extras."""
    flags = [(f["rule_version_id"], f["quote"]) for f in outcome.get("flags", [])]
    used = set()
    counts = {k: {"expected": 0, "caught": 0} for k in ("code", "ai")}
    missed = []
    for exp in ad["expected"]:
        kind = kinds[exp["rule"]]
        counts[kind]["expected"] += 1
        hit = next((i for i, (key, quote) in enumerate(flags) if i not in used and key == exp["rule"]
                    and (not exp.get("quote") or find_span(quote, exp["quote"]))), None)
        if hit is None:
            missed.append(exp["rule"])
        else:
            used.add(hit)
            counts[kind]["caught"] += 1
    extra = [{"rule": key, "kind": kinds[key], "quote": quote}
             for i, (key, quote) in enumerate(flags) if i not in used]
    return counts, missed, extra


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--only", help="comma-separated ad keys")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--out", type=Path, help="write the full results as JSON")
    p.add_argument("--save", type=Path, help="write each ad's raw AI response to this folder")
    args = p.parse_args()

    load_dotenv(ROOT / ".env")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is empty in .env")
    model = os.environ.get("CLAUDE_MODEL") or ai.DEFAULT_MODEL
    labels_sha = hashlib.sha256(LABELS.read_bytes()).hexdigest()[:12]
    all_rules = yaml.safe_load(RULES.read_text())
    kinds = {r["key"]: r["kind"] for r in all_rules}
    ads = yaml.safe_load(LABELS.read_text())
    if args.only:
        keep = set(args.only.split(","))
        ads = [a for a in ads if a["key"] in keep]
    print(f"model={model} prompt_sha={ai.PROMPT_SHA} labels_sha={labels_sha} ads={len(ads)}\n")

    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda ad: safe_check(ad, all_rules), ads))

    price = PRICES.get(model)
    rows, totals = [], {k: {"expected": 0, "caught": 0} for k in ("code", "ai")}
    cost = 0.0
    print(f"{'ad':24} {'status':8} {'code':>5} {'ai':>5} {'drop':>4} {'secs':>5}  missed / extra")
    for ad, (outcome, content_type) in zip(ads, results):
        counts, missed, extra = score(ad, outcome, kinds)
        for k in totals:
            for f in ("expected", "caught"):
                totals[k][f] += counts[k][f]
        if price and outcome.get("input_tokens"):
            cost += outcome["input_tokens"] * price[0] + outcome["output_tokens"] * price[1]
        status = outcome["status"] if outcome["status"] == "failed" else outcome.get("legibility", "")
        secs = (outcome.get("latency_ms") or 0) / 1000
        notes = [f"MISSED {m}" for m in missed]
        notes += [f"extra {e['rule']} {e['quote']!r}" if e["quote"] else f"extra {e['rule']}" for e in extra]
        if outcome["status"] == "failed":
            notes.append(f"{outcome['error_code']}: {outcome['error']}")
        print(f"{ad['key']:24} {status:8} {counts['code']['caught']}/{counts['code']['expected']:<3} "
              f"{counts['ai']['caught']}/{counts['ai']['expected']:<3} {outcome.get('dropped_flag_count', 0):>4} "
              f"{secs:>5.1f}  {'; '.join(notes)}")
        rows.append({"ad": ad["key"], "content_type": content_type, "status": outcome["status"],
                     "error_code": outcome.get("error_code"), "legibility": outcome.get("legibility"),
                     "counts": counts, "missed": missed, "extra": extra,
                     "dropped": outcome.get("dropped_flag_count", 0), "latency_ms": outcome.get("latency_ms"),
                     "input_tokens": outcome.get("input_tokens"), "output_tokens": outcome.get("output_tokens"),
                     "flags": [{k: f[k] for k in ("rule_version_id", "source", "page", "quote", "quote_verified",
                                                  "explanation")} for f in outcome.get("flags", [])]})
        if args.save and outcome.get("raw_response"):
            args.save.mkdir(parents=True, exist_ok=True)
            (args.save / f"{ad['key']}.json").write_text(json.dumps({
                "ad": ad["key"], "product": ad["product"], "channel": ad["channel"],
                "content_type": content_type, "model": outcome.get("model"), "effort": outcome.get("effort"),
                "prompt_sha": outcome.get("prompt_sha"), "latency_ms": outcome.get("latency_ms"),
                "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "response": outcome["raw_response"],
            }, indent=2) + "\n")

    latencies = sorted(r["latency_ms"] for r in rows if r["latency_ms"])
    failed = sum(r["status"] == "failed" for r in rows)
    extras = sum(len(r["extra"]) for r in rows)
    print(f"\ncode rules caught {totals['code']['caught']}/{totals['code']['expected']}, "
          f"AI rules caught {totals['ai']['caught']}/{totals['ai']['expected']}, "
          f"{extras} extra flags, {sum(r['dropped'] for r in rows)} dropped, {failed} failed")
    if latencies:
        print(f"latency median {latencies[len(latencies) // 2] / 1000:.1f}s, max {latencies[-1] / 1000:.1f}s")
    print(f"cost ≈ ${cost:.2f}" if price else "cost: no price for this model; see tokens in --out")
    if args.out:
        args.out.write_text(json.dumps({
            "model": model, "prompt_sha": ai.PROMPT_SHA, "labels_sha": labels_sha, "totals": totals,
            "extra_flags": extras, "failed": failed, "cost_usd": round(cost, 3) if price else None,
            "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ads": rows,
        }, indent=2) + "\n")
    if failed:
        sys.exit(f"{failed} check(s) failed")


if __name__ == "__main__":
    main()
