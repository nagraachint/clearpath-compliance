# ClearPath Marketing Review: PRD

Status: draft, 2026-12-17

## Problem

ClearPath Financial (fictional) markets personal loans, credit cards and mortgage prequalification online, partly through affiliate partners. Compliance must approve every piece of marketing before it goes live.

Today that review runs on Excel and email. Reviewers read each piece line by line, comments sit in email threads, and status lives in a spreadsheet. Review is the bottleneck on growth.

## Goal

More pieces reviewed per reviewer per day, without letting non-compliant marketing through. The main metric is decisions per reviewer per day; the guardrail is missed compliance issues.

- **Less reviewer time per piece:** the AI flags likely issues, so the reviewer confirms instead of hunting.
- **Fewer revision rounds:** marketers fix obvious issues before compliance sees them.
- **No status chasing, every decision traceable:** one queue, full history.

## Users

| Role | Who | Can |
|---|---|---|
| Reviewer (primary) | Compliance analysts | Work the queue; mark each flag a real issue or not; approve, request changes, reject |
| Marketer | In-house marketers; affiliate managers submitting affiliate content | Upload and check, fix or explain flags, submit, resubmit |

Two principles:
- **Maker-checker:** whoever makes an ad can't approve it.
- **The AI flags, a human decides.** "No flags" never means approved.

## Assumptions

- Only ClearPath employees log in. Affiliates and agencies submit through their ClearPath contact.
- One compliance sign-off is enough; there's no separate legal step.
- Company procedure: every AI flag is fixed or explained before submitting. The app enforces this.
- Content is an image (PNG/JPG), a PDF (up to 5 pages) or pasted text. No video or audio.
- Rules cover US basics:
  - APR disclosure (Truth in Lending)
  - no deceptive claims (UDAAP)
  - for mortgages, Equal Housing Lender and an NMLS ID (state licensing and company policy)

  They are not state-by-state.

## Core flow

1. The marketer uploads an ad (image, PDF or text) and picks the product and channel (plus the affiliate partner, for affiliate content). Uploading runs the check.
2. The check flags issues. Each flag quotes the exact text and gives the page, rule, explanation and a suggested fix.
3. For each flag, they either fix it by uploading a new version, or explain why it's fine. They can't clear a flag.
4. Submit unlocks once the current version has a finished check and every flag is handled. Status becomes "in review." Exception: if the check failed, the marketer can still submit (see below).
5. The reviewer works the queue, which shows time waiting, resubmissions, severity and a small throughput strip. On each ad they see:
   - flags highlighted on the ad's text
   - the marketer's notes
   - a collapsed summary of what the AI caught before submission
6. The reviewer marks each flag a real issue or not, with an optional note. Then they approve, request changes with a comment, or reject. A flag marked a real issue blocks approval. After deciding, the next ad opens.
7. If changes are requested, the marketer uploads v2, which is checked, and resubmits. The reviewer sees:
   - their earlier comment
   - a word diff, with a link to open v1 (showing both files side by side was cut)
   - each flag marked **no longer flagged**, **still flagged** or **new**

   Flags are matched by rule: an APR flag on v1 but not v2 is "no longer flagged". If v2's check failed, it shows "not checked" instead.
8. Every action is recorded in the history.

If the AI check fails, the marketer sees an error and can retry. They can still submit, and the ad is marked "AI check failed, review manually." Compliance never stalls on a vendor outage. If the file itself can't be read, the marketer uploads a clearer version instead.

**Statuses:** draft → in review → changes requested → approved or rejected

## How the checker works

- **Hybrid rules:**
  - Code checks the clear-cut rules, for example a rate or payment mentioned without an APR, or a mortgage ad missing its NMLS ID.
  - The AI judges the rest, for example implied guaranteed approval, misleading claims, or an unsupported "lowest rates."
- **Order of a check:**
  1. **Get the ad's text.** Pasted text uses its own text. For images and PDFs, the AI writes out the text word for word, every page. (Reading a text PDF's own text was cut at build step 5; see the SPEC.)
  2. **Flag judgment issues.** In the same AI call, the AI flags the issues that need judgment. It sees the image itself, so it can catch visual problems like unreadable fine print.
  3. **Run code rules** on the text.
  4. **Check each quote.** Every AI flag quotes exact text, and the app confirms the quote appears in the text. Flags whose quote isn't found are dropped. Prompt-injection flags are the exception: they're kept and marked "quote not verified".
- **What the quote check proves:** the quote exists in the ad's text, not that the flag is right. For images and PDFs, that text is the AI's own transcription. If the transcription is wrong, the check won't catch it.
- **Prompt injection:**
  - **Submitted content is treated as data, never as instructions.**
  - **Detection is best effort.** The AI and a separate code check both flag text aimed at an AI reviewer.
  - **What doesn't depend on the AI:** it can't approve anything, has no tools and can't change a status, and a human decides. An injection could still hide findings or sway the reviewer, so the reviewer always has the original file.
- **Rules live in the database**, loaded from a starter file. Each check records which rule versions and which prompt version it used.

## Key concepts

- **Submission:** one ad across all its versions. It has a status.
- **Version:** one upload or one piece of pasted text, never edited. A fix is a new version. Reviewers see submitted versions as v1, v2 and so on; marketers also see Draft 1, Draft 2. Drafts are kept to show what the self-check caught.
- **Check:** one AI run on one version. Each version has at most one finished check.
- **Flag:** one issue, with its quote, page, rule, the marketer's note and the reviewer's call.
- **Review:** one reviewer's decision on one submitted version: approve, request changes or reject, with a comment.
- **Rule / rule version:** what gets checked. Every edit is a new version, so old flags point at the wording that caught them.
- **History:** an append-only log of who did what, and when.

## Scope

### P0: must ship

1. **Login:** demo "log in as" buttons for seeded users (the users table is the allowlist), Marketer and Reviewer roles, permissions enforced on the server. The login page says "Choose a demo account to explore the review workflow." and what each account can explore. Real sign-in is a next step (not shown in the interface).
2. **Submit:** image, PDF (up to 5 pages) or text, plus product and channel, and the affiliate partner for affiliate content. Users can start from a sample ad.
3. **AI check:**
   - hybrid rules
   - a vision model transcribes images and flags in one call
   - PDFs are transcribed by the AI, every page (reading their own text was cut at step 5)
   - quote verification
   - page numbers on flags
4. **Self-check:** fix or explain every flag; Submit enforces it and says what's left
5. **Review:**
   - a queue showing time waiting, resubmissions, highest severity and failed checks
   - a throughput strip: ads waiting, decided today, median time to decision, issues caught before submission
   - a review page: mark each flag a real issue or not; approve, request changes or reject. A real issue blocks approval. After deciding, the next ad opens.
6. **Resubmit as v2, with what changed:**
   - a link to open v1 (showing both files side by side was cut, cut order step 3)
   - a word diff
   - each flag marked no longer flagged, still flagged or new (matched by rule)
7. **History** on every submission, including the rule and prompt versions used
8. **Seeded demo data:**
   - waiting in the queue: a resubmitted v2, a prompt-injection attempt, a failed check and a clean ad
   - a "Load fresh demo ads" button once the queue is empty; a full reset is an operator-only command
9. **README:** problem, assumptions, how it works, how to run it, what was cut and why, next steps
10. **Deployed URL + GitHub repo**
11. **Checker tests:** 12 labeled sample ads, including prompt-injection variants and clean near-misses, run by one script. The README reports counts and the spread over 3 runs, framed as a smoke test, not a benchmark.
12. **Polish and security basics:**
    - loading, empty and error states
    - upload type and size checks
    - no secrets in the repo
    - AI calls limited per user per hour
    - a compact "Shared demo" badge in every page header, and "This is a shared demo. Anyone with access can view uploaded content. Use fictional data only." beside each upload form (first upload and revisions)

If behind schedule, cut in this order:
1. The "caught before submission" summary shrinks to counts only
2. PDF (the mortgage mailer becomes an image)
3. The side-by-side images (keep the word diff and flag comparison)
4. The test script runs once instead of 3 times

### Stretch, in order

1. Read-only Rules page
2. Rule editing, rule version history and an Admin role
3. Reviewer flags a phrase the AI missed
4. Reply threads on a flag
5. RAG search of past decisions: similar ads that were approved or rejected, and why

### Next steps: not built

- **Rule-change approval:** a second admin signs off before a rule edit goes live
- **Automatic evals:** run the labeled test ads on every rule or prompt edit, against a held-out set written before any prompt tuning
- **Approval steps per product:** e.g. legal sign-off for mortgage
- **Affiliate and agency logins**, scoped to their own content
- **Company single sign-on** in place of the demo login
- **RAG to retrieve rules** once there are hundreds, e.g. state-by-state
- **Full throughput dashboard:** trends, revision rounds per piece, first-pass approval rate (v1 has a small strip on the queue)
- **Code rules run even when the AI call fails**, for pasted text and text PDFs
- **Notifications:** email or Slack
- **Video and audio ads**
- **OCR:** cross-check the AI's transcription against the image, and draw boxes on the image where each flag is
- **Background jobs** for checks, in place of running them inside the request
- **Carry marketer notes forward** to the matching flag on the next draft
- **Tall screenshots** sliced into tiles instead of rejected

## Decided in the spec

Stack, hosting, AI model, auth provider, file storage, and the full data model.
