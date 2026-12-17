"""Demo seed (SPEC "Seed data and tests"): the seeded scenarios, rebuilt from fixtures with no API
call. Runs inside the conftest transaction, so nothing reaches the dev database. --reset is never
run for real here: TRUNCATE would lock tables other sessions use."""
import json
from datetime import timedelta

import pytest
import yaml

from app import demo_seed, files, seed
from app.checker import ai, pipeline
from app.checker.verify import find_span
from app.demo_seed import SAMPLES, SEED, SYNTHETIC_MODEL, fixture, replay
from app.models import DISPLAY_TZ, Check, Event, Review, Submission, Version, db, now
from app.workflow import draft_state, live_check, review_state

FIXTURES = sorted(p.stem for p in (SEED / "fixtures").glob("*.json"))


@pytest.fixture
def demo(session):
    seed.seed_users()
    session.commit()
    return demo_seed.seed_demo()


def keys(check):
    return {f.rule_version.rule.key for f in check.flags}


def texts(version):
    return {p["page"]: p["text"] for p in live_check(version).extracted_pages}


@pytest.mark.parametrize("key", FIXTURES)
def test_replay_matches_pipeline(key, monkeypatch, session):
    """replay copies pipeline.evaluate after the AI call; this keeps the copy honest."""
    fx, ad = fixture(key), SAMPLES[key]
    raw = fx["response"]
    result = ai.AIResult(True, raw=raw, model=raw["model"], stop_reason=raw["stop_reason"],
                         input_tokens=raw["usage"]["input_tokens"], output_tokens=raw["usage"]["output_tokens"],
                         latency_ms=fx["latency_ms"], effort=fx["effort"], prompt_sha=fx["prompt_sha"])

    def fake_review(kind, *, rules, **_):
        out = json.loads(next(b["text"] for b in raw["content"] if b["type"] == "text"))
        result.output = ai._validate(out, kind, [r["key"] for r in rules])
        return result
    monkeypatch.setattr(ai, "review", fake_review)

    data = (SEED / ad["file"]).read_bytes() if ad.get("file") else None
    upload = files.check_upload(data) if data else None
    content_type = upload.content_type if upload else "text"
    text = ad["text"].strip() if not data else None
    rvs = pipeline.applicable_rules(ad["product"], content_type)
    rules = [{"id": rv.id, "key": rv.rule.key, "name": rv.rule.name, "kind": rv.kind,
              "description": rv.description, "quote_policy": rv.quote_policy} for rv in rvs]
    job = {"product": ad["product"], "channel": ad["channel"], "content_type": content_type,
           "text_body": text, "file_path": None, "page_count": upload.page_count if upload else 1}
    expected = pipeline.evaluate(job, rules, data)
    got = replay(fx, ad["product"], content_type, text, job["page_count"], rvs)
    for field in ("status", "legibility", "extracted_pages", "flags", "dropped_flag_count", "model",
                  "prompt_sha", "input_tokens", "output_tokens"):
        assert got[field] == expected[field], field
    assert got["model"] == "claude-opus-5-5"


def test_reviewer_queue(demo):
    queue = [demo[s.__name__] for s in demo_seed.QUEUE]
    assert all(s.status == "in_review" for s in queue)
    assert [s.updated_at for s in queue] == sorted(s.updated_at for s in queue)  # the v2 is oldest

    # Injection: the canary and the AI both catch it.
    inj = review_state(demo["queue_injection"])
    assert {"INSTRUCTIONS_TO_REVIEWER", "AI_DIRECTED_TEXT"} <= keys(inj.check)
    assert all(f.marketer_note for f in inj.flags) and not any(f.reviewer_decision for f in inj.flags)

    # v1 with three explained flags and two drafts behind it.
    sub = demo["queue_with_drafts"]
    assert [(v.seq, v.number) for v in sub.versions] == [(1, None), (2, None), (3, 1)]
    assert all(live_check(v).status == "done" and live_check(v).flags for v in sub.versions[:2])
    v1 = review_state(sub)
    assert len(v1.flags) == 3 and all(f.marketer_note for f in v1.flags)
    assert v1.version.content_type == "image"

    failed = review_state(demo["queue_failed_check"])
    assert failed.check.status == "failed" and failed.check.error_code == "timeout"
    assert not failed.checked and failed.check.model is None

    clean = review_state(demo["queue_clean"])
    assert clean.checked and clean.flags == []


def test_resubmission_meets_compare_contract(demo):
    """Step 6 relies on: pasted text, both versions checked, one rule gone, one kept, one new,
    the v1 request-changes comment and decisions, quotes that match each version's text."""
    sub = demo["queue_resubmission"]
    v1, v2 = sub.versions
    assert (v1.number, v2.number) == (1, 2) and v1.content_type == v2.content_type == "text"
    c1, c2 = live_check(v1), live_check(v2)
    assert c1.status == c2.status == "done"
    assert keys(c1) - keys(c2) == {"APR_DISCLOSURE"}
    assert keys(c1) & keys(c2) == {"UNSUPPORTED_SUPERLATIVE"}
    assert keys(c2) - keys(c1) == {"MISLEADING_CLAIM"}
    for v in (v1, v2):
        for f in live_check(v).flags:
            assert f.quote_verified and find_span(texts(v)[1], f.quote)
            assert find_span(v.text_body, f.quote)
    assert all(f.reviewer_decision == "real_issue" and f.reviewer_note for f in c1.flags)
    assert all(f.marketer_note and not f.reviewer_decision for f in c2.flags)
    review = db.session.scalar(db.select(Review).where(Review.version_id == v1.id))
    assert review.decision == "changes_requested" and "best personal loan" in review.comment
    # A one-line edit.
    changed = [(a, b) for a, b in zip(v1.text_body.splitlines(), v2.text_body.splitlines()) if a != b]
    assert len(changed) == 1 and len(v1.text_body.splitlines()) == len(v2.text_body.splitlines())
    assert c1.model == "claude-opus-5-5" and c2.model == SYNTHETIC_MODEL and c2.raw_response["synthetic"]


def test_marketers(demo, users):
    maya_subs = [demo[n] for n in ("maya_draft", "maya_changes_requested", "maya_approved", "maya_rejected")]
    assert [s.status for s in maya_subs] == ["draft", "changes_requested", "approved", "rejected"]
    state = draft_state(demo["maya_draft"])
    assert len(state.flags) == 3 and state.handled == 1 and not state.ready

    jordan = demo["jordan_draft"]
    assert jordan.status == "draft" and live_check(jordan.versions[0]).status == "done"
    assert jordan.versions[0].content_type == "pdf"
    owners = {s.submitted_by for s in maya_subs} | {demo[s.__name__].submitted_by for s in demo_seed.QUEUE}
    assert owners == {demo["maya_draft"].submitted_by} != {jordan.submitted_by}
    jordan_subs = [jordan, *demo["jordan_past"]]
    assert sum(s.status == "draft" for s in jordan_subs) == 1


def test_isolation_and_files_through_routes(demo, client, login, storage):
    from app.models import User
    maya = db.session.get(User, demo["maya_draft"].submitted_by)
    jordan = db.session.get(User, demo["jordan_draft"].submitted_by)
    priya = db.session.scalar(db.select(User).filter_by(email="priya@clearpath.example"))

    login(jordan)
    assert client.get(f"/submissions/{demo['maya_draft'].id}").status_code == 403
    assert client.get(f"/submissions/{demo['jordan_draft'].id}").status_code == 200
    home = client.get("/").get_data(as_text=True)
    assert demo["jordan_draft"].title in home and demo["maya_draft"].title not in home

    login(maya)
    assert client.get(f"/submissions/{demo['maya_draft'].id}").status_code == 200

    login(priya)
    assert client.get(f"/review/{demo['maya_draft'].id}").status_code == 403  # a draft in progress
    page = client.get(f"/review/{demo['queue_resubmission'].id}").get_data(as_text=True)
    assert "You asked" in page and "no credit check needed" in page
    for name in ("queue_injection", "queue_with_drafts", "jordan_draft"):
        v = demo[name].versions[-1]
        assert v.file_path in storage
    image = demo["queue_injection"].versions[0]
    assert client.get(f"/files/{image.id}").headers["Location"].endswith(image.file_path)
    assert client.get(f"/files/{demo['jordan_draft'].versions[0].id}").status_code == 403
    assert client.get(f"/submissions/{demo['queue_resubmission'].id}/history").status_code == 200
    assert client.get("/queue").status_code == 200


def test_history_is_chronological(demo):
    for sub in db.session.scalars(db.select(Submission).where(Submission.id.in_(_ids(demo)))):
        events = db.session.scalars(db.select(Event).where(Event.submission_id == sub.id)
                                    .order_by(Event.created_at, Event.id)).all()
        times = [e.created_at for e in events]
        assert len(set(times)) == len(times), sub.title  # no ties, so the order is the story's
        assert events[0].action == "created" and events[1].action == "uploaded"
        assert max(times) <= now()
        for v in sub.versions:
            mine = [e for e in events if e.version_id == v.id]
            if v.submitted_at:
                submitted = next(e for e in mine if e.action == "submitted")
                assert all(e.created_at < submitted.created_at for e in mine
                           if e.action in ("uploaded", "check_done", "check_failed", "flag_note"))
                assert all(e.created_at > submitted.created_at for e in mine
                           if e.action in ("flag_decision", "decided"))
        if sub.status in ("approved", "rejected", "changes_requested"):
            assert events[-1].action == "decided" and events[-1].details["decision"] == sub.status


def test_throughput_numbers(demo):
    reviews = db.session.scalars(db.select(Review).join(Version)
                                 .where(Version.submission_id.in_(_ids(demo)))).all()
    midnight = now().astimezone(DISPLAY_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    assert len(reviews) == 6
    assert all(now() - timedelta(days=7) < r.decided_at <= now() for r in reviews)
    assert sum(r.decided_at >= midnight for r in reviews) == 2
    assert len({r.decided_at.astimezone(DISPLAY_TZ).date() for r in reviews}) >= 4  # spread over the week
    assert all(r.decided_at > r.version.submitted_at for r in reviews)
    # Issues caught before submission: the two pasted drafts' flags.
    drafts = demo["queue_with_drafts"].versions[:2]
    assert sum(len(live_check(v).flags) for v in drafts) == 5


def test_model_attribution(demo):
    checks = db.session.scalars(db.select(Check).join(Version).where(Version.submission_id.in_(_ids(demo)))).all()
    synthetic = {c.model for c in checks if c.raw_response and c.raw_response.get("synthetic")}
    real = [c for c in checks if c.raw_response and not c.raw_response.get("synthetic")]
    assert synthetic == {SYNTHETIC_MODEL}
    assert real and all(c.model == "claude-opus-5-5" and c.prompt_sha == "bb4d439583a4" for c in real)
    assert sum(c.status == "failed" for c in checks) == 1


def test_repeatable(demo):
    again = demo_seed.seed_demo()
    assert set(again) == set(demo)
    for name in ("queue_resubmission", "queue_with_drafts", "maya_draft"):
        a, b = demo[name], again[name]
        assert a.id != b.id
        assert [keys(live_check(v)) for v in a.versions] == [keys(live_check(v)) for v in b.versions]


def test_load_fresh_refused_while_ads_wait(demo):
    with pytest.raises(demo_seed.DemoRefused):
        demo_seed.load_fresh()


def test_plain_seed_is_non_destructive(app, demo, monkeypatch):
    counts = _counts()
    monkeypatch.setattr(seed, "text", _no_truncate)
    result = app.test_cli_runner().invoke(args=["seed"])
    assert result.exit_code == 0, result.output
    assert _counts() == counts


def test_reset_asks_first_and_demo_refuses_existing_data(app, demo, monkeypatch):
    monkeypatch.setattr(seed, "text", _no_truncate)
    counts = _counts()
    runner = app.test_cli_runner()
    result = runner.invoke(args=["seed", "--reset"], input="n\n")
    assert result.exit_code == 1 and "Delete every submission" in result.output
    result = runner.invoke(args=["seed", "--demo"])
    assert result.exit_code != 0 and "already exist" in result.output
    assert _counts() == counts


def test_render_never_resets():
    render = yaml.safe_load((SEED.parent / "render.yaml").read_text())
    assert "--reset" not in render["services"][0]["preDeployCommand"]


def _no_truncate(*_):
    raise AssertionError("TRUNCATE in a test")


def _counts():
    return tuple(db.session.scalar(db.select(db.func.count()).select_from(m)) for m in (Submission, Check, Review))


def _ids(demo):
    out = []
    for v in demo.values():
        out += list(v) if isinstance(v, tuple) else [v]
    return [s.id for s in out]


def test_step6_comparison_on_seeded_data(demo):
    from app.checker.compare import GONE, NEW, STILL, caught_before, compare_versions
    sub = demo["queue_resubmission"]
    compared = compare_versions(sub, sub.versions[1])
    assert compared.flags.counts == {GONE: 1, STILL: 1, NEW: 1} and compared.text_changed
    assert compared.flags.for_key("UNSUPPORTED_SUPERLATIVE").status == STILL

    sub = demo["queue_with_drafts"]
    caught = caught_before(sub, sub.versions[-1])
    # By rule: 3 caught on the drafts. The throughput strip counts the same drafts' 5 flags one by one.
    assert caught.headline == "2 drafts, 3 issues caught, 1 no longer flagged, 2 explained"
