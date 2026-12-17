import logging
from datetime import timedelta
from statistics import median

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from markupsafe import Markup, escape
from sqlalchemy import func

from . import demo_seed, workflow
from .auth import require_role
from .checker.compare import caught_before, compare_versions
from .checker.verify import find_span
from .marketer import problem
from .models import DISPLAY_TZ, Check, Flag, Review, Submission, Version, db, now
from .workflow import WorkflowError, is_missing, review_state

log = logging.getLogger(__name__)
bp = Blueprint("reviewer", __name__)
# Oldest first. updated_at is the submit time: nothing else writes an in-review row.
WAITING = db.select(Submission).where(Submission.status == "in_review").order_by(Submission.updated_at)


def throughput():
    week_ago = now() - timedelta(days=7)
    midnight = now().astimezone(DISPLAY_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    waits = db.session.execute(
        db.select(Review.decided_at, Version.submitted_at).join(Version).where(Review.decided_at >= week_ago)
    ).all()
    # Issues caught before submission: flags on drafts that a later submitted version replaced.
    last_submitted = (db.select(Version.submission_id, func.max(Version.seq).label("seq"))
                      .where(Version.number.is_not(None)).group_by(Version.submission_id).subquery())
    caught = db.session.scalar(
        db.select(func.count(Flag.id)).join(Check).join(Version)
        .join(last_submitted, last_submitted.c.submission_id == Version.submission_id)
        .where(Check.status == "done", Check.finished_at >= week_ago,
               Version.number.is_(None), Version.seq < last_submitted.c.seq)
    )
    return {
        "waiting": db.session.scalar(db.select(func.count()).where(Submission.status == "in_review")),
        "decided_today": db.session.scalar(db.select(func.count()).where(Review.decided_at >= midnight)),
        "median_wait": median(decided - submitted for decided, submitted in waits) if waits else None,
        "caught": caught,
    }


def recently_decided(limit=8):
    """The most recently decided ads, each with every decided version, latest decision first."""
    latest = func.max(Review.decided_at)
    ids = db.session.scalars(
        db.select(Version.submission_id).join(Review, Review.version_id == Version.id)
        .group_by(Version.submission_id).order_by(latest.desc()).limit(limit)
    ).all()
    groups = {i: [] for i in ids}
    for r in db.session.scalars(db.select(Review).join(Version).where(Version.submission_id.in_(ids))
                                .order_by(Review.decided_at.desc())):
        groups[r.version.submission_id].append(r)
    return list(groups.values())


@bp.get("/queue")
@require_role("reviewer")
def queue():
    waiting = db.session.scalars(WAITING).all()
    return render_template("reviewer/queue.html", rows=[(s, review_state(s)) for s in waiting],
                           decided=recently_decided(), stats=throughput())


@bp.post("/demo/load")
@require_role("marketer", "reviewer")
def demo_load():
    """Adds fresh demo ads; never deletes. CSRF-protected like every POST."""
    try:
        made = demo_seed.load_fresh()
    except demo_seed.DemoRefused as e:
        flash(str(e), "error")
    except Exception:
        db.session.rollback()
        log.exception("demo load failed")
        flash("We couldn't load the demo ads. Try again in a minute.", "error")
    else:
        flash(f"Loaded {len(made)} fresh demo ads.")
    return redirect(url_for(".queue") if g.user.role == "reviewer" else url_for("marketer.home"))


def highlight(text, spans):
    """Marks each (start, end, number) span. Pieces are escaped one by one, never the whole text
    first: escaping changes offsets and would break quotes containing ' " or &. Overlapping
    quotes split into segments, so every flag keeps its mark."""
    cuts = sorted({0, len(text), *(s for s, _, _ in spans), *(e for _, e, _ in spans)})
    out = []
    for a, b in zip(cuts, cuts[1:]):
        piece = escape(text[a:b])
        starting = [n for s, _, n in spans if s == a]
        labels = "".join(f'<a class="n" id="q-{n}" href="#flag-{n}">{n}</a>' for n in starting)
        covered = any(s <= a and b <= e for s, e, _ in spans)
        out.append(f"{labels}<mark>{piece}</mark>" if covered else str(piece))
    return Markup("".join(out))


def ad_pages(version, state):
    """The text to read, with each flag's quote marked by its number, and the numbers marked.
    Pasted ads show the raw text, so the reviewer sees anything the checker stripped before the
    AI read it."""
    if version.content_type == "text":
        pages = [{"page": 1, "text": version.text_body}]
    elif state.checked:
        pages = state.check.extracted_pages or []
    else:
        return [], set()
    out, marked = [], set()
    for p in pages:
        spans = []
        for n, f in enumerate(state.flags, 1):
            if f.quote and (f.page or 1) == p["page"] and (span := find_span(p["text"], f.quote)):
                spans.append((*span, n))
                marked.add(n)
        out.append((p["page"], highlight(p["text"], spans)))
    return out, marked


def reviewable(sub_id, number=None):
    sub = db.get_or_404(Submission, sub_id)
    state = review_state(sub, number)
    if state is None:  # never submitted: reviewers don't see drafts in progress
        abort(403)
    return sub, state


def render_review(sub, state, comment="", error=None, status=200):
    version = state.version
    asked = None
    if version.number > 1:
        asked = db.session.scalars(
            db.select(Review).join(Version)
            .where(Version.submission_id == sub.id, Version.number == version.number - 1)
        ).first()
    current = workflow.latest_submitted(sub)
    deciding = sub.status == "in_review" and version.id == current.id
    numbered = list(enumerate(state.flags, 1))  # missing elements sort last, so numbers run in order
    groups = [("Needs your call" if deciding else "Flags", [(n, f) for n, f in numbered if not is_missing(f)]),
              ("Missing from the ad", [(n, f) for n, f in numbered if is_missing(f)])]
    pages, marked = ad_pages(version, state)
    return render_template(
        "reviewer/review.html", sub=sub, state=state, version=version, pages=pages, marked=marked, groups=groups,
        decision=db.session.scalars(db.select(Review).where(Review.version_id == version.id)).first(),
        asked=asked, deciding=deciding, current=current, comment=comment, error=error,
        compared=compare_versions(sub, version), caught=caught_before(sub, version),
        numbers={f.id: n for n, f in numbered},
    ), status


@bp.get("/review/<uuid:sub_id>")
@require_role("reviewer")
def review(sub_id):
    return render_review(*reviewable(sub_id, request.args.get("v", type=int)))


@bp.post("/flags/<uuid:flag_id>/decision")
@require_role("reviewer")
def flag_decision(flag_id):
    flag = db.get_or_404(Flag, flag_id)
    try:
        workflow.decide_flag(flag, g.user, request.form.get("decision"), request.form.get("note"),
                             request.form.get("shown"))
    except WorkflowError as e:
        db.session.rollback()
        return problem(str(e), e.status)
    return render_template("reviewer/_flag_saved.html", state=review_state(flag.check.version.submission))


@bp.post("/review/<uuid:sub_id>/decide")
@require_role("reviewer")
def decide(sub_id):
    sub, _ = reviewable(sub_id)
    decision, comment = request.form.get("decision"), request.form.get("comment", "")
    try:
        workflow.decide(sub, g.user, request.form.get("version_id"), decision, comment)
    except WorkflowError as e:
        db.session.rollback()
        if e.status == 409:
            flash(str(e), "error")
            return redirect(url_for(".review", sub_id=sub.id))
        # Re-render rather than redirect, so the comment they typed survives.
        return render_review(sub, review_state(sub), comment, str(e), e.status)
    flash(f"{workflow.DECIDED_AS[decision]} “{sub.title}”.")
    following = db.session.scalars(WAITING.limit(1)).first()
    if following is None:
        flash("Nothing else is waiting for review.")
        return redirect(url_for(".queue"))
    return redirect(url_for(".review", sub_id=following.id))
