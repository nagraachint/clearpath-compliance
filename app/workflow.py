"""State changes. Each runs in one transaction with its event row."""
import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError

from . import files
from .checker.verify import find_span
from .models import (CHANNELS, FLAG_DECISIONS, PRODUCTS, REVIEW_DECISIONS, SEVERITIES, Check, Event, Review,
                     Submission, Version, db, now)

log = logging.getLogger(__name__)
EDITABLE = ("draft", "changes_requested")
DECIDED = "Someone already decided this ad. Refresh to see it."
NEEDS_NOTE = "Say in the note why this isn't an issue. It was marked a real issue."
CALL_CHANGED = "Another reviewer changed this flag. Refresh to see their call."
DECIDED_AS = {"approved": "Approved", "changes_requested": "Requested changes on", "rejected": "Rejected"}


class WorkflowError(Exception):
    """A rule the user broke; the message is shown to them. status 409 means a stale page."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass
class Draft:
    """The latest version and what Submit still needs."""
    version: Version
    check: Check | None = None
    flags: list = field(default_factory=list)
    handled: int = 0
    blockers: list = field(default_factory=list)

    @property
    def ready(self):
        return not self.blockers


def live_check(version):
    """The done check if there is one, else the newest. None if never checked."""
    done = [c for c in version.checks if c.status == "done"]
    return done[0] if done else (version.checks[-1] if version.checks else None)


def is_missing(flag):
    """A code rule found a required element missing: there's nothing in the ad to quote."""
    return flag.source == "code" and not flag.quote


def ordered_flags(check):
    """Quoted flags in the ad's reading order, then visual issues, then missing elements. Rows
    have no insert order, so without a full key the numbering would change between page loads."""
    texts = {p["page"]: p["text"] for p in check.extracted_pages or []}

    def key(f):
        span = find_span(texts.get(f.page, ""), f.quote) if f.quote else None
        return (is_missing(f), not f.quote, f.page or 0, span[0] if span else 0, str(f.id))
    return sorted(check.flags, key=key)


def draft_state(sub):
    latest = sub.versions[-1]
    state = Draft(latest)
    state.check = check = live_check(latest)
    if check is not None and check.status == "done":
        state.flags = ordered_flags(check)
        state.handled = sum(1 for f in state.flags if f.marketer_note)
    if latest.number is not None:
        state.blockers.append("Upload a new version that addresses the feedback.")
        return state
    if check is None:
        state.blockers.append("Run the check on this draft.")
    elif check.status == "running":
        state.blockers.append("Wait for the check to finish.")
    elif check.status == "done":
        if check.unreadable:
            state.blockers.append("We couldn't read this file. Upload a clearer version.")
        left = len(state.flags) - state.handled
        if left:
            rest = ("Explain the remaining flag, or upload a new version that fixes it." if left == 1 else
                    f"Explain the remaining {left} flags, or upload a new version that fixes them.")
            state.blockers.append(f"{state.handled} of {len(state.flags)} flags handled. {rest}")
    return state


def lock_submission(sub_id):
    # Everything read before the lock (flags, checks, versions) may be stale: expire it all so the
    # guards after this run on what's committed now, not the copies loaded earlier in the request.
    db.session.flush()
    db.session.expire_all()
    return db.session.scalars(
        db.select(Submission).where(Submission.id == sub_id).with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _log(sub, user, action, version=None, **details):
    db.session.add(Event(submission_id=sub.id, version_id=version.id if version else None,
                         actor_id=user.id, action=action, details=details))


def _new_version(sub, user, seq, upload=None, text=None):
    version = Version(id=uuid.uuid4(), submission_id=sub.id, created_by=user.id, seq=seq)
    if upload:
        version.content_type = upload.content_type
        version.file_path = files.storage_path(sub.id, version.id, upload.ext)
        version.file_hash, version.file_mime, version.page_count = upload.sha256, upload.mime, upload.page_count
        # Upload before commit: a storage failure leaves no row behind.
        try:
            files.store(version.file_path, upload.data, upload.mime)
        except files.StorageError:
            log.exception("storing %s failed", version.file_path)
            raise WorkflowError("We couldn't save the file. Try again in a minute.", 503)
    else:
        version.content_type, version.text_body, version.page_count = "text", text, 1
    db.session.add(version)
    db.session.flush()  # events have no relationship to order their insert after this row
    _log(sub, user, "uploaded", version, seq=seq, content_type=version.content_type)
    return version


def create_submission(user, title, product, channel, affiliate_partner, upload=None, text=None):
    title = (title or "").strip()
    affiliate_partner = (affiliate_partner or "").strip() or None
    if not title:
        raise WorkflowError("Give the ad a title.")
    if product not in PRODUCTS or channel not in CHANNELS:
        raise WorkflowError("Pick a product and a channel.")
    if channel == "affiliate" and not affiliate_partner:
        raise WorkflowError("Name the affiliate partner.")
    if channel != "affiliate":
        affiliate_partner = None
    sub = Submission(id=uuid.uuid4(), title=title[:200], product=product, channel=channel,
                     affiliate_partner=affiliate_partner, status="draft", submitted_by=user.id)
    db.session.add(sub)
    db.session.flush()
    _log(sub, user, "created", title=sub.title, product=product, channel=channel)
    version = _new_version(sub, user, 1, upload, text)
    db.session.commit()
    return sub, version


def add_version(sub, user, upload=None, text=None):
    sub = lock_submission(sub.id)
    if sub.submitted_by != user.id:
        raise WorkflowError("Not your submission.", 403)
    if sub.status not in EDITABLE:
        raise WorkflowError("This ad is no longer editable. Refresh to see its status.", 409)
    seq = (db.session.scalar(db.select(func.max(Version.seq)).where(Version.submission_id == sub.id)) or 0) + 1
    version = _new_version(sub, user, seq, upload, text)
    sub.updated_at = now()
    db.session.commit()
    return version


def require_open_draft(sub, version):
    """Notes and checks are only for the newest draft of an editable ad."""
    latest = db.session.scalar(db.select(func.max(Version.seq)).where(Version.submission_id == sub.id))
    if sub.status not in EDITABLE or version.number is not None or version.seq != latest:
        raise WorkflowError("This draft was submitted or replaced. Refresh to see the latest.", 409)


def save_note(flag, user, note):
    note = (note or "").strip()[:2000] or None
    version = flag.check.version
    if version.submission.submitted_by != user.id:
        raise WorkflowError("Not your submission.", 403)
    if flag.marketer_note == note:
        return  # leaving the box resends the autosaved note, even after Submit; not an edit
    sub = lock_submission(version.submission_id)
    require_open_draft(sub, version)
    flag.marketer_note = note
    _log(sub, user, "flag_note", version, flag_id=str(flag.id), note=note)
    db.session.commit()


def submit(sub, user):
    sub = lock_submission(sub.id)
    if sub.submitted_by != user.id:
        raise WorkflowError("Not your submission.", 403)
    if sub.status not in EDITABLE:
        raise WorkflowError("This ad was already submitted. Refresh to see its status.", 409)
    state = draft_state(sub)
    if not state.ready:
        raise WorkflowError(state.blockers[0])
    number = (db.session.scalar(db.select(func.max(Version.number)).where(Version.submission_id == sub.id)) or 0) + 1
    state.version.number, state.version.submitted_at = number, now()
    moved = db.session.execute(
        update(Submission)
        .where(Submission.id == sub.id, Submission.status.in_(EDITABLE))
        .values(status="in_review", updated_at=now())
    ).rowcount
    if not moved:
        db.session.rollback()
        raise WorkflowError("This ad was already submitted. Refresh to see its status.", 409)
    _log(sub, user, "submitted", state.version, number=number, check_status=state.check.status)
    db.session.commit()


# ─── Reviewer ──────────────────────────────────────────────────────────────────────────────────
def latest_submitted(sub):
    return max((v for v in sub.versions if v.number is not None), key=lambda v: v.number, default=None)


@dataclass
class ReviewState:
    """The submitted version a reviewer decides on, and what Approve still needs."""
    version: Version
    check: Check | None = None
    flags: list = field(default_factory=list)

    @property
    def checked(self):
        """A submitted version's check is done or failed; failed means review by hand."""
        return self.check is not None and self.check.status == "done"

    @property
    def decided(self):
        return sum(1 for f in self.flags if f.reviewer_decision)

    @property
    def real_issues(self):
        return sum(1 for f in self.flags if f.reviewer_decision == "real_issue")

    @property
    def severity(self):
        """The highest severity among the flags, or None."""
        found = {f.rule_version.severity for f in self.flags}
        return next((s for s in SEVERITIES if s in found), None)

    @property
    def approve_blocker(self):
        if self.real_issues:
            return ("Approval blocked. Resolve the confirmed issue or request changes." if self.real_issues == 1 else
                    "Approval blocked. Resolve the confirmed issues or request changes.")
        if self.decided < len(self.flags):
            return "Decide every flag before approving."
        return None


def review_state(sub, number=None):
    """number picks an older submitted version, to look at; without it, the one to decide."""
    version = latest_submitted(sub)
    if number is not None and version is not None and number != version.number:
        version = next((v for v in sub.versions if v.number == number), None)
    if version is None:
        return None
    state = ReviewState(version)
    state.check = live_check(version)
    if state.checked:
        state.flags = ordered_flags(state.check)
    return state


def decide_flag(flag, user, decision, note, shown=None):
    """Saves a reviewer's call on one flag. decision None keeps the current one (a note-only save).
    shown is the call the reviewer's page last showed: if it's no longer current, the page is stale."""
    note = (note or "").strip()[:2000] or None
    if decision is not None and decision not in FLAG_DECISIONS:
        raise WorkflowError("Pick real issue or not an issue.")
    version = flag.check.version
    sub = lock_submission(version.submission_id)
    # Read the flag only now: the lock re-reads it, so a note-only save keeps another reviewer's latest call.
    decision = decision or flag.reviewer_decision
    if (flag.reviewer_decision, flag.reviewer_note) == (decision, note):
        db.session.rollback()
        return  # an autosave of what's already saved
    current = latest_submitted(sub)
    if sub.status != "in_review" or current is None or current.id != version.id:
        raise WorkflowError(DECIDED, 409)
    # Every save posts the page's checked call, so without this a stale page would put back an old call.
    if shown is not None and shown != (flag.reviewer_decision or ""):
        raise WorkflowError(CALL_CHANGED, 409)
    # A note left from the real-issue call is caught on the page, which holds that save until the
    # reviewer writes why; here a note can't tell which call it explains, so it only has to exist.
    if decision == "not_an_issue" and not note and was_real_issue(flag):
        raise WorkflowError(NEEDS_NOTE)
    note_only = decision == flag.reviewer_decision
    flag.reviewer_decision, flag.reviewer_note = decision, note
    flag.reviewed_by, flag.reviewed_at = user.id, now()
    details = dict(flag_id=str(flag.id), decision=decision, note=note)
    last = db.session.scalars(db.select(Event).where(Event.submission_id == sub.id)
                              .order_by(Event.created_at.desc()).limit(1)).first()
    # Typing a note autosaves every pause: fold those into one history row. Only note edits fold,
    # never a change of call: was_real_issue reads past calls from the log.
    if note_only and last and last.action == "flag_decision" and last.actor_id == user.id and (
            last.details.get("flag_id"), last.details.get("decision")) == (str(flag.id), decision):
        last.details, last.created_at = details, now()
    else:
        _log(sub, user, "flag_decision", version, **details)
    db.session.commit()


def was_real_issue(flag):
    """Is or ever was marked a real issue. Checked against the log too, so clearing the note after
    changing the call doesn't get around the rule."""
    return flag.reviewer_decision == "real_issue" or db.session.scalar(
        db.select(Event.id).where(
            Event.submission_id == flag.check.version.submission_id, Event.action == "flag_decision",
            Event.details["flag_id"].astext == str(flag.id), Event.details["decision"].astext == "real_issue",
        ).limit(1)
    ) is not None


def decide(sub, user, version_id, decision, comment):
    """Approve, request changes or reject the version the reviewer was looking at."""
    comment = (comment or "").strip()[:4000] or None
    if decision not in REVIEW_DECISIONS:
        raise WorkflowError("Pick approve, request changes or reject.")
    sub = lock_submission(sub.id)
    state = review_state(sub)
    if sub.status != "in_review" or state is None or str(state.version.id) != str(version_id):
        raise WorkflowError(DECIDED, 409)
    if decision != "approved" and not comment:
        raise WorkflowError("Add a comment so the marketer knows what to change." if decision == "changes_requested"
                            else "Add a comment so the marketer knows why it was rejected.")
    if decision == "approved" and state.approve_blocker:
        raise WorkflowError(state.approve_blocker)
    db.session.add(Review(version_id=state.version.id, reviewer_id=user.id, decision=decision, comment=comment))
    try:
        db.session.flush()
    except IntegrityError:  # one decision per version: another reviewer's landed first
        db.session.rollback()
        raise WorkflowError(DECIDED, 409)
    moved = db.session.execute(
        update(Submission)
        .where(Submission.id == sub.id, Submission.status == "in_review")
        .values(status=decision, updated_at=now())
    ).rowcount
    if not moved:
        db.session.rollback()
        raise WorkflowError(DECIDED, 409)
    _log(sub, user, "decided", state.version, decision=decision, number=state.version.number, comment=comment)
    db.session.commit()
