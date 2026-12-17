"""State changes. Each runs in one transaction with its event row."""
import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, update

from . import files
from .checker.verify import find_span
from .models import CHANNELS, PRODUCTS, Check, Event, Submission, Version, db, now

log = logging.getLogger(__name__)
EDITABLE = ("draft", "changes_requested")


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


def ordered_flags(check):
    """Code flags first, then in the ad's reading order. Rows have no insert order, so without
    a full key the numbering would change between page loads."""
    texts = {p["page"]: p["text"] for p in check.extracted_pages or []}

    def key(f):
        span = find_span(texts.get(f.page, ""), f.quote) if f.quote else None
        return (f.source != "code", f.page or 0, span[0] if span else 0, str(f.id))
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
    # populate_existing: re-read the row after the lock, not the copy loaded earlier in the request.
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
