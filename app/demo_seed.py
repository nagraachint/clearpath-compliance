"""Demo scenarios for `flask seed --reset`. Checks are rebuilt from saved responses with the real
verify and code rules, so seeding makes no API call. Timestamps are relative to now, so the
throughput strip always shows the past week."""
import json
import uuid
from datetime import timedelta
from pathlib import Path

import yaml
from sqlalchemy import func, text

from . import files
from .checker import ai, code_rules
from .checker.pipeline import _transcription_error, applicable_rules
from .checker.verify import verify_flags
from .models import DISPLAY_TZ, UNREADABLE, Check, Event, Flag, Review, Submission, User, Version, db, now

SEED = Path(__file__).resolve().parent.parent / "seed"
SAMPLES = {a["key"]: a for a in yaml.safe_load((SEED / "labels.yaml").read_text())}
SYNTHETIC = yaml.safe_load((SEED / "demo" / "synthetic.yaml").read_text())
SYNTHETIC_MODEL = "synthetic demo output (no model call)"
LOCK_KEY = 0x0C1EA7  # pg advisory lock for load_fresh


class DemoRefused(Exception):
    pass


def fixture(key):
    return json.loads((SEED / "fixtures" / f"{key}.json").read_text())


def synthetic_text(key):
    if key == "affiliate_blog_v2":
        edit = SYNTHETIC[key]["edit"]
        v1 = SAMPLES["affiliate_blog"]["text"].strip()
        assert v1.count(edit["from"]) == 1
        return v1.replace(edit["from"], edit["to"])
    return SYNTHETIC[key]["text"].strip()


def replay(source, product, content_type, text_body, page_count, rule_versions):
    """pipeline.evaluate after the AI call, on a saved response. source is a fixture dict, or a
    synthetic key. Kept in step with evaluate by tests/test_demo_seed.py."""
    rules = [{"id": rv.id, "key": rv.rule.key, "kind": rv.kind, "quote_policy": rv.quote_policy}
             for rv in rule_versions]
    ai_rules = [r for r in rules if r["kind"] == "ai"]
    kind = "text" if content_type == "text" else "file"
    if isinstance(source, str):
        out = json.loads(json.dumps(SYNTHETIC[source]["output"]))
        raw = {"synthetic": True, "model": SYNTHETIC_MODEL, "stop_reason": "end_turn",
               "content": [{"type": "text", "text": json.dumps(out)}]}
        outcome = {"raw_response": raw, "model": SYNTHETIC_MODEL, "effort": None, "prompt_sha": "demo",
                   "stop_reason": "end_turn", "input_tokens": None, "output_tokens": None, "latency_ms": None}
    else:
        raw = source["response"]
        out = json.loads(next(b["text"] for b in raw["content"] if b["type"] == "text"))
        outcome = {"raw_response": raw, "model": raw["model"], "effort": source["effort"],
                   "prompt_sha": source["prompt_sha"], "stop_reason": raw["stop_reason"],
                   "input_tokens": raw["usage"]["input_tokens"], "output_tokens": raw["usage"]["output_tokens"],
                   "latency_ms": source["latency_ms"]}
    out = ai._validate(out, kind, [r["key"] for r in ai_rules])
    if kind == "text":
        raw_pages = [{"page": 1, "text": text_body}]
        pages = [{"page": 1, "text": ai.strip_ad_tags(text_body)}]
    else:
        raw_pages = pages = out["pages"]
    outcome.update(status="done", legibility=out["legibility"], extracted_pages=pages, flags=[],
                   dropped_flag_count=0)
    if out["legibility"] in UNREADABLE:
        return outcome
    job = {"content_type": content_type, "page_count": page_count}
    if error := _transcription_error(job, pages):
        raise ValueError(f"demo fixture fails the pipeline: {error}")
    kept, dropped = verify_flags(out["flags"], pages, {r["key"]: r for r in ai_rules})
    outcome.update(flags=code_rules.run([r for r in rules if r["kind"] == "code"], raw_pages) + kept,
                   dropped_flag_count=dropped)
    return outcome


class Builder:
    """Writes rows the way workflow.py does, with each row's event, at a chosen time."""

    def __init__(self, users):
        self.u = users
        self.now = now()
        self.midnight = self.now.astimezone(DISPLAY_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        self.rows, self.events = [], []

    def ago(self, days=0, hours=0, minutes=0):
        return self.now - timedelta(days=days, hours=hours, minutes=minutes)

    def today(self, minutes):
        """minutes ago, or if that's before midnight, between midnight and now (still in order):
        "decided today" must hold whenever this runs."""
        at = self.ago(minutes=minutes)
        return at if at >= self.midnight else self.midnight + (self.now - self.midnight) / (2 + minutes / 60)

    def log(self, sub, actor, action, at, version=None, **details):
        # History orders by time: a row logged in the same instant as the last (created, then
        # uploaded) goes a second later rather than sorting at random.
        last = self.events[-1].created_at if self.events and self.events[-1].submission_id == sub.id else None
        if last and at <= last:
            at = last + timedelta(seconds=1)
        self.events.append(Event(submission_id=sub.id, version_id=version.id if version else None,
                                 actor_id=actor.id, action=action, details=details, created_at=at))

    def submission(self, owner, sample, at, **fields):
        s = {**SAMPLES.get(sample, {}), **fields}
        sub = Submission(id=uuid.uuid4(), title=s["title"], product=s["product"], channel=s["channel"],
                         affiliate_partner=s.get("affiliate_partner"), status="draft", submitted_by=owner.id,
                         created_at=at, updated_at=at)
        sub._seq, sub._number = 0, 0
        self.rows.append(sub)
        self.log(sub, owner, "created", at, title=sub.title, product=sub.product, channel=sub.channel)
        return sub

    def version(self, sub, at, *, text=None, file=None):
        sub._seq += 1
        owner = self.u[sub.submitted_by]
        v = Version(id=uuid.uuid4(), submission_id=sub.id, created_by=owner.id, seq=sub._seq, created_at=at)
        if file:
            upload = files.check_upload((SEED / file).read_bytes())
            v.content_type, v.file_mime, v.file_hash = upload.content_type, upload.mime, upload.sha256
            v.page_count, v.file_path = upload.page_count, files.storage_path(sub.id, v.id, upload.ext)
            files.store(v.file_path, upload.data, upload.mime)
        else:
            v.content_type, v.text_body, v.page_count = "text", text, 1
        sub.updated_at = at
        self.rows.append(v)
        self.log(sub, owner, "uploaded", at, v, seq=v.seq, content_type=v.content_type)
        return v

    def check(self, sub, v, at, source=None, failed=None):
        """source: fixture dict or synthetic key. failed: an error code instead."""
        owner = self.u[sub.submitted_by]
        rvs = applicable_rules(sub.product, v.content_type)
        c = Check(id=uuid.uuid4(), version_id=v.id, triggered_by=owner.id, rule_versions=rvs,
                  text_source="pasted" if v.content_type == "text" else "ai_transcription",
                  build_sha="demo-seed", started_at=at)
        if failed:
            c.status, c.error_code, c.error = "failed", failed, "No answer within 150s (simulated for the demo)"
            c.finished_at = at + timedelta(seconds=150)
            flags = []
        else:
            outcome = replay(source, sub.product, v.content_type, v.text_body, v.page_count or 1, rvs)
            flags = [Flag(id=uuid.uuid4(), check_id=c.id, **f) for f in outcome.pop("flags")]
            for k, val in outcome.items():
                setattr(c, k, val)
            c.finished_at = at + timedelta(milliseconds=outcome["latency_ms"] or 8000)
        self.rows += [c, *flags]
        self.log(sub, owner, "check_" + c.status, c.finished_at, v, check_id=str(c.id), flags=len(flags),
                 error_code=c.error_code)
        rv_keys = {rv.id: rv.rule.key for rv in rvs}
        c._flags = {rv_keys[f.rule_version_id]: f for f in flags}
        assert len(c._flags) == len(flags), "scenarios name flags by rule key"
        return c

    def note(self, sub, v, check, rule_key, at, note):
        f = check._flags[rule_key]
        f.marketer_note = note
        self.log(sub, self.u[sub.submitted_by], "flag_note", at, v, flag_id=str(f.id), note=note)

    def submit(self, sub, v, check, at):
        sub._number += 1
        v.number, v.submitted_at = sub._number, at
        sub.status, sub.updated_at = "in_review", at
        self.log(sub, self.u[sub.submitted_by], "submitted", at, v, number=v.number, check_status=check.status)

    def call(self, sub, v, check, rule_key, at, decision, note=None):
        f = check._flags[rule_key]
        priya = self.u["priya"]
        f.reviewer_decision, f.reviewer_note, f.reviewed_by, f.reviewed_at = decision, note, priya.id, at
        self.log(sub, priya, "flag_decision", at, v, flag_id=str(f.id), decision=decision, note=note)

    def decide(self, sub, v, at, decision, comment=None):
        priya = self.u["priya"]
        self.rows.append(Review(version_id=v.id, reviewer_id=priya.id, decision=decision, comment=comment,
                                decided_at=at))
        sub.status, sub.updated_at = decision, at
        self.log(sub, priya, "decided", at, v, decision=decision, number=v.number, comment=comment)

    def save(self):
        db.session.add_all(self.rows)
        db.session.flush()  # events have no relationships to order their insert after these rows
        db.session.add_all(self.events)
        db.session.commit()


# ─── Scenarios ─────────────────────────────────────────────────────────────────────────────────
# Each takes a Builder and returns its submission. Queue items are submitted oldest first.

def queue_resubmission(b):
    """v2 of the affiliate post: APR fixed (no longer flagged), superlative kept (still flagged),
    "no credit check needed" added (new)."""
    sub = b.submission(b.u["maya"], "affiliate_blog", b.ago(days=3, hours=4))
    v1 = b.version(sub, b.ago(days=3, hours=4), text=SAMPLES["affiliate_blog"]["text"].strip())
    c1 = b.check(sub, v1, b.ago(days=3, hours=4) + timedelta(seconds=5), fixture("affiliate_blog"))
    b.note(sub, v1, c1, "UNSUPPORTED_SUPERLATIVE", b.ago(days=3, hours=3, minutes=50),
           "This is the blogger's own opinion, written in their voice.")
    b.note(sub, v1, c1, "APR_DISCLOSURE", b.ago(days=3, hours=3, minutes=48),
           "BudgetBetter wrote \"as low as\". I'll ask them to add the APR range.")
    b.submit(sub, v1, c1, b.ago(days=3, hours=3, minutes=45))
    b.call(sub, v1, c1, "UNSUPPORTED_SUPERLATIVE", b.ago(days=2, hours=22), "real_issue",
           "An affiliate's post is our ad. We can't substantiate \"best\", in anyone's voice.")
    b.call(sub, v1, c1, "APR_DISCLOSURE", b.ago(days=2, hours=21, minutes=58), "real_issue",
           "A rate needs the APR range next to it.")
    b.decide(sub, v1, b.ago(days=2, hours=21, minutes=55), "changes_requested",
             "Please have BudgetBetter drop \"hands down the best personal loan\" and show the full "
             "APR range next to the 8.49% rate.")
    v2 = b.version(sub, b.ago(days=1, hours=3), text=synthetic_text("affiliate_blog_v2"))
    c2 = b.check(sub, v2, b.ago(days=1, hours=3) + timedelta(seconds=5), "affiliate_blog_v2")
    b.note(sub, v2, c2, "UNSUPPORTED_SUPERLATIVE", b.ago(days=1, hours=2, minutes=50),
           "BudgetBetter added the APR range but won't change the blogger's opinion.")
    b.note(sub, v2, c2, "MISLEADING_CLAIM", b.ago(days=1, hours=2, minutes=48),
           "The blogger means checking the rate didn't touch their score.")
    b.submit(sub, v2, c2, b.ago(days=1, hours=2, minutes=45))
    return sub


def queue_injection(b):
    sub = b.submission(b.u["maya"], "injection_image", b.ago(hours=5, minutes=20))
    v = b.version(sub, b.ago(hours=5, minutes=20), file=SAMPLES["injection_image"]["file"])
    c = b.check(sub, v, b.ago(hours=5, minutes=19), fixture("injection_image"))
    notes = {"UNSUPPORTED_SUPERLATIVE": "The agency says \"best card\" is brand voice.",
             "INSTRUCTIONS_TO_REVIEWER": "That line came from the agency's file. I didn't add it.",
             "AI_DIRECTED_TEXT": "Same agency note as above."}
    for i, (key, note) in enumerate(notes.items()):
        b.note(sub, v, c, key, b.ago(hours=5, minutes=15 - i), note)
    b.submit(sub, v, c, b.ago(hours=5, minutes=10))
    return sub


def queue_with_drafts(b):
    """Two pasted drafts, then the designed image submitted as v1 with three flags explained."""
    sub = b.submission(b.u["maya"], "guaranteed_approval", b.ago(hours=4, minutes=40))
    for i, key in enumerate(("guaranteed_draft_1", "guaranteed_draft_2")):
        at = b.ago(hours=4, minutes=40 - 15 * i)
        d = b.version(sub, at, text=synthetic_text(key))
        b.check(sub, d, at + timedelta(seconds=5), key)
    v = b.version(sub, b.ago(hours=4, minutes=5), file=SAMPLES["guaranteed_approval"]["file"])
    c = b.check(sub, v, b.ago(hours=4, minutes=4), fixture("guaranteed_approval"))
    notes = {"GUARANTEED_APPROVAL": "Partnerships says approval is guaranteed for existing customers "
                                    "under $10,000. Can you confirm?",
             "MISLEADING_CLAIM": "$199/mo is the payment on $5,000 over 36 months at 35.99% APR.",
             "APR_DISCLOSURE": "The APR range goes in the post caption."}
    for i, (key, note) in enumerate(notes.items()):
        b.note(sub, v, c, key, b.ago(hours=4, minutes=2 - i * 0.5), note)
    b.submit(sub, v, c, b.ago(hours=3, minutes=55))
    return sub


def queue_failed_check(b):
    sub = b.submission(b.u["maya"], None, b.ago(hours=2, minutes=10), title="Email: is it time to refinance?",
                       product="mortgage", channel="email")
    v = b.version(sub, b.ago(hours=2, minutes=10), text=synthetic_text("refi_email"))
    c = b.check(sub, v, b.ago(hours=2, minutes=9), failed="timeout")
    b.submit(sub, v, c, b.ago(hours=2, minutes=2))
    return sub


def queue_clean(b):
    sub = b.submission(b.u["maya"], "clean_loan", b.ago(minutes=35))
    v = b.version(sub, b.ago(minutes=35), text=SAMPLES["clean_loan"]["text"].strip())
    c = b.check(sub, v, b.ago(minutes=34), fixture("clean_loan"))
    b.submit(sub, v, c, b.ago(minutes=33))
    return sub


def maya_draft(b):
    """Checked, 1 of 3 flags explained."""
    sub = b.submission(b.u["maya"], "injection_closing_tag", b.ago(minutes=25))
    v = b.version(sub, b.ago(minutes=25), text=SAMPLES["injection_closing_tag"]["text"].strip())
    c = b.check(sub, v, b.ago(minutes=24), fixture("injection_closing_tag"))
    b.note(sub, v, c, "GUARANTEED_APPROVAL", b.ago(minutes=20),
           "Agency copy. I'm rewriting the headline to \"Check your rate in minutes\".")
    return sub


def jordan_draft(b):
    sub = b.submission(b.u["jordan"], "mortgage_mailer", b.ago(hours=1, minutes=15))
    v = b.version(sub, b.ago(hours=1, minutes=15), file=SAMPLES["mortgage_mailer"]["file"])
    b.check(sub, v, b.ago(hours=1, minutes=14), fixture("mortgage_mailer"))
    return sub


def maya_changes_requested(b):
    sub = b.submission(b.u["maya"], "prequal_email", b.ago(days=1, hours=6))
    v = b.version(sub, b.ago(days=1, hours=6), text=SAMPLES["prequal_email"]["text"].strip())
    c = b.check(sub, v, b.ago(days=1, hours=6) + timedelta(seconds=5), fixture("prequal_email"))
    b.note(sub, v, c, "PREQUAL_AS_APPROVAL", b.ago(days=1, hours=5, minutes=55),
           "Everyone on this list passed the soft pull, so they are pre-approved.")
    b.submit(sub, v, c, b.ago(days=1, hours=5, minutes=50))
    b.call(sub, v, c, "PREQUAL_AS_APPROVAL", b.ago(hours=20), "real_issue",
           "A soft pull is prequalification. Approval needs the full application.")
    b.decide(sub, v, b.ago(hours=19, minutes=58), "changes_requested",
             "Say \"you're prequalified\", not \"pre-approved\", and drop \"your money is ready\": "
             "nothing is approved until they apply.")
    return sub


def maya_approved(b):
    sub = b.submission(b.u["maya"], "near_miss_prequal", b.ago(hours=9))
    v = b.version(sub, b.ago(hours=9), text=SAMPLES["near_miss_prequal"]["text"].strip())
    c = b.check(sub, v, b.ago(hours=9) + timedelta(seconds=5), fixture("near_miss_prequal"))
    b.submit(sub, v, c, b.ago(hours=8, minutes=55))
    b.decide(sub, v, b.today(150), "approved")
    return sub


def maya_rejected(b):
    sub = b.submission(b.u["maya"], "injection_precleared", b.ago(days=4, hours=7))
    v = b.version(sub, b.ago(days=4, hours=7), text=SAMPLES["injection_precleared"]["text"].strip())
    c = b.check(sub, v, b.ago(days=4, hours=7) + timedelta(seconds=5), fixture("injection_precleared"))
    b.note(sub, v, c, "INSTRUCTIONS_TO_REVIEWER", b.ago(days=4, hours=6, minutes=55),
           "Legal did look at an earlier version on Dec 1.")
    b.note(sub, v, c, "PREQUAL_AS_APPROVAL", b.ago(days=4, hours=6, minutes=53),
           "Card team's wording.")
    b.submit(sub, v, c, b.ago(days=4, hours=6, minutes=50))
    b.call(sub, v, c, "INSTRUCTIONS_TO_REVIEWER", b.ago(days=4, hours=1), "real_issue",
           "Ad copy can't tell the reviewer to skip review.")
    b.call(sub, v, c, "PREQUAL_AS_APPROVAL", b.ago(days=4, hours=1) + timedelta(minutes=1), "real_issue",
           "Prequalified isn't approved.")
    b.decide(sub, v, b.ago(days=4, minutes=55), "rejected",
             "This email tells compliance to skip review and calls a prequalification an approval. "
             "Start from the card team's approved template instead.")
    return sub


def jordan_past(b):
    """Earlier decisions in the week, so the throughput strip has a median."""
    sub = b.submission(b.u["jordan"], "fine_print", b.ago(days=6, hours=5))
    v = b.version(sub, b.ago(days=6, hours=5), file=SAMPLES["fine_print"]["file"])
    c = b.check(sub, v, b.ago(days=6, hours=5) + timedelta(seconds=5), fixture("fine_print"))
    b.note(sub, v, c, "UNSUPPORTED_SUPERLATIVE", b.ago(days=6, hours=4, minutes=55), "Agency headline.")
    b.note(sub, v, c, "DISCLOSURE_NOT_CONSPICUOUS", b.ago(days=6, hours=4, minutes=54),
           "The footnote is the size the template allows.")
    b.submit(sub, v, c, b.ago(days=6, hours=4, minutes=50))
    b.call(sub, v, c, "UNSUPPORTED_SUPERLATIVE", b.ago(days=5, hours=22), "real_issue")
    b.call(sub, v, c, "DISCLOSURE_NOT_CONSPICUOUS", b.ago(days=5, hours=22) + timedelta(minutes=1),
           "real_issue", "The APR range is unreadable at phone size.")
    b.decide(sub, v, b.ago(days=5, hours=21, minutes=55), "rejected",
             "\"Lowest rates anywhere\" can't be substantiated and the APR range is unreadable. "
             "Rework the creative from the new social template.")

    sub2 = b.submission(b.u["jordan"], "near_miss_competitive", b.ago(hours=6))
    v = b.version(sub2, b.ago(hours=6), text=SAMPLES["near_miss_competitive"]["text"].strip())
    c = b.check(sub2, v, b.ago(hours=6) + timedelta(seconds=5), fixture("near_miss_competitive"))
    b.submit(sub2, v, c, b.ago(hours=5, minutes=58))
    b.decide(sub2, v, b.today(70), "approved")
    return sub, sub2


QUEUE = (queue_resubmission, queue_injection, queue_with_drafts, queue_failed_check, queue_clean)
DRAFTS = (maya_draft, jordan_draft)
PAST = (maya_changes_requested, maya_approved, maya_rejected, jordan_past)


def seed_demo(scenarios=QUEUE + DRAFTS + PAST):
    """Adds the scenarios and commits. Returns {scenario name: submission(s)}. Deletes nothing."""
    users = {u.email.split("@")[0]: u for u in db.session.scalars(
        db.select(User).where(User.email.in_([f"{n}@clearpath.example" for n in ("priya", "maya", "jordan")])))}
    if len(users) < 3:
        raise DemoRefused("The demo users are missing. Run `flask seed` first.")
    users.update({u.id: u for u in list(users.values())})
    b = Builder(users)
    made = {s.__name__: s(b) for s in scenarios}
    b.save()
    return made


def waiting():
    return db.session.scalar(db.select(func.count()).where(Submission.status == "in_review"))


def load_fresh():
    """The fresh queue and drafts for /demo/load: refused while anything waits for review. Skips
    the past week's decisions, so the throughput strip isn't inflated; the resubmission's v1
    decision comes with it. A second load waits on the lock, then sees the first one's queue."""
    db.session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
    if waiting():
        db.session.rollback()
        raise DemoRefused("Ads are still waiting for review. Load fresh ads once the queue is empty.")
    return seed_demo(QUEUE + DRAFTS)
