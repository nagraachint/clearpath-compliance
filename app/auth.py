import uuid
from functools import wraps

from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for

from .models import User, db

bp = Blueprint("auth", __name__)


@bp.before_app_request
def load_user():
    user_id = session.get("user_id")
    g.user = db.session.get(User, uuid.UUID(user_id)) if user_id else None


def require_role(*roles):
    """Role check only. Routes check ownership after loading the object (403 before any work);
    workflow.py checks it again before changing state."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("auth.login"))
            if g.user.role not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


@bp.get("/login")
def login():
    users = db.session.scalars(db.select(User).order_by(User.role.desc(), User.name)).all()
    return render_template("login.html", users=users)


@bp.post("/login")
def login_as():
    try:
        user = db.session.get(User, uuid.UUID(request.form.get("user_id", "")))
    except ValueError:
        user = None
    if user is None:
        abort(400)
    session.clear()
    session["user_id"] = str(user.id)
    return redirect(url_for("marketer.home"))


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
