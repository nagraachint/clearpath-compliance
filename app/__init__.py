import os

from dotenv import load_dotenv
from flask import Flask, flash, redirect, request, url_for
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFError, CSRFProtect

from .models import DISPLAY_TZ, db, now

migrate = Migrate()
csrf = CSRFProtect()


def create_app():
    load_dotenv()
    app = Flask(__name__)
    local = os.environ.get("FLASK_DEBUG") == "1"
    app.config.update(
        SECRET_KEY=os.environ["SECRET_KEY"],
        SQLALCHEMY_DATABASE_URI=os.environ["DATABASE_URL"],
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        MAX_CONTENT_LENGTH=11 * 1024 * 1024,  # room for multipart overhead above the 10 MB image cap
        WTF_CSRF_TIME_LIMIT=None,  # tokens last the session; the default hour expires idle tabs
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=not local,
    )

    db.init_app(app)
    migrate.init_app(app, db)
    csrf.init_app(app)

    from . import auth, marketer, reviewer, seed
    app.register_blueprint(auth.bp)
    app.register_blueprint(marketer.bp)
    app.register_blueprint(reviewer.bp)
    app.cli.add_command(seed.seed_command)

    @app.get("/healthz")
    def healthz():
        return "ok"

    @app.errorhandler(413)
    def too_large(_):
        return "That file is too large. Images can be up to 10 MB.", 413

    @app.errorhandler(CSRFError)
    def page_expired(_):
        message = "This page expired. Refresh it and try again."
        if request.headers.get("HX-Request"):
            return message, 400
        flash(message, "error")
        return redirect(url_for("marketer.home"))

    app.jinja_env.globals["CHECK_WAIT"] = "This usually takes under 30 seconds."

    @app.template_filter("label")
    def label(value):
        return str(value or "").replace("_", " ").capitalize()

    @app.template_filter("duration")
    def duration(delta):
        minutes = int(delta.total_seconds() // 60)
        if minutes < 60:
            return f"{max(minutes, 1)} min"
        if minutes < 48 * 60:
            return f"{minutes // 60} h"
        return f"{minutes // (24 * 60)} days"

    @app.template_filter("since")
    def since(value):
        return duration(now() - value)

    # The one definition of "missing element", for the label and the reviewer's grouping.
    from .workflow import is_missing
    app.jinja_env.tests["missing"] = is_missing

    @app.template_filter("when")
    def when(value):
        return value.astimezone(DISPLAY_TZ).strftime("%b %-d, %-I:%M %p").replace("AM", "am").replace("PM", "pm")

    return app
