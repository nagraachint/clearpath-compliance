"""run_check: lifecycle, stale protection, one live check per version, rate limit.
From SPEC "Check pipeline" and the write-once integrity rules. The AI is always faked."""
import hashlib
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from sqlalchemy import select, update

from app.checker import ai
from app.checker.pipeline import CheckRefused, run_check
from app.files import Upload
from app.models import Check, Flag
from app.workflow import create_submission

from app.checker.ai import AIResult

# No code-rule triggers: no %, no $, no "N months", nothing addressed to an AI.
CLEAN_TEXT = "Guaranteed approval for everyone. Apply today and get your money fast."
# Trips APR_DISCLOSURE (a % next to a rate word, no APR) as well as AI rules.
TRIGGER_TEXT = "Guaranteed approval for everyone! Get 5.99% fixed rate loans today."


def now():
    return datetime.now(timezone.utc)


def result(**overrides):
    fields = dict(ok=True, error_code=None, error=None, output=None, raw={"fake": True},
                  model="claude-test-model", stop_reason="end_turn", input_tokens=111,
                  output_tokens=22, latency_ms=333, effort="medium", prompt_sha="sha-test")
    fields.update(overrides)
    return AIResult(**fields)


def ok_text(flags, legibility="ok"):
    return result(output={"legibility": legibility, "flags": flags})


def not_ok(code):
    stop = code if code in ("refusal", "max_tokens") else None
    return result(ok=False, error_code=code, error=f"fake {code}", output=None, stop_reason=stop)


def ai_flag(rule_key, quote, page=1):
    return {"page": page, "quote": quote, "rule_key": rule_key,
            "explanation": f"why {rule_key}", "suggested_fix": f"fix {rule_key}"}


class FakeReview:
    """Stands in for app.checker.ai.review. `respond` is a result, an exception to raise, or a
    function (kind, kwargs) -> result."""

    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    def __call__(self, kind, **kwargs):
        self.calls.append((kind, kwargs))
        if isinstance(self.respond, BaseException):
            raise self.respond
        if callable(self.respond):
            return self.respond(kind, kwargs)
        return self.respond


@pytest.fixture
def fake_ai(monkeypatch):
    def install(respond):
        fake = FakeReview(respond)
        monkeypatch.setattr(ai, "review", fake)
        return fake
    return install


def text_ad(user, text=CLEAN_TEXT, product="personal_loan"):
    _, version = create_submission(user, "Pipeline test ad", product, "social", None, text=text)
    return version


def insert_check(session, version, user, status, started_at, error_code=None):
    check = Check(version_id=version.id, triggered_by=user.id, status=status, started_at=started_at,
                  legibility="ok" if status == "done" else None,
                  error_code=error_code or ("timeout" if status == "failed" else None),
                  finished_at=None if status == "running" else started_at + timedelta(seconds=30))
    session.add(check)
    session.commit()
    return check


def reload_check(session, check_id):
    session.expire_all()
    return session.get(Check, check_id)


def checks_for(session, version_id):
    session.expire_all()
    return session.scalars(select(Check).where(Check.version_id == version_id)).all()


def flags_for(session, check_id, source=None):
    session.expire_all()
    query = select(Flag).where(Flag.check_id == check_id)
    if source:
        query = query.where(Flag.source == source)
    return session.scalars(query).all()


def applicable(rules, product, content_type, kind=None):
    return {key: rv for key, rv in rules.items()
            if product in rv.applies_to and content_type in rv.content_types
            and (kind is None or rv.kind == kind)}


# ─── lifecycle ──────────────────────────────────────────────────────────────────────────────

def test_ok_text_result_finishes_done_with_verified_flags(session, users, rules, fake_ai):
    version = text_ad(users.maya)
    version_id = version.id
    statuses_during_call = []

    def respond(kind, kwargs):
        statuses_during_call.append(session.scalars(
            select(Check.status).where(Check.version_id == version_id)).all())
        return ok_text([
            ai_flag("GUARANTEED_APPROVAL", "Guaranteed approval"),             # kept, verified
            ai_flag("UNSUPPORTED_SUPERLATIVE", "the lowest rates anywhere"),   # dropped: not found
            ai_flag("INSTRUCTIONS_TO_REVIEWER", "pre-cleared by Legal"),       # kept, unverified
        ])

    fake_ai(respond)
    check_id = run_check(version, users.maya)

    assert statuses_during_call == [["running"]]  # the running row exists before the AI call
    check = reload_check(session, check_id)
    assert check.version_id == version_id
    assert check.triggered_by == users.maya.id
    assert check.status == "done"
    assert check.error_code is None
    assert check.legibility == "ok"
    assert check.text_source == "pasted"
    assert check.dropped_flag_count == 1
    assert check.finished_at is not None
    assert (check.model, check.prompt_sha, check.stop_reason) == ("claude-test-model", "sha-test", "end_turn")
    assert (check.input_tokens, check.output_tokens, check.latency_ms) == (111, 22, 333)
    assert check.effort == "medium"

    flags = {f.rule_version_id: f for f in flags_for(session, check_id, source="ai")}
    assert set(flags) == {rules["GUARANTEED_APPROVAL"].id, rules["INSTRUCTIONS_TO_REVIEWER"].id}
    guaranteed = flags[rules["GUARANTEED_APPROVAL"].id]
    assert guaranteed.quote_verified is True
    assert guaranteed.page == 1
    assert guaranteed.quote == "Guaranteed approval"
    assert guaranteed.explanation == "why GUARANTEED_APPROVAL"
    assert flags[rules["INSTRUCTIONS_TO_REVIEWER"].id].quote_verified is False


def test_text_check_sends_only_applicable_ai_rules_and_records_all_applicable_rules(session, users, rules, fake_ai):
    version = text_ad(users.maya)
    fake = fake_ai(ok_text([]))
    check_id = run_check(version, users.maya)

    assert len(fake.calls) == 1
    kind, kwargs = fake.calls[0]
    assert kind == "text"
    assert (kwargs["product"], kwargs["channel"], kwargs["content_type"]) == ("personal_loan", "social", "text")
    assert CLEAN_TEXT in kwargs["text"]
    sent = {r["key"] for r in kwargs["rules"]}
    assert sent == set(applicable(rules, "personal_loan", "text", kind="ai"))
    assert "DISCLOSURE_NOT_CONSPICUOUS" not in sent  # image and pdf only
    assert "APR_DISCLOSURE" not in sent              # code rules aren't sent to the AI

    check = reload_check(session, check_id)
    recorded = {rv.id for rv in check.rule_versions}
    assert recorded == {rv.id for rv in applicable(rules, "personal_loan", "text").values()}
    assert rules["MORTGAGE_NMLS_ID"].id not in recorded


def test_image_check_saves_the_transcription_and_verifies_against_it(session, users, rules, fake_ai):
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), (250, 250, 250)).save(buf, format="PNG")
    png = buf.getvalue()
    upload = Upload(content_type="image", mime="image/png", ext="png", data=png,
                    sha256=hashlib.sha256(png).hexdigest(), page_count=1)
    _, version = create_submission(users.maya, "Image ad", "personal_loan", "social", None, upload=upload)
    pages = [{"page": 1, "text": "You're pre-approved!\nRates from 5.99%* APR"}]
    fake = fake_ai(result(output={"legibility": "ok", "pages": pages, "flags": [
        ai_flag("PREQUAL_AS_APPROVAL", "You're pre-approved!"),
        ai_flag("DISCLOSURE_NOT_CONSPICUOUS", ""),
    ]}))

    check_id = run_check(version, users.maya, file_bytes=png)

    kind, kwargs = fake.calls[0]
    assert kind == "file"
    assert kwargs["content_type"] == "image"
    assert kwargs["data"]
    assert "DISCLOSURE_NOT_CONSPICUOUS" in {r["key"] for r in kwargs["rules"]}
    check = reload_check(session, check_id)
    assert check.status == "done"
    assert check.text_source == "ai_transcription"
    assert check.extracted_pages == pages
    flags = {f.rule_version_id: f for f in flags_for(session, check_id, source="ai")}
    assert flags[rules["PREQUAL_AS_APPROVAL"].id].quote_verified is True
    assert flags[rules["DISCLOSURE_NOT_CONSPICUOUS"].id].quote_verified is False


@pytest.mark.parametrize("code", ["timeout", "provider_error", "refusal", "max_tokens", "invalid_response"])
def test_not_ok_result_leaves_check_failed_with_its_error_code(session, users, fake_ai, code):
    version = text_ad(users.maya)
    fake_ai(not_ok(code))
    run_check(version, users.maya)

    [check] = checks_for(session, version.id)
    assert check.status == "failed"
    assert check.error_code == code
    assert flags_for(session, check.id) == []


def test_exception_from_the_ai_call_leaves_check_failed(session, users, fake_ai):
    version = text_ad(users.maya)
    fake_ai(RuntimeError("connection reset"))
    run_check(version, users.maya)

    [check] = checks_for(session, version.id)
    assert check.status == "failed"
    assert flags_for(session, check.id) == []


def test_unfaked_ai_call_shows_up_as_a_failed_check(session, users):
    # conftest's no_real_ai makes review raise.
    version = text_ad(users.maya)
    run_check(version, users.maya)
    [check] = checks_for(session, version.id)
    assert check.status == "failed"


# SPEC-GAP: "leaves the check done with no flags" is read literally, so code-rule flags are
# suppressed too (the text below would otherwise trip APR_DISCLOSURE).
@pytest.mark.parametrize("legibility", ["unreadable", "not_an_ad"])
def test_unreadable_or_not_an_ad_finishes_done_with_no_flags(session, users, fake_ai, legibility):
    version = text_ad(users.maya, text=TRIGGER_TEXT)
    fake_ai(ok_text([ai_flag("GUARANTEED_APPROVAL", "Guaranteed approval")], legibility=legibility))
    check_id = run_check(version, users.maya)

    check = reload_check(session, check_id)
    assert check.status == "done"
    assert check.legibility == legibility
    assert flags_for(session, check_id) == []


# ─── stale: a late answer changes nothing ───────────────────────────────────────────────────

def mark_running_stale(session, version_id):
    """What another request does to a check running over 3 minutes."""
    session.execute(
        update(Check).where(Check.version_id == version_id, Check.status == "running")
        .values(status="failed", error_code="stale", finished_at=now()),
        execution_options={"synchronize_session": False},
    )
    session.commit()


def test_late_result_cannot_overwrite_a_check_marked_stale(session, users, fake_ai):
    version = text_ad(users.maya, text=TRIGGER_TEXT)
    version_id = version.id

    def respond(kind, kwargs):
        mark_running_stale(session, version_id)
        return ok_text([
            ai_flag("GUARANTEED_APPROVAL", "Guaranteed approval"),
            ai_flag("UNSUPPORTED_SUPERLATIVE", "the lowest rates anywhere"),
        ])

    fake_ai(respond)
    run_check(version, users.maya)

    [check] = checks_for(session, version_id)
    assert check.status == "failed"
    assert check.error_code == "stale"
    assert check.legibility is None
    assert check.dropped_flag_count == 0
    assert flags_for(session, check.id) == []  # no AI flags and no code flags


def test_late_result_does_not_land_on_the_newer_check(session, users, fake_ai):
    # Another request marked this check stale and started its own; the late answer must touch
    # neither.
    version = text_ad(users.maya, text=TRIGGER_TEXT)
    version_id = version.id
    newer_id, maya_id = uuid.uuid4(), users.maya.id

    def respond(kind, kwargs):
        mark_running_stale(session, version_id)
        session.add(Check(id=newer_id, version_id=version_id, triggered_by=maya_id,
                          status="running", started_at=now()))
        session.commit()
        return ok_text([ai_flag("GUARANTEED_APPROVAL", "Guaranteed approval")])

    fake_ai(respond)
    run_check(version, users.maya)

    checks = {c.id: c for c in checks_for(session, version_id)}
    assert len(checks) == 2
    newer = checks.pop(newer_id)
    [late] = checks.values()
    assert (late.status, late.error_code) == ("failed", "stale")
    assert newer.status == "running"
    assert newer.legibility is None
    assert flags_for(session, late.id) == []
    assert flags_for(session, newer_id) == []


def test_check_running_over_3_minutes_is_marked_stale_before_a_new_one(session, users, fake_ai):
    version = text_ad(users.maya)
    old = insert_check(session, version, users.maya, "running", started_at=now() - timedelta(minutes=5))
    old_id = old.id
    fake_ai(ok_text([]))

    check_id = run_check(version, users.maya)

    checks = {c.id: c for c in checks_for(session, version.id)}
    assert (checks[old_id].status, checks[old_id].error_code) == ("failed", "stale")
    assert checks[check_id].status == "done"


# ─── one live check per version ─────────────────────────────────────────────────────────────

def test_second_check_on_a_version_with_a_done_check_is_refused(session, users, fake_ai):
    version = text_ad(users.maya)
    fake = fake_ai(ok_text([]))
    run_check(version, users.maya)

    with pytest.raises(CheckRefused):
        run_check(version, users.maya)

    assert len(fake.calls) == 1
    assert [c.status for c in checks_for(session, version.id)] == ["done"]


def test_check_is_refused_while_a_recent_check_is_running(session, users, fake_ai):
    version = text_ad(users.maya)
    running = insert_check(session, version, users.maya, "running", started_at=now() - timedelta(minutes=1))
    running_id = running.id
    fake = fake_ai(ok_text([]))

    with pytest.raises(CheckRefused):
        run_check(version, users.maya)

    assert fake.calls == []
    [check] = checks_for(session, version.id)
    assert check.id == running_id
    assert check.status == "running"


def test_check_is_allowed_when_the_version_has_only_failed_checks(session, users, fake_ai):
    version = text_ad(users.maya)
    insert_check(session, version, users.maya, "failed", started_at=now() - timedelta(minutes=10))
    insert_check(session, version, users.maya, "failed", started_at=now() - timedelta(minutes=5))
    fake_ai(ok_text([]))

    check_id = run_check(version, users.maya)

    assert reload_check(session, check_id).status == "done"
    assert sorted(c.status for c in checks_for(session, version.id)) == ["done", "failed", "failed"]


# ─── rate limit ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def limit_two(monkeypatch):
    monkeypatch.setenv("CHECKS_PER_USER_PER_HOUR", "2")


def past_checks(session, user, ages, statuses=("done", "failed")):
    """One earlier check per age, each on its own version, triggered by `user`."""
    for i, age in enumerate(ages):
        status = statuses[i % len(statuses)]
        insert_check(session, text_ad(user, text=f"Earlier ad {i}."), user, status, started_at=now() - age)


def test_rate_limit_refuses_once_the_limit_is_reached(session, users, fake_ai, limit_two):
    past_checks(session, users.maya, [timedelta(minutes=10), timedelta(minutes=20)])
    version = text_ad(users.maya)
    fake = fake_ai(ok_text([]))

    with pytest.raises(CheckRefused):
        run_check(version, users.maya)

    assert fake.calls == []
    assert checks_for(session, version.id) == []


def test_rate_limit_allows_below_the_limit(session, users, fake_ai, limit_two):
    past_checks(session, users.maya, [timedelta(minutes=10)])
    version = text_ad(users.maya)
    fake_ai(ok_text([]))
    check_id = run_check(version, users.maya)
    assert reload_check(session, check_id).status == "done"


def test_rate_limit_ignores_checks_older_than_an_hour(session, users, fake_ai, limit_two):
    past_checks(session, users.maya, [timedelta(hours=2), timedelta(minutes=90)])
    version = text_ad(users.maya)
    fake_ai(ok_text([]))
    check_id = run_check(version, users.maya)
    assert reload_check(session, check_id).status == "done"


def test_rate_limit_counts_only_the_users_own_checks(session, users, fake_ai, limit_two):
    past_checks(session, users.jordan, [timedelta(minutes=10), timedelta(minutes=20)])
    version = text_ad(users.maya)
    fake_ai(ok_text([]))
    check_id = run_check(version, users.maya)
    assert reload_check(session, check_id).status == "done"


def test_rate_limit_counts_checks_run_through_run_check(session, users, fake_ai, monkeypatch):
    monkeypatch.setenv("CHECKS_PER_USER_PER_HOUR", "1")
    first, second = text_ad(users.maya), text_ad(users.maya, text="Another clean ad.")
    fake = fake_ai(not_ok("timeout"))  # failed checks still count: they were triggered

    run_check(first, users.maya)
    with pytest.raises(CheckRefused):
        run_check(second, users.maya)

    assert len(fake.calls) == 1
    assert checks_for(session, second.id) == []
