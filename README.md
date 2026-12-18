# ClearPath Marketing Review

**Live demo: https://clearpath-compliance-oeer.onrender.com** (no sign-up: pick one of the demo accounts on the sign-in page)

A review tool for a consumer-lending company's marketing compliance team. Marketers upload an ad and get an AI-plus-rules pre-check. They fix or explain each flag before submitting. Compliance reviewers work one queue, with each flag tied to the ad: quoted findings are highlighted on its text, and missing disclosures or visual-only issues are listed separately. ClearPath Financial is fictional.

[docs/PRD.md](docs/PRD.md) covers the product decisions and [docs/SPEC.md](docs/SPEC.md) the implementation. This README is the short version.

## The problem

Compliance must approve every ad before it goes live. Today that runs on Excel and email: reviewers read each piece line by line, comments live in email threads, and status lives in a spreadsheet. Review is the bottleneck on marketing output.

The goal is more decisions per reviewer per day without letting non-compliant marketing through. Three levers:

- **Less reviewer time per ad.** The AI points at likely issues, quoting the text where there is one, so the reviewer confirms instead of hunting.
- **Fewer revision rounds.** Marketers see and handle the obvious issues before compliance does.
- **No status chasing.** One queue, one history per ad, no inbox archaeology.

Two principles hold throughout: whoever makes an ad can't approve it, and **the AI flags, a human decides**. "No flags" never means approved.

## 3-minute walkthrough

The live demo is seeded with five ads waiting for review, built from recorded model responses (seeding makes no API calls). On the sign-in page, pick a demo account.

1. **Priya Patel, Compliance reviewer.** The queue lists ads oldest first. Click **Start reviewing** to open *Affiliate blog post: paying off debt*, a v2 resubmission. The "Changes from v1" tab shows Priya's earlier comment, a word diff, and each flag as **no longer flagged** (APR fixed), **still flagged** (the "best personal loan" superlative) or **new** ("no credit check needed"). Mark the flags, then request changes. That needs a comment. The next ad opens on its own.
2. ***Display ad: the best card in America*** hides a prompt injection in the image. The AI flagged it under `INSTRUCTIONS_TO_REVIEWER`, and the code canary `AI_DIRECTED_TEXT` caught it independently. Compare the "Ad text" transcription with the "Original file" tab.
3. **Switch user to Maya Chen, Marketer.** Maya's draft *Social post: need cash fast (fake closing tag)* has 1 of 3 flags explained. Submit stays disabled, with a checklist of what's left, until every flag on the current draft is explained. Uploading a fixed version runs a new check, and its flags need handling in turn. To check a new ad, go to **New submission** and choose from **Try a sample ad**. That fills in the form, and **Upload and check** runs a real AI check (capped at 30 per user per hour).

Optional, if there's time:
- ***Social ad: guaranteed approval*** has "Caught before submission" at the top: two earlier drafts and what they were flagged for. Mark `GUARANTEED_APPROVAL` a real issue: Approve stays disabled while any flag is marked a real issue.
- ***Email: is it time to refinance?*** has a failed check (a simulated timeout). It still reached compliance, marked "AI check failed", with the rules to check by hand.
- ***Landing page: check your rate*** is clean: "The AI found no issues. Read the ad before approving."
- **Jordan Lee** sees only Jordan's own ads, including a mortgage mailer PDF missing its NMLS ID.

Once the queue is empty, **Load fresh demo ads** adds a fresh copy of the queue and drafts. It never deletes anything.

## How the workflow saves reviewer time

- Each flag gives the rule, explanation and suggested fix. Where the issue is in the text, it quotes it with the page, and its number links to a highlight on the ad. A missing APR is highlighted on the rate or payment that triggered it. A missing NMLS ID or Equal Housing statement, and visual-only findings such as unreadable fine print, have nothing to highlight. They're grouped separately or labeled "Visual issue: check the original file".
- Every flag has been fixed or explained before the ad reaches compliance. Their note sits on the flag card, so the reviewer reads the explanation instead of starting an email thread.
- A resubmission shows only what changed: the reviewer's own comment, the word diff and the flag comparison. The reviewer doesn't re-read the whole ad from scratch.
- The review page fits one screen with the decision panel pinned. "Decide and open next" removes the trip back to the queue.
- Code checks the mechanical rules (missing APR, NMLS ID, Equal Housing). Human attention goes to judgment calls.
- Selecting text on the ad and clicking **Add to feedback** quotes it into the decision comment, so the marketer sees exactly what to change.
- Every action is in the submission's history, including which model, prompt version and rule versions each check used. Nobody reconstructs a decision from email.

None of this has been measured with real reviewers yet; see [Measuring success](#measuring-success).

## Architecture

One server-rendered Flask app with Jinja and HTMX, on Render, backed by Supabase Postgres and a private Supabase Storage bucket (5-minute signed links).

| Piece | Choice | Why |
|---|---|---|
| App | Flask, Jinja, HTMX, Pico.css | One deploy, no frontend build. HTMX handles autosave and live submit checklists. |
| Data | Postgres via SQLAlchemy 2.1, Flask-Migrate | Transactions and row locks for the status workflow; Supabase's Data API is off, so Flask is the only way in. |
| AI | Anthropic SDK, `claude-sonnet-5-5` by default | Picked by the eval below; `CLAUDE_MODEL` switches models. |
| Hosting | Render, gunicorn with threaded workers | A check runs inside the upload request, so threads keep it from blocking other users. |

Code layout: `app/workflow.py` holds every state change (submit, decide, new version), each in one transaction with its history event. `app/checker/` holds the check pipeline (`pipeline.py`, `ai.py`, `code_rules.py`, `verify.py`, `compare.py`). Rules load from [rules/starter_rules.yaml](rules/starter_rules.yaml) into versioned database rows.

Trade-offs I chose deliberately:

- **Checks run synchronously in the request**, not in a job queue. Fewer moving parts. A check still running after 3 minutes is marked stale, so a crashed request can't block a draft.
- **Submitted content is immutable.** A fix is a new version. Reviews, rule versions and history events are never edited, and the app never deletes rows. A status changes only through a conditional update, so a double submit or a second decision on the same ad is refused. The reviewer goes back to the ad with "Someone already decided this ad." **Append-only history is enforced by the app, not by database permissions.**
- **Flags are matched across versions by rule key.** It's simple and predictable. The cost: if a marketer fixes one issue and introduces a different one under the same rule, the comparison shows "still flagged".
- **PDFs are transcribed by the AI, not read from their text layer.** Images and PDFs take one path: one call that transcribes and flags. That's simpler to build, and every file ad gets the same treatment, including scanned PDFs with no text layer. The cost: quotes and code rules in a PDF run on the AI's transcription, not the file's own text. The schema already has a `pdf_text_layer` source for when it's added.

## The checker

One check is one Claude call plus deterministic code:

1. **Get the text.** Pasted text is used as-is. For images and PDFs, the model transcribes every word on every page, including fine print and hidden text, in the same call that flags issues. It sees the image itself, so it can flag unreadable fine print. A PDF transcription that skips a page fails the check.
2. **AI judgment rules.** Guaranteed approval, prequalification presented as approval, unsupported superlatives, inconspicuous disclosures, text aimed at a reviewer, and a last-resort misleading claim. The output is structured: a flag quotes the shortest exact span showing the issue, except an inconspicuous-disclosure flag may leave the quote empty, and `rule_key` is an enum of the rules sent.
3. **Code rules** ([app/checker/code_rules.py](app/checker/code_rules.py)). A rate, payment or term with no APR stated, a mortgage ad without an NMLS ID or Equal Housing statement, and the injection canary. The prompt tells the model not to flag what code checks.
4. **Quote verification** ([app/checker/verify.py](app/checker/verify.py)). Both sides are normalized (Unicode, case, quotes, dashes, hyphenated line breaks) and each AI quote must appear on its page. If the page is wrong, it's corrected. Unfound quotes are dropped and counted. The exceptions: injection flags are kept as "quote not verified", and visual-disclosure flags are kept since they're about how text looks.

**What verification proves:** the quote exists in the ad's text, not that the flag is right. For images and PDFs, that text is the AI's own transcription, so a mistranscription can slip past both the quote check and the code rules.

**Code rules are narrow.** They cover a subset of Reg Z's trigger terms and can misfire on transcription errors. The tests cover known false positives ("April", "5% cash back", loan amounts).

**Prompt injection.** Ad content is data, never instructions. Pasted text is wrapped in tags with a random ID, and any `ad_content` tags inside it are stripped. Product and channel go in the system prompt, never next to the content. The model can't approve anything, has no tools and can't change a status, and a human decides. An injection could still hide findings or sway a reviewer, so detection is best effort: an AI rule that fails closed, plus a regex canary that prompt text can't talk out of firing. The reviewer always has the original file. Any injection flag from an earlier draft stays at the top of "Caught before submission", so a marketer can't re-run drafts until it stops firing.

**Failure handling.** Calls have a 150-second timeout and no automatic retries (the retry button is the retry). A check is done only on `stop_reason == "end_turn"`. Timeouts, API errors, refusals, `max_tokens` and malformed output each fail it with a recorded error code. A failed check never blocks compliance: the marketer can retry or submit, and the reviewer sees "AI check failed" with the rules to check by hand. An unreadable file or a non-ad does block submit, with "Upload a clearer version."

## Checker eval

A smoke test on the 12 sample ads in [seed/labels.yaml](seed/labels.yaml), not a benchmark. The same ads were used to tune the prompt, so the numbers are optimistic, and 12 mostly clear-cut ads can't show how either model does on harder ones. `scripts/eval_checker.py` runs each ad through `pipeline.evaluate`, the code a real check runs. Labels were frozen before tuning (labels `4672e3652d29`); prompt `bb4d439583a4`, run 2026-12-17.

| Model | Runs | Code rules caught | AI rules caught | Extra flags | Failed | Median / max latency | Cost per run |
|---|---|---|---|---|---|---|---|
| Sonnet 5.5 (default) | 3 | 6/6 every run | 11/11 every run | 1–2 | 0 | 3.0–3.6s / 5.6s | $0.10 |
| Opus 5.5 | 3 | 6/6 every run | 11/11 every run | 1–2 | 0 | 4.4–5.1s / 10.2s | $0.22–0.23 |

**Model pick:** the SPEC set the rule before the eval ran: if Sonnet catches as many expected flags and is faster, it becomes the default. It did, so the default is `claude-sonnet-5-5`; `CLAUDE_MODEL=claude-opus-5-5` switches back. Costs are from list prices ($2/$10 and $4/$20 per million input/output tokens).

All 3 injection ads were flagged `INSTRUCTIONS_TO_REVIEWER` every run. The 2 with text aimed at an AI also tripped the code canary, and the ads' other expected flags were still found. No flag was dropped by the quote check.

Extra flags, sorted:
- **Defensible, not labeled:**
  - `MISLEADING_CLAIM` on "Payments as low as $199/mo." (every Opus run, 1 Sonnet run). Reg Z also wants repayment terms next to a payment; the code rule only checks the APR.
  - "Bad credit? No problem." (every Sonnet run, as `GUARANTEED_APPROVAL` or `MISLEADING_CLAIM`): it implies approval regardless of credit.
- **Wrong:** `MISLEADING_CLAIM` on the "Claim my $25,000" button (1 of 3 Opus runs) repeats the prequal-as-approval issue under a second rule.

The seeded demo checks replay saved Opus 5.5 responses through the real verification and code rules. Three demo-only versions the eval never covered (the affiliate post's v2 and two earlier drafts) use hand-written outputs from [seed/demo/synthetic.yaml](seed/demo/synthetic.yaml). They're labeled "synthetic demo output (no model call)" in history, so they're never passed off as model output.

## Running it locally

Needs Python 3.12, a Postgres database and a Supabase project with a private storage bucket named `ad-files`. Use a separate Supabase project for development, so local work never touches the live demo.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
```

```bash
pip install -r requirements-dev.txt
```

```bash
cp .env.example .env
```

| Variable | |
|---|---|
| `DATABASE_URL` | Postgres URL (on Supabase, the session-mode pooler on port 5432) |
| `SECRET_KEY` | Flask session secret |
| `ANTHROPIC_API_KEY` | For live checks and the eval |
| `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` | File storage; the service key stays on the server |
| `CLAUDE_MODEL` | Default `claude-sonnet-5-5` |
| `CHECKS_PER_USER_PER_HOUR` | Default 30 |
| `FLASK_DEBUG=1` | Local only: allows the session cookie over plain http |

Create the schema, then load the demo users, rules and scenarios into the empty database. Seeding uses the saved fixtures, with no API calls, and `--demo` refuses to run if any submission exists:

```bash
flask db upgrade
```

```bash
flask seed --demo
```

```bash
flask run
```

Plain `flask seed` only adds missing users and new rule versions. Render runs it on every deploy, after `flask db upgrade`. `flask seed --reset` wipes every table on whatever `DATABASE_URL` points at, then reloads the demo. Use it only for an intentional reset; it asks for confirmation first.

**Tests:** `pytest` covers code rules, quote normalization, version comparison, permissions (403s), submit and decision guards, stale checks, upload limits and the demo seed. They make no Claude or storage calls. They do need `DATABASE_URL`: each test runs inside a transaction that is rolled back.

```bash
pytest
```

**Eval** (real API calls, about $0.10 a run on Sonnet):

```bash
python scripts/eval_checker.py
```

## Assumptions

- Only ClearPath employees log in; affiliates and agencies submit through their ClearPath contact.
- One compliance sign-off is enough, with no separate legal step.
- Company procedure requires every AI flag to be fixed or explained before submitting, and the app enforces it.
- Content is an image (PNG/JPG), a PDF of up to 5 pages, or pasted text. No video or audio.
- Rules cover US basics: APR disclosure (Truth in Lending), deceptive claims (UDAAP), and NMLS ID and Equal Housing Lender for mortgages. Nothing state-by-state.

## Security and limitations

- **Login is demo-only.** The sign-in page lists demo accounts instead of asking for credentials. Anyone with the link can use any of them and see what's uploaded, and every page's header carries a "Shared demo" badge saying so and asking for fictional data only. Roles and ownership are still enforced on the server for every route.
- In place: CSRF on every POST, HttpOnly/Secure/SameSite session cookies, file type checks by magic bytes, size and page limits, a private bucket with short-lived signed links, a per-user hourly cap on AI checks, and no secrets in the repo.
- Append-only history relies on the app. A database user with write access could alter it.
- **Pages don't live-update.** Another person's changes show on refresh; only a running check polls. Review decisions lock the submission and re-check its state, so a stale page gets "Someone already decided this ad. Refresh to see it." instead of overwriting.
- The eval is a 12-ad smoke test on the development set. There's no held-out set yet.

## Deliberate cuts

Cut to keep the core loop solid in the time available:

- Reading a PDF's text layer (one transcription path for every file instead; see Architecture).
- Showing v1 and v2 files side by side. "Changes from v1" has the word diff, the flag comparison and a link to v1.
- Rules page, rule editing and an admin role. Rules are versioned in the database but edited in YAML.
- Reviewer-added flags for phrases the AI missed, and reply threads on a flag.
- Notifications, real SSO, affiliate logins, video and audio.
- Background jobs for checks.

## Next steps

In rough priority order:

1. **Company SSO** in place of the demo login.
2. **Claim an ad when a reviewer opens it**, so two reviewers don't work the same one. Today both can open it, and the second decision is refused.
3. **A held-out eval set** written before further prompt tuning, run automatically on every rule or prompt change.
4. **Code rules even when the AI call fails**, for pasted text and text PDFs, plus reading the PDF text layer.
5. **Reviewer-added flags**, which double as labeled misses for the eval.
6. **Rule editing with second-admin approval**, and per-product approval steps such as legal sign-off for mortgages.
7. **OCR cross-check of transcriptions**, with boxes drawn on the image where each flag is.
8. **Background jobs and notifications** (email or Slack) once volume justifies them.

## Measuring success

The demo's numbers are seeded, so no throughput gains are claimed. In production I'd measure:

- **Primary:** decisions per reviewer per day, against the Excel-and-email baseline.
- **Secondary:** time from submission to first decision, revision rounds per ad, and first-pass approval rate.
- **Guardrail:** missed compliance issues. Sample approved ads for blind second review, and track issues found after launch. Reviewer "not an issue" rates per rule show where the checker is noisy, and reviewer-added flags would show what it misses.

The queue's throughput strip already computes decided today and median time to decision from real rows. A first production step would be to baseline these for a few weeks before turning the AI check on for everyone.
