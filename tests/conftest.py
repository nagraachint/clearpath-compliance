"""Tests run against the dev database inside a transaction that is always rolled back.
Code under test may commit: its commits become savepoints. No storage or Claude calls."""
import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import scoped_session, sessionmaker

from app import create_app, files
from app.checker import ai
from app.models import Rule, User, db


@pytest.fixture(scope="session")
def app():
    app = create_app()
    if not os.environ.get("DATABASE_URL"):
        pytest.exit("DATABASE_URL is not set; tests need the dev database.")
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return app


@pytest.fixture(autouse=True)
def session(app):
    with app.app_context():
        conn = db.engine.connect()
        outer = conn.begin()
        original = db.session
        scoped = scoped_session(sessionmaker(bind=conn, join_transaction_mode="create_savepoint"))
        close = scoped.remove
        # Flask-SQLAlchemy removes the session after every request; keep one for the whole test.
        scoped.remove = lambda: None
        db.session = scoped
        try:
            yield scoped
        finally:
            close()
            db.session = original
            outer.rollback()
            conn.close()


@pytest.fixture(autouse=True)
def storage(monkeypatch):
    """In-memory stand-in for Supabase Storage: {path: bytes}."""
    saved = {}
    monkeypatch.setattr(files, "store", lambda path, data, mime: saved.__setitem__(path, data))
    monkeypatch.setattr(files, "fetch", lambda path: saved[path])
    monkeypatch.setattr(files, "signed_url", lambda path: f"https://storage.test/{path}")
    return saved


@pytest.fixture(autouse=True)
def no_real_ai(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("Real Claude call in a test: monkeypatch app.checker.ai.review.")
    monkeypatch.setattr(ai, "review", refuse)


@pytest.fixture
def users(session):
    def make(name, role):
        user = User(email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@test.example", name=f"{name} Test", role=role)
        session.add(user)
        return user
    people = SimpleNamespace(maya=make("Maya", "marketer"), jordan=make("Jordan", "marketer"),
                             priya=make("Priya", "reviewer"))
    session.flush()
    return people


@pytest.fixture
def rules(session):
    """Latest version of each seeded rule, by key: {"APR_DISCLOSURE": RuleVersion, ...}."""
    found = {r.key: r.versions[-1] for r in session.scalars(db.select(Rule)) if r.versions}
    if not found:
        pytest.exit("No rules in the dev database. Run `flask seed` first.")
    return found


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def login(client):
    def sign_in(user):
        response = client.post("/login", data={"user_id": str(user.id)})
        assert response.status_code == 302
    return sign_in
