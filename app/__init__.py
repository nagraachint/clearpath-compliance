import os

from dotenv import load_dotenv
from flask import Flask
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect

from .models import db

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
        MAX_CONTENT_LENGTH=11 * 1024 * 1024,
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

    return app
