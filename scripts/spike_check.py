"""Checker spike: one real image check, validated, timed, optionally saved as a fixture.

    .venv/bin/python scripts/spike_check.py seed/ads/fine_print.png --product personal_loan --channel social --save
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.checker import ai  # noqa: E402
from app.files import prepare_for_model  # noqa: E402

# Opus 5.5 list prices, $ per token.
PRICE_IN, PRICE_OUT = 4 / 1e6, 20 / 1e6


def ai_rules(product, content_type):
    rules = yaml.safe_load((ROOT / "rules" / "starter_rules.yaml").read_text())
    return [r for r in rules if r["kind"] == "ai"
            and product in r["applies_to"] and content_type in r["content_types"]]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("image", type=Path)
    p.add_argument("--product", default="personal_loan")
    p.add_argument("--channel", default="social")
    p.add_argument("--save", action="store_true", help="write seed/fixtures/<name>.json")
    args = p.parse_args()

    load_dotenv(ROOT / ".env")
    import os
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is empty in .env")

    data, media_type = prepare_for_model(args.image.read_bytes())
    rules = ai_rules(args.product, "image")
    print(f"{args.image.name}: {len(data):,} bytes {media_type}, {len(rules)} AI rules, prompt {ai.PROMPT_SHA}")

    r = ai.review("file", product=args.product, channel=args.channel, content_type="image",
                  rules=rules, data=data, media_type=media_type)

    print(f"model={r.model} stop_reason={r.stop_reason} latency={r.latency_ms / 1000:.1f}s "
          f"tokens in/out={r.input_tokens}/{r.output_tokens}", end="")
    if r.input_tokens:
        print(f" cost≈${r.input_tokens * PRICE_IN + r.output_tokens * PRICE_OUT:.3f}")
    else:
        print()
    if not r.ok:
        sys.exit(f"FAILED {r.error_code}: {r.error}")

    out = r.output
    print(f"\nlegibility: {out['legibility']}")
    for page in out["pages"]:
        print(f"--- page {page['page']} transcription ---\n{page['text']}")
    pages = {pg["page"]: pg["text"] for pg in out["pages"]}
    print(f"\n{len(out['flags'])} flags:")
    for i, f in enumerate(out["flags"], 1):
        found = f["quote"] in pages.get(f["page"], "") if f["quote"] else None
        print(f"{i}. {f['rule_key']} p{f['page']} quote={f['quote']!r} "
              f"(verbatim in transcription: {found})\n   {f['explanation']}\n   fix: {f['suggested_fix']}")
    thinking = [b for b in r.raw["content"] if b["type"] == "thinking"]
    print(f"\nthinking blocks: {len(thinking)}, summary chars: {sum(len(b.get('thinking') or '') for b in thinking)}")

    if args.save:
        dest = ROOT / "seed" / "fixtures" / f"{args.image.stem}.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps({
            "ad": args.image.name, "product": args.product, "channel": args.channel,
            "content_type": "image", "model": r.model, "effort": r.effort,
            "prompt_sha": r.prompt_sha, "latency_ms": r.latency_ms,
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "response": r.raw,
        }, indent=2) + "\n")
        print(f"saved {dest.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
