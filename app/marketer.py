import logging
from functools import cache
from pathlib import Path

import yaml
from flask import (Blueprint, abort, flash, g, redirect, render_template, request,
                   url_for)

from . import files, workflow
from .auth import require_role
from .checker import pipeline
from .files import StorageError, UploadError
from .models import CHANNELS, PRODUCTS, Flag, Review, Submission, Version, db
from .workflow import EDITABLE, WorkflowError, draft_state

bp = Blueprint("marketer", __name__)
log = logging.getLogger(__name__)
SEED = Path(__file__).resolve().parent.parent / "seed"


@cache
def samples():
    return {s["key"]: s for s in yaml.safe_load((SEED / "labels.yaml").read_text())}


def own_submission(sub_id):
    sub = db.get_or_404(Submission, sub_id)
    if sub.submitted_by != g.user.id:
        abort(403)
    return sub


def next_step(sub):
    if sub.status not in EDITABLE:
        return sub.status.replace("_", " ").capitalize()
    state = draft_state(sub)
    check = state.check
    if state.version.number is not None:
        return "Changes requested: see feedback"
    if check is None:
        return "Not checked yet"
    if check.status == "running":
        return "Checking…"
    if check.status == "failed":
        return "AI check failed: retry, or submit for manual review"
    if check.unreadable:
        return "Upload a clearer version"
    left = len(state.flags) - state.handled
    if left:
        return f"Draft: {left} flag{'s' if left > 1 else ''} to explain"
    return "Ready to submit"


def read_content(sample=None):
    """The upload or the pasted text, never both."""
    upload_file = request.files.get("file")
    data = upload_file.read() if upload_file else b""
    text = request.form.get("text", "").strip()
    if sample and sample.get("file") and not data and not text:
        data = (SEED / sample["file"]).read_bytes()
    if data and text:
        raise UploadError("Upload a file or paste text, not both.")
    if data:
        return files.check_upload(data), None
    if text:
        return None, files.check_text(text)
    raise UploadError("Upload a file or paste the ad's text.")


def run_check(version, upload=None):
    try:
        pipeline.run_check(version, g.user, upload.data if upload else None)
    except pipeline.CheckRefused as e:
        flash(str(e), "error")


def problem(message, status):
    """Errors for HTMX requests come back as plain text for the error banner."""
    if request.headers.get("HX-Request"):
        return message, status
    flash(message, "error")
    return redirect(request.referrer or url_for(".home"))


@bp.get("/")
@require_role("marketer", "reviewer")
def home():
    if g.user.role == "reviewer":
        return redirect(url_for("reviewer.queue"))
    pipeline.expire_stale()
    subs = db.session.scalars(
        db.select(Submission).where(Submission.submitted_by == g.user.id)
        .order_by(Submission.updated_at.desc())
    ).all()
    return render_template("marketer/home.html", rows=[(s, next_step(s)) for s in subs])


@bp.get("/submissions/new")
@require_role("marketer")
def new():
    sample = samples().get(request.args.get("sample", ""))
    return render_new(sample or {}, sample)


def render_new(form, sample, error=None, status=200):
    return render_template("marketer/new.html", form=form, sample=sample, samples=samples(),
                           products=PRODUCTS, channels=CHANNELS, error=error), status


@bp.post("/submissions")
@require_role("marketer")
def create():
    form = request.form
    sample = samples().get(form.get("sample", ""))
    try:
        upload, text = read_content(sample)
        sub, version = workflow.create_submission(
            g.user, form.get("title"), form.get("product"), form.get("channel"),
            form.get("affiliate_partner"), upload=upload, text=text)
    except (UploadError, WorkflowError) as e:
        db.session.rollback()
        return render_new(form, sample, str(e), e.status)
    run_check(version, upload)
    return redirect(url_for(".workspace", sub_id=sub.id))


@bp.get("/submissions/<uuid:sub_id>")
@require_role("marketer")
def workspace(sub_id):
    sub = own_submission(sub_id)
    pipeline.expire_stale()
    feedback = db.session.scalars(
        db.select(Review).join(Version).where(Version.submission_id == sub.id, Review.comment.is_not(None))
        .order_by(Review.decided_at.desc())
    ).first()
    return render_template("marketer/workspace.html", sub=sub, state=draft_state(sub),
                           feedback=feedback, editable=sub.status in EDITABLE)


@bp.post("/submissions/<uuid:sub_id>/versions")
@require_role("marketer")
def upload_version(sub_id):
    sub = own_submission(sub_id)
    try:
        upload, text = read_content()
        version = workflow.add_version(sub, g.user, upload=upload, text=text)
    except (UploadError, WorkflowError) as e:
        db.session.rollback()
        return problem(str(e), e.status)
    run_check(version, upload)
    return redirect(url_for(".workspace", sub_id=sub.id) + "#check")


@bp.post("/versions/<uuid:version_id>/check")
@require_role("marketer")
def retry_check(version_id):
    version = db.get_or_404(Version, version_id)
    sub = own_submission(version.submission_id)
    run_check(version)  # refuses, with a message, unless this is still the open draft
    return redirect(url_for(".workspace", sub_id=sub.id) + "#check")


@bp.get("/submissions/<uuid:sub_id>/check-status")
@require_role("marketer")
def check_status(sub_id):
    sub = own_submission(sub_id)
    pipeline.expire_stale()
    state = draft_state(sub)
    if state.check is not None and state.check.status == "running":
        return "", 204
    return "", 200, {"HX-Refresh": "true"}


@bp.post("/flags/<uuid:flag_id>/note")
@require_role("marketer")
def note(flag_id):
    flag = db.get_or_404(Flag, flag_id)
    sub = own_submission(flag.check.version.submission_id)
    try:
        workflow.save_note(flag, g.user, request.form.get("note"))
    except WorkflowError as e:
        return problem(str(e), e.status)
    return render_template("marketer/_note_saved.html", sub=sub, state=draft_state(sub))


@bp.post("/submissions/<uuid:sub_id>/submit")
@require_role("marketer")
def submit(sub_id):
    sub = own_submission(sub_id)
    try:
        workflow.submit(sub, g.user)
    except WorkflowError as e:
        return problem(str(e), e.status)
    flash("Submitted for review.")
    return redirect(url_for(".workspace", sub_id=sub.id))


def can_view(user, version):
    """Marketers see their own files; reviewers see submitted versions and the drafts before them."""
    sub = version.submission
    if user.role == "marketer":
        return sub.submitted_by == user.id
    return version.seq <= max((v.seq for v in sub.versions if v.number is not None), default=0)


@bp.get("/files/<uuid:version_id>")
@require_role("marketer", "reviewer")
def file(version_id):
    version = db.get_or_404(Version, version_id)
    if not can_view(g.user, version):
        abort(403)
    if not version.file_path:
        abort(404)
    try:
        return redirect(files.signed_url(version.file_path))
    except StorageError:
        log.exception("signed url failed")
        abort(503)
