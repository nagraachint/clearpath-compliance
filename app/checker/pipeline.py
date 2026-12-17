"""Runs one check end to end: rate limit, running row, AI call, code rules, verify, finish."""
import logging
import os
import uuid
from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from .. import files, workflow
from ..models import DISPLAY_TZ, UNREADABLE, Check, Event, Flag, Rule, Version, db, now
from . import ai, code_rules
from .verify import verify_flags

log = logging.getLogger(__name__)
STALE_AFTER = timedelta(minutes=3)


class CheckRefused(Exception):
    """Shown to the user as is."""


def applicable_rules(product, content_type):
    """The latest version of every rule that applies to this product and content type."""
    rules = db.session.scalars(db.select(Rule).order_by(Rule.key)).all()
    latest = [r.versions[-1] for r in rules if r.versions]
    return [rv for rv in latest if product in rv.applies_to and content_type in rv.content_types]


def expire_stale():
    """Marks checks running for over 3 minutes failed. Their request died (a deploy, a crash),
    and a check stuck on running would block its draft forever. The AI call times out at 150s."""
    expired = db.session.execute(
        update(Check)
        .where(Check.status == "running", Check.started_at < now() - STALE_AFTER)
        .values(status="failed", error_code="stale", error="No result after 3 minutes", finished_at=now())
        .returning(Check.id, Check.version_id, Check.triggered_by)
    ).all()
    for check_id, version_id, user_id in expired:
        db.session.add(Event(
            submission_id=db.session.get(Version, version_id).submission_id, version_id=version_id,
            actor_id=user_id, action="check_failed",
            details={"check_id": str(check_id), "flags": 0, "error_code": "stale"},
        ))
    if expired:
        db.session.commit()


def run_check(version, user, file_bytes=None):
    """Synchronous: returns once the check is done or failed. Raises CheckRefused before starting.
    The submission is locked only until the running row commits, never during the AI call."""
    limit = int(os.environ.get("CHECKS_PER_USER_PER_HOUR") or 30)
    recent = db.session.scalars(
        db.select(Check.started_at)
        .where(Check.triggered_by == user.id, Check.started_at > now() - timedelta(hours=1))
        .order_by(Check.started_at)
    ).all()
    if len(recent) >= limit:
        at = (recent[0] + timedelta(hours=1)).astimezone(DISPLAY_TZ).strftime("%-I:%M %p").lower()
        raise CheckRefused(f"You've run {limit} checks this hour. You can run another at {at}.")

    expire_stale()

    # Locked so Submit can't land between "is this the current draft" and the running row:
    # Submit either goes first (and this refuses) or sees the running check (and waits).
    sub = workflow.lock_submission(version.submission_id)
    try:
        workflow.require_open_draft(sub, version)
    except workflow.WorkflowError as e:
        db.session.rollback()
        raise CheckRefused(str(e))

    # Everything the AI call needs, read now: no ORM access (and no held connection) during it.
    rule_versions = applicable_rules(sub.product, version.content_type)
    rules = [{"id": rv.id, "key": rv.rule.key, "name": rv.rule.name, "kind": rv.kind,
              "description": rv.description, "quote_policy": rv.quote_policy} for rv in rule_versions]
    job = {
        "check_id": uuid.uuid4(), "user_id": user.id, "submission_id": sub.id, "version_id": version.id,
        "product": sub.product, "channel": sub.channel, "content_type": version.content_type,
        "text_body": version.text_body, "file_path": version.file_path, "page_count": version.page_count or 1,
    }
    db.session.add(Check(
        id=job["check_id"], version_id=version.id, triggered_by=user.id, status="running",
        text_source="pasted" if version.content_type == "text" else "ai_transcription",
        rule_versions=rule_versions,
    ))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise CheckRefused("This draft already has a check running or finished.")

    try:
        outcome = evaluate(job, rules, file_bytes)
    except Exception as e:
        log.exception("check %s crashed", job["check_id"])
        outcome = {"status": "failed", "error_code": "invalid_response", "error": f"Internal error: {e}"}
    try:
        _finish(job, outcome)
    except Exception as e:
        log.exception("saving check %s failed", job["check_id"])
        db.session.rollback()
        _finish(job, {"status": "failed", "error_code": "invalid_response", "error": f"Couldn't save the result: {e}"})
    return job["check_id"]


def evaluate(job, rules, file_bytes=None):
    """Everything after the running row, with no database access: the eval script runs this too."""
    ai_rules = [r for r in rules if r["kind"] == "ai"]
    common = {"product": job["product"], "channel": job["channel"],
              "content_type": job["content_type"], "rules": ai_rules}
    if job["content_type"] == "text":
        result = ai.review("text", text=job["text_body"], **common)
    else:
        data = file_bytes if file_bytes is not None else files.fetch(job["file_path"])
        if job["content_type"] == "image":
            data, media_type = files.prepare_for_model(data)
        else:
            media_type = "application/pdf"
        result = ai.review("file", data=data, media_type=media_type, page_count=job["page_count"], **common)

    outcome = {
        "raw_response": result.raw, "model": result.model, "effort": result.effort,
        "prompt_sha": result.prompt_sha, "stop_reason": result.stop_reason,
        "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
        "latency_ms": result.latency_ms, "flags": [],
    }
    if not result.ok:
        return {**outcome, "status": "failed", "error_code": result.error_code, "error": result.error}

    out = result.output
    if job["content_type"] == "text":
        raw_pages = [{"page": 1, "text": job["text_body"]}]
        # Quotes are checked against the text the model saw; code rules see the raw text,
        # so the injection canary still catches stripped ad_content tags.
        pages = [{"page": 1, "text": ai.strip_ad_tags(job["text_body"])}]
    else:
        raw_pages = pages = out["pages"]
    outcome.update(status="done", legibility=out["legibility"], extracted_pages=pages)
    if out["legibility"] in UNREADABLE:
        return outcome
    if error := _transcription_error(job, pages):
        return {**outcome, "status": "failed", "error_code": "invalid_response", "error": error}
    by_key = {r["key"]: r for r in ai_rules}
    kept, dropped = verify_flags(out["flags"], pages, by_key)
    code = code_rules.run([r for r in rules if r["kind"] == "code"], raw_pages)
    outcome.update(flags=code + kept, dropped_flag_count=dropped)
    return outcome


def _transcription_error(job, pages):
    if job["content_type"] == "text":
        return None
    if not any(p["text"].strip() for p in pages):
        # Code rules on no text would report every required element missing.
        return "The transcription has no text"
    if job["content_type"] == "pdf":
        # A skipped page would hide its flags and its text from the reviewer.
        got = sorted(p["page"] for p in pages)
        if got != list(range(1, job["page_count"] + 1)):
            return f"Transcribed pages {got}, expected 1 to {job['page_count']}"
    return None


def _finish(job, outcome):
    flags = outcome.pop("flags", [])
    outcome.update(finished_at=now(), build_sha=os.environ.get("RENDER_GIT_COMMIT"))
    updated = db.session.execute(
        update(Check).where(Check.id == job["check_id"], Check.status == "running").values(**outcome)
    ).rowcount
    if not updated:
        # Marked stale while we waited; the late answer changes nothing.
        db.session.rollback()
        return
    for f in flags:
        db.session.add(Flag(check_id=job["check_id"], **f))
    db.session.add(Event(
        submission_id=job["submission_id"], version_id=job["version_id"], actor_id=job["user_id"],
        action="check_" + outcome["status"],
        details={"check_id": str(job["check_id"]), "flags": len(flags), "error_code": outcome.get("error_code")},
    ))
    db.session.commit()
