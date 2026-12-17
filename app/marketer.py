from flask import Blueprint, g, redirect, render_template, url_for

from .auth import require_role
from .models import Submission, db

bp = Blueprint("marketer", __name__)


@bp.get("/")
@require_role("marketer", "reviewer")
def home():
    if g.user.role == "reviewer":
        return redirect(url_for("reviewer.queue"))
    submissions = db.session.scalars(
        db.select(Submission)
        .where(Submission.submitted_by == g.user.id)
        .order_by(Submission.updated_at.desc())
    ).all()
    return render_template("marketer/home.html", submissions=submissions)
