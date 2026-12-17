"""Submit guards, notes and draft state, from SPEC "Statuses", "Permissions" and the integrity rules."""
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PIL import Image

from app.files import Upload
from app.models import Check, Event, Flag, Submission, Version, db
from app.workflow import WorkflowError, add_version, create_submission, draft_state, save_note, submit

AD = "Get a personal loan today. Apply in minutes."


def now():
    return datetime.now(timezone.utc)


# ─── setup helpers (rows are committed so a rollback inside the code can't undo them) ────────

def new_sub(user, text=AD):
    return create_submission(user, "Workflow test ad", "personal_loan", "social", None, text=text)


def add_check(session, version, user, status="done", legibility="ok", error_code="timeout", started_at=None):
    check = Check(
        version_id=version.id, triggered_by=user.id, status=status, text_source="pasted",
        legibility=legibility if status == "done" else None,
        error_code=error_code if status == "failed" else None,
        started_at=started_at or now(),
        finished_at=None if status == "running" else now(),
    )
    session.add(check)
    session.commit()
    return check


def add_flag(session, check, rule_version, note=None):
    flag = Flag(check_id=check.id, rule_version_id=rule_version.id, source="ai", page=1,
                quote="Apply in minutes", quote_verified=True, explanation="why", suggested_fix="fix",
                marketer_note=note)
    session.add(flag)
    session.commit()
    return flag


def mark_submitted(session, sub, version, number, status):
    """What a submit plus a reviewer decision leave behind, written directly."""
    version.number = number
    version.submitted_at = now()
    sub.status = status
    session.commit()


def insert_draft_version(session, sub, user, seq):
    version = Version(submission_id=sub.id, created_by=user.id, content_type="text", text_body=AD, seq=seq)
    session.add(version)
    session.commit()
    return version


def reload(session, model, id_):
    session.expire_all()
    return session.get(model, id_)


def event_count(session, sub_id):
    session.expire_all()
    return session.scalar(db.select(db.func.count()).select_from(Event).where(Event.submission_id == sub_id))


def png_upload():
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), (0, 90, 200)).save(buf, format="PNG")
    data = buf.getvalue()
    return Upload(content_type="image", mime="image/png", ext="png", data=data,
                  sha256=hashlib.sha256(data).hexdigest(), page_count=1)


@pytest.fixture
def ctx(session, users, rules):
    return SimpleNamespace(session=session, maya=users.maya, rv=rules["GUARANTEED_APPROVAL"])


# ─── scenarios: (builder, expected) where expected is True (submit allowed) or allowed codes ─

def s_no_check(c):
    sub, _ = new_sub(c.maya)
    return sub


def s_running(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, "running")
    return sub


def s_done_clean(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya)
    return sub


def s_done_one_unexplained(c):
    sub, v = new_sub(c.maya)
    check = add_check(c.session, v, c.maya)
    add_flag(c.session, check, c.rv, note="Terms are on the landing page.")
    add_flag(c.session, check, c.rv)
    return sub


def s_done_all_explained(c):
    sub, v = new_sub(c.maya)
    check = add_check(c.session, v, c.maya)
    add_flag(c.session, check, c.rv, note="Terms are on the landing page.")
    add_flag(c.session, check, c.rv, note="Legal approved this wording.")
    return sub


def s_failed(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, "failed", error_code="timeout")
    return sub


def s_unreadable(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, legibility="unreadable")
    return sub


def s_not_an_ad(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, legibility="not_an_ad")
    return sub


def s_partly_illegible(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, legibility="partly_illegible")
    return sub


def s_failed_then_running(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, "failed", started_at=now() - timedelta(minutes=10))
    add_check(c.session, v, c.maya, "running")
    return sub


def s_failed_then_done_unexplained(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, "failed", started_at=now() - timedelta(minutes=10))
    check = add_check(c.session, v, c.maya)
    add_flag(c.session, check, c.rv)
    return sub


def s_failed_then_done_clean(c):
    sub, v = new_sub(c.maya)
    add_check(c.session, v, c.maya, "failed", started_at=now() - timedelta(minutes=10))
    add_check(c.session, v, c.maya)
    return sub


def s_old_draft_checked_new_draft_unchecked(c):
    sub, v1 = new_sub(c.maya)
    add_check(c.session, v1, c.maya)
    add_version(sub, c.maya, text=AD + " Now with faster funding.")
    return sub


def s_old_draft_unexplained_new_draft_clean(c):
    sub, v1 = new_sub(c.maya)
    check = add_check(c.session, v1, c.maya)
    add_flag(c.session, check, c.rv)
    v2 = add_version(sub, c.maya, text=AD + " Now with faster funding.")
    add_check(c.session, v2, c.maya)
    return sub


def s_changes_requested_no_new_version(c):
    sub, v1 = new_sub(c.maya)
    add_check(c.session, v1, c.maya)
    mark_submitted(c.session, sub, v1, 1, "changes_requested")
    return sub


def s_changes_requested_new_version_unchecked(c):
    sub, v1 = new_sub(c.maya)
    add_check(c.session, v1, c.maya)
    mark_submitted(c.session, sub, v1, 1, "changes_requested")
    add_version(sub, c.maya, text=AD + " Rates shown with APR.")
    return sub


def s_changes_requested_new_version_clean(c):
    sub, v1 = new_sub(c.maya)
    add_check(c.session, v1, c.maya)
    mark_submitted(c.session, sub, v1, 1, "changes_requested")
    v2 = add_version(sub, c.maya, text=AD + " Rates shown with APR.")
    add_check(c.session, v2, c.maya)
    return sub


RULE = (400,)
# SPEC-GAP: after changes are requested, submitting without a new version breaks the
# "latest version must be a draft" rule (400) but also looks like "already submitted" (409).
NEW_VERSION_NEEDED = (400, 409)

SCENARIOS = {
    "no check": (s_no_check, RULE),
    "check running": (s_running, RULE),
    "done, no flags": (s_done_clean, True),
    "done, one flag unexplained": (s_done_one_unexplained, RULE),
    "done, every flag explained": (s_done_all_explained, True),
    "failed": (s_failed, True),
    "done, unreadable": (s_unreadable, RULE),
    "done, not an ad": (s_not_an_ad, RULE),
    "done, partly illegible": (s_partly_illegible, True),
    "failed, then running": (s_failed_then_running, RULE),
    "failed, then done with an unexplained flag": (s_failed_then_done_unexplained, RULE),
    "failed, then done clean": (s_failed_then_done_clean, True),
    "older draft checked, newest draft unchecked": (s_old_draft_checked_new_draft_unchecked, RULE),
    "older draft unexplained, newest draft clean": (s_old_draft_unexplained_new_draft_clean, True),
    "changes requested, no new version": (s_changes_requested_no_new_version, NEW_VERSION_NEEDED),
    "changes requested, new version unchecked": (s_changes_requested_new_version_unchecked, RULE),
    "changes requested, new version clean": (s_changes_requested_new_version_clean, True),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_submit_is_allowed_only_per_spec(name, ctx):
    builder, expected = SCENARIOS[name]
    sub = builder(ctx)
    session = ctx.session
    status_before = reload(session, Submission, sub.id).status
    latest = reload(session, Submission, sub.id).versions[-1]
    latest_id, number_before = latest.id, latest.number
    events_before = event_count(session, sub.id)

    if expected is True:
        submit(sub, ctx.maya)
        assert reload(session, Submission, sub.id).status == "in_review"
        version = reload(session, Version, latest_id)
        assert version.number is not None
        assert version.submitted_at is not None
        assert event_count(session, sub.id) > events_before
    else:
        with pytest.raises(WorkflowError) as err:
            submit(sub, ctx.maya)
        assert err.value.status in expected
        assert reload(session, Submission, sub.id).status == status_before
        assert reload(session, Version, latest_id).number == number_before
        assert event_count(session, sub.id) == events_before


@pytest.mark.parametrize("name", SCENARIOS)
def test_draft_state_ready_agrees_with_submit(name, ctx):
    builder, expected = SCENARIOS[name]
    sub = builder(ctx)
    state = draft_state(sub)
    assert state.ready == (not state.blockers)
    assert state.ready == (expected is True)
    try:
        submit(sub, ctx.maya)
        submitted = True
    except WorkflowError:
        submitted = False
    assert state.ready == submitted


# ─── number, submitted_at, double submit ────────────────────────────────────────────────────

def test_submit_sets_number_and_submitted_at(ctx):
    sub, v1 = new_sub(ctx.maya)
    add_check(ctx.session, v1, ctx.maya)
    before = reload(ctx.session, Version, v1.id)
    assert before.number is None
    assert before.submitted_at is None

    submit(sub, ctx.maya)

    after = reload(ctx.session, Version, v1.id)
    assert after.number == 1
    assert after.submitted_at is not None
    assert abs(after.submitted_at - now()) < timedelta(minutes=2)
    assert after.seq == 1


def test_resubmission_number_counts_submitted_versions_not_seq(ctx):
    s = ctx.session
    sub, v1 = new_sub(ctx.maya)
    add_check(s, v1, ctx.maya)
    mark_submitted(s, sub, v1, 1, "changes_requested")
    v2 = add_version(sub, ctx.maya, text=AD + " Draft two.")   # replaced, never submitted
    v3 = add_version(sub, ctx.maya, text=AD + " Draft three.")
    add_check(s, v3, ctx.maya)

    submit(sub, ctx.maya)

    assert reload(s, Version, v3.id).seq == 3
    assert reload(s, Version, v3.id).number == 2
    assert reload(s, Version, v3.id).submitted_at is not None
    assert reload(s, Version, v2.id).number is None
    assert reload(s, Version, v2.id).submitted_at is None
    assert reload(s, Version, v1.id).number == 1
    assert reload(s, Submission, sub.id).status == "in_review"


def test_double_submit_gets_409(ctx):
    sub, v1 = new_sub(ctx.maya)
    add_check(ctx.session, v1, ctx.maya)
    submit(sub, ctx.maya)
    events_after_first = event_count(ctx.session, sub.id)
    submitted_at = reload(ctx.session, Version, v1.id).submitted_at

    with pytest.raises(WorkflowError) as err:
        submit(sub, ctx.maya)

    assert err.value.status == 409
    assert reload(ctx.session, Submission, sub.id).status == "in_review"
    assert reload(ctx.session, Version, v1.id).number == 1
    assert reload(ctx.session, Version, v1.id).submitted_at == submitted_at
    assert event_count(ctx.session, sub.id) == events_after_first


@pytest.mark.parametrize("status", ["in_review", "approved", "rejected"])
def test_submit_outside_draft_or_changes_requested_gets_409(ctx, status):
    # Even with a ready-looking draft present, the conditional status update matches no row.
    s = ctx.session
    sub, v1 = new_sub(ctx.maya)
    add_check(s, v1, ctx.maya)
    mark_submitted(s, sub, v1, 1, status)
    v2 = insert_draft_version(s, sub, ctx.maya, seq=2)
    add_check(s, v2, ctx.maya)

    with pytest.raises(WorkflowError) as err:
        submit(sub, ctx.maya)

    assert err.value.status == 409
    assert reload(s, Submission, sub.id).status == status
    assert reload(s, Version, v2.id).number is None


# ─── notes ──────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def flagged_draft(ctx):
    sub, v1 = new_sub(ctx.maya)
    check = add_check(ctx.session, v1, ctx.maya)
    flag = add_flag(ctx.session, check, ctx.rv)
    return SimpleNamespace(sub=sub, version=v1, check=check, flag=flag)


def test_note_on_current_draft_is_saved_and_logged(ctx, flagged_draft):
    events_before = event_count(ctx.session, flagged_draft.sub.id)
    save_note(flagged_draft.flag, ctx.maya, "The APR is shown in the footer.")

    assert reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note == "The APR is shown in the footer."
    assert event_count(ctx.session, flagged_draft.sub.id) == events_before + 1
    events = ctx.session.scalars(db.select(Event).where(
        Event.submission_id == flagged_draft.sub.id, Event.action == "flag_note")).all()
    assert len(events) == 1
    assert "The APR is shown in the footer." in json.dumps(events[0].details, default=str)


def test_note_makes_the_draft_ready(ctx, flagged_draft):
    assert draft_state(flagged_draft.sub).ready is False
    save_note(flagged_draft.flag, ctx.maya, "The APR is shown in the footer.")
    state = draft_state(reload(ctx.session, Submission, flagged_draft.sub.id))
    assert state.handled == 1
    assert state.ready is True


def test_blank_note_clears_it(ctx, flagged_draft):
    save_note(flagged_draft.flag, ctx.maya, "First explanation.")
    save_note(flagged_draft.flag, ctx.maya, "")
    assert not reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note
    state = draft_state(reload(ctx.session, Submission, flagged_draft.sub.id))
    assert state.handled == 0
    assert state.ready is False


# SPEC-GAP: "a blank note clears it"; assumes whitespace-only counts as blank, so it can't
# unlock Submit.
def test_whitespace_only_note_does_not_count_as_an_explanation(ctx, flagged_draft):
    save_note(flagged_draft.flag, ctx.maya, "   \n ")
    state = draft_state(reload(ctx.session, Submission, flagged_draft.sub.id))
    assert state.handled == 0
    assert state.ready is False
    with pytest.raises(WorkflowError):
        submit(flagged_draft.sub, ctx.maya)


# SPEC-GAP for the next three: the SPEC says notes are locked but not which status code, so
# 400 or 409 is accepted.
LOCKED = (400, 409)


def test_note_locked_after_submit(ctx, flagged_draft):
    save_note(flagged_draft.flag, ctx.maya, "First explanation.")
    submit(flagged_draft.sub, ctx.maya)

    with pytest.raises(WorkflowError) as err:
        save_note(flagged_draft.flag, ctx.maya, "Edited after submit.")

    assert err.value.status in LOCKED
    assert reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note == "First explanation."


def test_note_locked_on_submitted_version_after_changes_requested(ctx, flagged_draft):
    save_note(flagged_draft.flag, ctx.maya, "First explanation.")
    mark_submitted(ctx.session, flagged_draft.sub, flagged_draft.version, 1, "changes_requested")

    with pytest.raises(WorkflowError) as err:
        save_note(flagged_draft.flag, ctx.maya, "Edited after the decision.")

    assert err.value.status in LOCKED
    assert reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note == "First explanation."


def test_note_locked_on_draft_replaced_by_newer_version(ctx, flagged_draft):
    add_version(flagged_draft.sub, ctx.maya, text=AD + " Second draft.")
    events_before = event_count(ctx.session, flagged_draft.sub.id)

    with pytest.raises(WorkflowError) as err:
        save_note(flagged_draft.flag, ctx.maya, "Too late for this draft.")

    assert err.value.status in LOCKED
    assert reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note is None
    assert event_count(ctx.session, flagged_draft.sub.id) == events_before


# ─── owner-only ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", ["jordan", "priya"])
def test_note_by_someone_else_is_403(ctx, users, flagged_draft, who):
    with pytest.raises(WorkflowError) as err:
        save_note(flagged_draft.flag, getattr(users, who), "Not my ad.")
    assert err.value.status == 403
    assert reload(ctx.session, Flag, flagged_draft.flag.id).marketer_note is None


@pytest.mark.parametrize("who", ["jordan", "priya"])
def test_submit_by_someone_else_is_403(ctx, users, who):
    sub, v1 = new_sub(ctx.maya)
    add_check(ctx.session, v1, ctx.maya)
    with pytest.raises(WorkflowError) as err:
        submit(sub, getattr(users, who))
    assert err.value.status == 403
    assert reload(ctx.session, Submission, sub.id).status == "draft"
    assert reload(ctx.session, Version, v1.id).number is None


# workflow.py checks ownership too, not only the route (WorkflowError.status 403 = not the owner).
def test_add_version_by_another_marketer_is_403(ctx, users):
    sub, _ = new_sub(ctx.maya)
    with pytest.raises(WorkflowError) as err:
        add_version(sub, users.jordan, text="Someone else's edit.")
    assert err.value.status == 403
    assert len(reload(ctx.session, Submission, sub.id).versions) == 1


# SPEC-GAP: Permissions allow uploads only while draft or changes requested. Assumes
# add_version enforces it, with 400 or 409.
@pytest.mark.parametrize("status", ["in_review", "approved", "rejected"])
def test_add_version_outside_editable_statuses_is_refused(ctx, status):
    sub, v1 = new_sub(ctx.maya)
    add_check(ctx.session, v1, ctx.maya)
    mark_submitted(ctx.session, sub, v1, 1, status)
    with pytest.raises(WorkflowError) as err:
        add_version(sub, ctx.maya, text=AD + " Sneaky edit.")
    assert err.value.status in (400, 409)
    assert len(reload(ctx.session, Submission, sub.id).versions) == 1


# ─── create_submission, add_version, draft_state shape ──────────────────────────────────────

def test_create_submission_with_text_starts_a_draft(ctx):
    sub, v1 = new_sub(ctx.maya)
    sub = reload(ctx.session, Submission, sub.id)
    v1 = ctx.session.get(Version, v1.id)
    assert sub.status == "draft"
    assert sub.submitted_by == ctx.maya.id
    assert (v1.seq, v1.number, v1.submitted_at) == (1, None, None)
    assert v1.content_type == "text"
    assert v1.text_body == AD
    assert v1.checks == []


def test_create_submission_with_file_stores_it_at_the_spec_path(ctx, storage):
    upload = png_upload()
    sub, v1 = create_submission(ctx.maya, "Image ad", "credit_card", "social", None, upload=upload)
    v1 = reload(ctx.session, Version, v1.id)
    path = f"submissions/{sub.id}/{v1.id}.png"
    assert storage.get(path) == upload.data
    assert v1.content_type == "image"
    assert v1.file_mime == "image/png"
    assert v1.file_hash == hashlib.sha256(upload.data).hexdigest()
    assert v1.page_count == 1


def test_add_version_appends_the_next_seq_as_a_draft(ctx):
    sub, v1 = new_sub(ctx.maya)
    v2 = add_version(sub, ctx.maya, text=AD + " v2")
    v3 = add_version(sub, ctx.maya, text=AD + " v3")
    seqs = [(v.seq, v.number) for v in reload(ctx.session, Submission, sub.id).versions]
    assert seqs == [(1, None), (2, None), (3, None)]
    assert reload(ctx.session, Version, v3.id).seq == 3
    assert reload(ctx.session, Version, v2.id).seq == 2


def test_draft_state_reports_latest_version_its_check_and_handled_count(ctx):
    s = ctx.session
    sub, v1 = new_sub(ctx.maya)
    add_check(s, v1, ctx.maya, "failed", started_at=now() - timedelta(minutes=10))
    done = add_check(s, v1, ctx.maya)
    add_flag(s, done, ctx.rv, note="Explained.")
    add_flag(s, done, ctx.rv)
    add_flag(s, done, ctx.rv)

    state = draft_state(reload(s, Submission, sub.id))

    assert state.version.id == v1.id
    assert state.check.id == done.id
    assert len(state.flags) == 3
    assert state.handled == 1
    assert state.blockers
    assert state.ready is False


def test_draft_state_follows_the_newest_version(ctx):
    sub, v1 = new_sub(ctx.maya)
    add_check(ctx.session, v1, ctx.maya)
    v2 = add_version(sub, ctx.maya, text=AD + " v2")
    state = draft_state(reload(ctx.session, Submission, sub.id))
    assert state.version.id == v2.id
    assert state.check is None
    assert state.ready is False
