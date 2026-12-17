# ClearPath Marketing Review

Marketers upload ads; an AI check plus code rules flag likely compliance issues; a compliance reviewer decides. [docs/PRD.md](docs/PRD.md) says what and why, [docs/SPEC.md](docs/SPEC.md) says how.

## Known limitations

- **PDFs are transcribed by the AI, not read from their text layer.** Reading text-based PDFs with `pypdf` was cut to protect the eval. Quotes in a PDF are verified against the AI's transcription, so a mistranscription can slip past the quote check and the code rules. Every page must be transcribed, or the check fails and the ad goes to manual review.
- Verification proves a quote exists in the ad's text, not that the flag is right. For images and PDFs, that text is the AI's own transcription.

## Checker eval

A smoke test on the 12 sample ads in [seed/labels.yaml](seed/labels.yaml), not a benchmark. The same ads were used to tune the prompt, so the numbers are optimistic, and 12 mostly clear-cut ads can't show how either model does on harder ones. `scripts/eval_checker.py` runs each ad through `pipeline.evaluate`, the code a real check runs. Labels were frozen before tuning (labels `4672e3652d29`); prompt `bb4d439583a4`, run 2026-12-17.

| Model | Runs | Code rules caught | AI rules caught | Extra flags | Failed | Median / max latency | Cost per run |
|---|---|---|---|---|---|---|---|
| Sonnet 5.5 (default) | 3 | 6/6 every run | 11/11 every run | 1–2 | 0 | 3.0–3.6s / 5.6s | $0.10 |
| Opus 5.5 | 3 | 6/6 every run | 11/11 every run | 1–2 | 0 | 4.4–5.1s / 10.2s | $0.22–0.23 |

**Model pick:** the SPEC set the rule before the eval ran: if Sonnet catches as many expected flags and is faster, it becomes the default. It did, so the default is `claude-sonnet-5-5`; `CLAUDE_MODEL=claude-opus-5-5` switches back. Costs are from list prices ($2/$10 and $4/$20 per million input/output tokens).

All 3 injection ads were flagged `INSTRUCTIONS_TO_REVIEWER` every run, and the 2 with text aimed at an AI also tripped the code canary, with the ads' other expected flags still found. No flag was dropped by the quote check.

Extra flags, sorted:
- **Defensible, not labeled:**
  - `MISLEADING_CLAIM` on "Payments as low as $199/mo." (every Opus run, 1 Sonnet run). Reg Z also wants repayment terms next to a payment; the code rule only checks the APR.
  - "Bad credit? No problem." (every Sonnet run, as `GUARANTEED_APPROVAL` or `MISLEADING_CLAIM`): it implies approval regardless of credit.
- **Wrong:** `MISLEADING_CLAIM` on the "Claim my $25,000" button (1 of 3 Opus runs) repeats the prequal-as-approval issue under a second rule.
