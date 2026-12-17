"""POST /demo/load and the queue's Recently decided grouping. Inside the conftest transaction:
an empty queue is simulated by patching the count, never by changing the dev database's rows."""
import pytest
from sqlalchemy import false, text

from app import demo_seed, reviewer, seed, workflow
from app.models import Check, Review, Submission, User, db


@pytest.fixture
def demo_users(session):
    seed.seed_users()
    session.commit()
    return {n: db.session.scalar(db.select(User).filter_by(email=f"{n}@clearpath.example"))
            for n in ("priya", "maya", "jordan")}


@pytest.fixture
def empty_queue_once(monkeypatch):
    """The first count sees an empty queue; later ones are real, so a second load is refused."""
    calls = []
    real = demo_seed.waiting

    def fake():
        calls.append(1)
        return 0 if len(calls) == 1 else real()
    monkeypatch.setattr(demo_seed, "waiting", fake)
    return calls


def counts():
    return tuple(db.session.scalar(db.select(db.func.count()).select_from(m)) for m in (Submission, Check, Review))


def flashes(client):
    with client.session_transaction() as s:
        return [m for _, m in s.get("_flashes", [])]


def test_load_adds_queue_and_drafts_and_deletes_nothing(client, login, demo_users, empty_queue_once, storage):
    before = counts()
    login(demo_users["priya"])
    response = client.post("/demo/load")
    assert response.status_code == 302 and response.headers["Location"].endswith("/queue")
    assert flashes(client) == ["Loaded 7 fresh demo ads."]
    subs, checks, reviews = counts()
    assert subs == before[0] + 7 and checks > before[1]
    assert reviews == before[2] + 1  # only the resubmission's v1 decision; no past week's history
    new = db.session.scalars(db.select(Submission).order_by(Submission.created_at.desc()).limit(50)).all()
    assert sum(s.status == "in_review" and s.submitted_by == demo_users["maya"].id for s in new) >= 5


def test_second_load_is_refused(client, login, demo_users, empty_queue_once, storage):
    login(demo_users["maya"])  # marketers may load too
    assert client.post("/demo/load").headers["Location"].endswith("/")
    after_first = counts()
    flashes(client)
    client.post("/demo/load")
    assert counts() == after_first
    assert any("still waiting" in m for m in flashes(client))


def test_refused_while_ads_wait(client, login, demo_users, session):
    demo_seed.seed_demo(demo_seed.QUEUE)
    before = counts()
    login(demo_users["priya"])
    client.post("/demo/load")
    assert counts() == before
    assert any("still waiting" in m for m in flashes(client))


def test_load_holds_the_advisory_lock(app, demo_users, empty_queue_once, monkeypatch, session):
    """A concurrent load blocks on the lock, then re-checks the queue. Shown without committing
    anything: while load_fresh runs, another connection can't take the lock."""
    seen = []

    def probe(scenarios):
        with db.engine.connect() as other:
            seen.append(other.execute(text("SELECT pg_try_advisory_xact_lock(:k)"),
                                      {"k": demo_seed.LOCK_KEY}).scalar())
            other.rollback()
        return {}
    monkeypatch.setattr(demo_seed, "seed_demo", probe)
    demo_seed.load_fresh()
    assert seen == [False]


def test_csrf_and_method_and_login_guards(app, client, login, demo_users, empty_queue_once, monkeypatch):
    before = counts()
    assert client.post("/demo/load").headers["Location"].endswith("/login")
    login(demo_users["priya"])
    assert client.get("/demo/load").status_code == 405
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    response = client.post("/demo/load")
    assert response.status_code == 302 and "expired" in " ".join(flashes(client))
    assert counts() == before and not empty_queue_once  # refused before the route ran


def test_button_only_on_empty_queue(client, login, demo_users, monkeypatch):
    login(demo_users["priya"])
    demo_seed.seed_demo(demo_seed.QUEUE[-1:])
    assert "Load fresh demo ads" not in client.get("/queue").get_data(as_text=True)
    monkeypatch.setattr(reviewer, "WAITING", db.select(Submission).where(false()))
    page = client.get("/queue").get_data(as_text=True)
    assert "Nothing waiting for review." in page and "Load fresh demo ads" in page
    assert 'action="/demo/load"' in page and 'name="csrf_token"' in page


def test_recently_decided_groups_versions(client, login, demo_users, session):
    made = demo_seed.seed_demo(demo_seed.QUEUE[:1])
    sub = made["queue_resubmission"]
    priya = demo_users["priya"]
    login(priya)
    page = client.get("/queue").get_data(as_text=True)
    assert "Newer version in review" in page  # v1 decided, v2 waiting

    workflow.decide(sub, priya, sub.versions[1].id, "changes_requested", "Drop \"no credit check needed\".")
    groups = reviewer.recently_decided()
    mine = next(g for g in groups if g[0].version.submission_id == sub.id)
    assert groups[0] is mine
    assert [r.version.number for r in mine] == [2, 1]
    assert sum(g[0].version.submission_id == sub.id for g in groups) == 1

    page = client.get("/queue").get_data(as_text=True)
    section = page[page.index("Recently decided"):]
    v2 = section.index(f"/review/{sub.id}?v=2")
    v1 = section.index(f"/review/{sub.id}?v=1")
    group = section[section.rfind("<tbody>", 0, v2):section.index("</tbody>", v2)]
    assert v2 < v1 and f"/review/{sub.id}?v=1" in group and "Earlier: v1" in group
    assert group.count(sub.title) == 1  # the title once; earlier versions sit under it
    assert client.get(f"/review/{sub.id}?v=1").status_code == 200
