from flask import Blueprint, render_template

from .auth import require_role
from .models import Submission, db

bp = Blueprint("reviewer", __name__)


@bp.get("/queue")
@require_role("reviewer")
def queue():
    waiting = db.session.scalars(
        db.select(Submission)
        .where(Submission.status == "in_review")
        .order_by(Submission.updated_at)
    ).all()
    return render_template("reviewer/queue.html", waiting=waiting)
