"""Route-level permissions for the marketer routes, from SPEC "Permissions"
("Every route checks role and then ownership; otherwise it returns 403")."""
import hashlib
import io
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from PIL import Image
from sqlalchemy import func, select

from app.files import Upload
from app.models import Check, Flag, Submission, Version
from app.workflow import add_version, create_submission

HX = {"HX-Request": "true"}  # errors come back as a status code instead of a redirect
PROBE_TITLE = f"permission probe {uuid.uuid4().hex}"
SIGNED_LINK = "https://storage.test/"  # conftest's fake signed_url


def now():
    return datetime.now(timezone.utc)


def png_upload(color=(0, 90, 200)):
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), color).save(buf, format="PNG")
    data = buf.getvalue()
    return Upload(content_type="image", mime="image/png", ext="png", data=data,
                  sha256=hashlib.sha256(data).hexdigest(), page_count=1)


def mark_submitted(session, sub, version, number, status):
    version.number = number
    version.submitted_at = now()
    sub.status = status
    session.commit()


@pytest.fixture
def world(session, users, rules):
    """Maya's work: a ready draft (done check, one explained flag) and a draft whose only check
    failed, so she could retry it."""
    maya = users.maya
    sub, version = create_submission(maya, "Maya's ad", "personal_loan", "social", None, upload=png_upload())
    check = Check(version_id=version.id, triggered_by=maya.id, status="done", legibility="ok",
                  text_source="ai_transcription", finished_at=now())
    session.add(check)
    session.commit()
    flag = Flag(check_id=check.id, rule_version_id=rules["GUARANTEED_APPROVAL"].id, source="ai", page=1,
                quote="Guaranteed", quote_verified=True, explanation="why", suggested_fix="fix",
                marketer_note="Maya's explanation.")
    session.add(flag)
    session.commit()

    retry_sub, retry_version = create_submission(maya, "Maya's retry ad", "credit_card", "email", None,
                                                 upload=png_upload((200, 0, 0)))
    session.add(Check(version_id=retry_version.id, triggered_by=maya.id, status="failed",
                      error_code="timeout", finished_at=now()))
    session.commit()
    return SimpleNamespace(sub=sub.id, version=version.id, flag=flag.id,
                           retry_sub=retry_sub.id, retry_version=retry_version.id)


def snapshot(session, w):
    """Everything a forbidden request could change."""
    session.expire_all()
    sub = session.get(Submission, w.sub)
    return (
        sub.status,
        [(v.seq, v.number, v.submitted_at) for v in sub.versions],
        session.get(Flag, w.flag).marketer_note,
        len(session.get(Version, w.retry_version).checks),
        len(session.get(Submission, w.retry_sub).versions),
        session.scalar(select(func.count()).select_from(Submission).where(Submission.title == PROBE_TITLE)),
    )


def call(client, w, method, template, form, headers=None):
    url = template.format(**vars(w))
    if method == "GET":
        return client.get(url, headers=headers)
    return client.post(url, data=form or {}, headers=headers)


NEW_SUBMISSION_FORM = {"title": PROBE_TITLE, "product": "personal_loan", "channel": "social",
                       "affiliate_partner": "", "text": "Apply today."}

MARKETER_ONLY = [
    ("GET", "/submissions/new", None),
    ("POST", "/submissions", NEW_SUBMISSION_FORM),
    ("GET", "/submissions/{sub}", None),
    ("POST", "/submissions/{sub}/versions", {"text": "A new version."}),
    ("POST", "/versions/{retry_version}/check", {}),
    ("GET", "/submissions/{sub}/check-status", None),
    ("POST", "/flags/{flag}/note", {"note": "Changed note."}),
    ("POST", "/submissions/{sub}/submit", {}),
]

OWNER_ONLY = [
    ("GET", "/submissions/{sub}", None),
    ("POST", "/submissions/{sub}/versions", {"text": "Jordan's version."}),
    ("POST", "/versions/{retry_version}/check", {}),
    ("GET", "/submissions/{sub}/check-status", None),
    ("POST", "/flags/{flag}/note", {"note": "Jordan's note."}),
    ("POST", "/submissions/{sub}/submit", {}),
    ("GET", "/files/{version}", None),
]

REVIEWER_ROUTES = [  # covered in depth by test_reviewer.py
    ("GET", "/queue", None),
    ("GET", "/review/{sub}", None),
    ("POST", "/flags/{flag}/decision", {"decision": "not_an_issue"}),
    ("POST", "/review/{sub}/decide", {"decision": "approved"}),
]

EVERY_ROUTE = [("GET", "/", None), *MARKETER_ONLY, ("GET", "/files/{version}", None),
               ("GET", "/submissions/{sub}/history", None), *REVIEWER_ROUTES]


def route_id(route):
    return f"{route[0]} {route[1]}"


# ─── signed out ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", EVERY_ROUTE, ids=route_id)
def test_signed_out_is_redirected_to_login(client, session, world, route):
    before = snapshot(session, world)
    response = call(client, world, *route)
    assert response.status_code in (302, 303)
    assert urlparse(response.headers["Location"]).path == "/login"
    assert snapshot(session, world) == before


# ─── wrong role ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", MARKETER_ONLY, ids=route_id)
def test_reviewer_gets_403_on_marketer_only_routes(client, login, users, session, world, route):
    login(users.priya)
    before = snapshot(session, world)
    response = call(client, world, *route, headers=HX)
    assert response.status_code == 403
    assert snapshot(session, world) == before


def test_reviewer_home_redirects_to_queue(client, login, users):
    login(users.priya)
    response = client.get("/")
    assert response.status_code in (302, 303)
    assert urlparse(response.headers["Location"]).path == "/queue"


def test_marketer_gets_403_on_the_queue(client, login, users):
    login(users.maya)
    assert client.get("/queue", headers=HX).status_code == 403


# ─── another marketer's work ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", OWNER_ONLY, ids=route_id)
def test_other_marketer_gets_403(client, login, users, session, world, route):
    login(users.jordan)
    before = snapshot(session, world)
    response = call(client, world, *route, headers=HX)
    assert response.status_code == 403
    assert snapshot(session, world) == before


def test_other_marketer_never_gets_a_signed_link(client, login, users, world):
    login(users.jordan)
    response = client.get(f"/files/{world.version}")  # no HX header: however the error is shown
    assert not response.headers.get("Location", "").startswith(SIGNED_LINK)
    assert SIGNED_LINK.encode() not in response.data


# ─── the owner gets through (so the 403s above mean something) ──────────────────────────────

def test_owner_can_open_her_workspace(client, login, users, world):
    login(users.maya)
    assert client.get(f"/submissions/{world.sub}").status_code == 200


def test_owner_can_open_new_submission_page_and_home(client, login, users):
    login(users.maya)
    assert client.get("/submissions/new").status_code == 200
    assert client.get("/").status_code == 200


def test_owner_gets_a_signed_link_to_her_file(client, login, users, world):
    login(users.maya)
    response = client.get(f"/files/{world.version}")
    assert response.status_code == 302
    assert response.headers["Location"].startswith(SIGNED_LINK)


def test_owner_can_save_a_note(client, login, users, session, world):
    login(users.maya)
    response = client.post(f"/flags/{world.flag}/note", data={"note": "Updated by Maya."}, headers=HX)
    assert response.status_code < 400
    session.expire_all()
    assert session.get(Flag, world.flag).marketer_note == "Updated by Maya."


# ─── reviewer file access (SPEC: any submission not in draft — its submitted versions and the
#     drafts before each, not drafts in progress) ─────────────────────────────────────────────

def file_scenario(session, maya, name):
    """Builds Maya's image submission in the named state. Returns the version id to open."""
    sub, v1 = create_submission(maya, f"File access {name}", "mortgage", "direct_mail", None, upload=png_upload())
    if name == "draft never submitted":
        return v1.id
    if name == "in review, submitted version":
        mark_submitted(session, sub, v1, 1, "in_review")
        return v1.id
    if name == "in review, draft before the submitted version":
        v2 = add_version(sub, maya, upload=png_upload((0, 200, 0)))
        mark_submitted(session, sub, v2, 1, "in_review")
        return v1.id
    if name == "changes requested, submitted version":
        mark_submitted(session, sub, v1, 1, "changes_requested")
        add_version(sub, maya, upload=png_upload((0, 200, 0)))
        return v1.id
    if name == "changes requested, draft in progress":
        mark_submitted(session, sub, v1, 1, "changes_requested")
        return add_version(sub, maya, upload=png_upload((0, 200, 0))).id
    if name == "approved, submitted version":
        mark_submitted(session, sub, v1, 1, "approved")
        return v1.id
    if name == "rejected, submitted version":
        mark_submitted(session, sub, v1, 1, "rejected")
        return v1.id
    raise AssertionError(name)


REVIEWER_ALLOWED = [
    "in review, submitted version",
    "in review, draft before the submitted version",
    "changes requested, submitted version",
    "approved, submitted version",
    "rejected, submitted version",
]
REVIEWER_DENIED = [
    "draft never submitted",
    "changes requested, draft in progress",
]


@pytest.mark.parametrize("name", REVIEWER_ALLOWED)
def test_reviewer_gets_a_signed_link(client, login, users, session, name):
    version_id = file_scenario(session, users.maya, name)
    login(users.priya)
    response = client.get(f"/files/{version_id}")
    assert response.status_code == 302
    assert response.headers["Location"].startswith(SIGNED_LINK)


@pytest.mark.parametrize("name", REVIEWER_DENIED)
def test_reviewer_has_no_file_access_to_drafts_in_progress(client, login, users, session, name):
    version_id = file_scenario(session, users.maya, name)
    login(users.priya)
    assert client.get(f"/files/{version_id}", headers=HX).status_code == 403
    response = client.get(f"/files/{version_id}")
    assert not response.headers.get("Location", "").startswith(SIGNED_LINK)


@pytest.mark.parametrize("name", ["draft never submitted", "in review, submitted version"])
def test_other_marketer_has_no_file_access_in_any_status(client, login, users, session, name):
    version_id = file_scenario(session, users.maya, name)
    login(users.jordan)
    assert client.get(f"/files/{version_id}", headers=HX).status_code == 403
