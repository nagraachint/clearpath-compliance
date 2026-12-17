"""Reviewer flow (SPEC build step 4): the queue and throughput strip, flag decisions, approve /
request changes / reject with "Decide and open next", and history. The decision guards are the
ones SPEC "Seed data and tests" lists: a second decision gets a 409, a real issue blocks approve,
flag edits after a decision are refused."""
import uuid
import pytest
from sqlalchemy import update

from app import workflow
from app.checker import ai, pipeline
from app.checker.ai import AIResult
from app.models import Check, Event, Flag, Review, Submission, User, now
from app.reviewer import highlight, throughput
from app.workflow import WorkflowError, add_version, create_submission, decide, decide_flag, submit

HX = {"HX-Request": "true"}
AD = "Guaranteed approval! Lowest rates anywhere. Apply today."


def checked(session, user, version, text, quotes, rule, status="done", code_missing=None):
    """A finished check on version: one explained flag per quote, plus an optional missing-element flag."""
    done = status == "done"
    check = Check(version_id=version.id, triggered_by=user.id, status=status, finished_at=now(),
                  legibility="ok" if done else None, text_source="pasted",
                  error_code=None if done else "timeout",
                  extracted_pages=[{"page": 1, "text": text}] if done else None)
    session.add(check)
    session.commit()
    for quote in quotes if done else ():
        session.add(Flag(check_id=check.id, rule_version_id=rule.id, source="ai", page=1, quote=quote,
                         quote_verified=True, explanation="why", suggested_fix="fix", marketer_note="It's fine."))
    if code_missing is not None:
        session.add(Flag(check_id=check.id, rule_version_id=code_missing.id, source="code", page=1,
                         explanation="missing", marketer_note="Added elsewhere."))
    session.commit()
    return check


@pytest.fixture
def queue_empty(session):
    """Other ads in the dev database stay out of the way: rolled back with the test."""
    session.execute(update(Submission).where(Submission.status == "in_review").values(status="approved"))
    session.commit()


@pytest.fixture
def ad(session, users, rules):
    """make(...) submits a pasted-text ad for review and returns the Submission."""
    def make(title=None, quotes=("Guaranteed approval!",), status="done", text=AD, missing=False):
        sub, version = create_submission(users.maya, title or f"Ad {uuid.uuid4().hex[:6]}", "personal_loan",
                                         "social", None, text=text)
        checked(session, users.maya, version, text, quotes, rules["GUARANTEED_APPROVAL"], status,
                rules["MORTGAGE_NMLS_ID"] if missing else None)
        submit(sub, users.maya)
        return session.get(Submission, sub.id)
    return make


def flags_of(sub):
    return workflow.review_state(sub).flags


def page(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.status_code
    return response.get_data(as_text=True)


# ─── queue ───────────────────────────────────────────────────────────────────────────────────
def test_queue_is_oldest_first_with_badges(client, login, users, session, ad, queue_empty):
    first = ad("First in line")
    manual = ad("Failed check ad", status="failed")
    resub = ad("Second round")
    decide(resub, users.priya, workflow.latest_submitted(resub).id, "changes_requested", "Add the APR.")
    v2 = add_version(resub, users.maya, text="Apply today. 7.99% APR.")
    checked(session, users.maya, v2, "Apply today. 7.99% APR.", (), None)
    submit(resub, users.maya)

    login(users.priya)
    html = page(client, "/queue")
    assert html.index("First in line") < html.index("Failed check ad") < html.index("Second round")
    row = lambda title: html[html.index(title):].split("</tr>")[0]
    assert "Manual review" in row("Failed check ad") and "Resubmission" not in row("Failed check ad")
    assert "Resubmission" in row("Second round") and "Manual review" not in row("Second round")
    assert "High" in row("First in line")
    assert "Recently decided" in html


def test_empty_queue(client, login, users, queue_empty):
    login(users.priya)
    assert "Nothing waiting for review." in page(client, "/queue")


def test_throughput_strip_counts(users, session, rules, ad):
    before = throughput()
    sub, draft1 = create_submission(users.maya, "Caught early", "personal_loan", "social", None, text=AD)
    checked(session, users.maya, draft1, AD, ("Guaranteed approval!", "Lowest rates anywhere."),
            rules["GUARANTEED_APPROVAL"])
    draft2 = add_version(sub, users.maya, text="Apply today.")
    checked(session, users.maya, draft2, "Apply today.", (), None)
    submit(sub, users.maya)
    decided = ad()
    for flag in flags_of(decided):
        decide_flag(flag, users.priya, "not_an_issue", None)
    decide(decided, users.priya, workflow.latest_submitted(decided).id, "approved", None)

    after = throughput()
    assert after["caught"] == before["caught"] + 2  # Draft 1's flags, fixed before submitting
    assert after["waiting"] == before["waiting"] + 1
    assert after["decided_today"] == before["decided_today"] + 1
    assert after["median_wait"] is not None


def test_caught_leaves_out_a_draft_in_progress(users, session, rules, ad):
    sub = ad()
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    before = throughput()["caught"]
    draft2 = add_version(sub, users.maya, text=AD)
    checked(session, users.maya, draft2, AD, ("Guaranteed approval!",), rules["GUARANTEED_APPROVAL"])
    assert throughput()["caught"] == before  # not caught until the marketer fixes it and submits


# ─── flag decisions ──────────────────────────────────────────────────────────────────────────
def test_flag_decision_is_saved_logged_and_updates_the_panel(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    login(users.priya)
    response = client.post(f"/flags/{flag.id}/decision", data={"decision": "real_issue", "note": " Clear promise. "},
                           headers=HX)
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Saved" in html
    assert 'id="decision-status" class="decision-status" hx-swap-oob="true"' in html
    assert "Approval blocked. Resolve the confirmed issue or request changes." in html
    assert 'value="approved" disabled' in html
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note, flag.reviewed_by) == ("real_issue", "Clear promise.", users.priya.id)
    [event] = session.query(Event).filter_by(submission_id=sub.id, action="flag_decision").all()
    assert event.details == {"flag_id": str(flag.id), "decision": "real_issue", "note": "Clear promise."}


def test_a_note_only_save_keeps_the_decision(users, session, ad):
    [flag] = flags_of(ad())
    decide_flag(flag, users.priya, "not_an_issue", None)
    decide_flag(flag, users.priya, None, "Puffery, not a promise.")
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note) == ("not_an_issue", "Puffery, not a promise.")


def test_an_unchanged_autosave_writes_no_event(users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "not_an_issue", "Fine.")
    decide_flag(flag, users.priya, "not_an_issue", "Fine.")
    assert session.query(Event).filter_by(submission_id=sub.id, action="flag_decision").count() == 1


def test_reclassifying_a_real_issue_needs_a_note(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", None)

    with pytest.raises(WorkflowError, match="Say in the note") as e:
        decide_flag(flag, users.priya, "not_an_issue", "  ")
    assert e.value.status == 400
    login(users.priya)
    response = client.post(f"/flags/{flag.id}/decision", data={"decision": "not_an_issue", "note": ""}, headers=HX)
    assert response.status_code == 400 and "Say in the note" in response.get_data(as_text=True)
    session.refresh(flag)
    assert flag.reviewer_decision == "real_issue"

    decide_flag(flag, users.priya, "not_an_issue", "Disclosed in the footer.")
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note) == ("not_an_issue", "Disclosed in the footer.")
    with pytest.raises(WorkflowError, match="Say in the note"):  # clearing the note later is refused too
        decide_flag(flag, users.priya, "not_an_issue", "")


def test_overturning_works_when_the_note_is_typed_before_the_click(users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", "Clear promise.", shown="")
    decide_flag(flag, users.priya, "real_issue", "Legal confirmed the claim.", shown="real_issue")  # types first
    decide_flag(flag, users.priya, "not_an_issue", "Legal confirmed the claim.", shown="real_issue")  # then clicks
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note) == ("not_an_issue", "Legal confirmed the claim.")


def test_history_keeps_every_autosave_but_shows_the_last_of_each_run(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    sam = User(email=f"sam-{uuid.uuid4().hex[:8]}@test.example", name="Sam Test", role="reviewer")
    session.add(sam)
    session.flush()
    decide_flag(flag, users.priya, "real_issue", None)
    decide_flag(flag, users.priya, None, "Clear")
    decide_flag(flag, users.priya, None, "Clear promise.")
    decide_flag(flag, users.priya, "not_an_issue", "Legal confirmed it.")
    decide_flag(flag, users.priya, None, "Legal confirmed it in writing.")
    decide_flag(flag, sam, None, "Checked the terms too.")
    assert session.query(Event).filter_by(submission_id=sub.id, action="flag_decision").count() == 6  # append-only

    login(users.priya)
    html = page(client, f"/submissions/{sub.id}/history")
    rows = [line for line in html.split("<tr>") if "Marked flag 1" in line]
    assert len(rows) == 3
    assert "a real issue: Clear promise." in rows[0] and "Clear</td>" not in html
    assert "not an issue: Legal confirmed it in writing." in rows[1] and "Sam Test" in rows[2]
    with pytest.raises(WorkflowError, match="Say in the note"):  # the real-issue call is still in the log
        decide_flag(flag, users.priya, None, "")


def test_a_stale_page_cant_put_back_an_old_call(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", None)  # reviewer B's page loads showing this
    decide_flag(flag, users.priya, "not_an_issue", "Legal confirmed the claim.", shown="real_issue")  # A changes it

    login(users.priya)
    response = client.post(f"/flags/{flag.id}/decision", headers=HX, data={
        "decision": "real_issue", "note": "B types a note", "shown": "real_issue"})
    assert response.status_code == 409 and "Another reviewer changed this flag" in response.get_data(as_text=True)
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note) == ("not_an_issue", "Legal confirmed the claim.")


def test_a_first_not_an_issue_call_needs_no_note(users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "not_an_issue", None)
    session.refresh(flag)
    assert flag.reviewer_decision == "not_an_issue"


def test_a_note_only_save_keeps_another_reviewers_latest_call(users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)  # this request has read the flag: no call yet
    session.execute(update(Flag).where(Flag.id == flag.id).values(reviewer_decision="real_issue")
                    .execution_options(synchronize_session=False))  # another reviewer's call lands

    decide_flag(flag, users.priya, None, "Also check the footer.")
    session.refresh(flag)
    assert (flag.reviewer_decision, flag.reviewer_note) == ("real_issue", "Also check the footer.")


def test_flag_edits_after_a_decision_are_refused(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")

    with pytest.raises(WorkflowError) as e:
        decide_flag(flag, users.priya, "not_an_issue", None)
    assert e.value.status == 409
    login(users.priya)
    response = client.post(f"/flags/{flag.id}/decision", data={"decision": "not_an_issue"}, headers=HX)
    assert response.status_code == 409
    session.refresh(flag)
    assert flag.reviewer_decision is None


# ─── decisions ───────────────────────────────────────────────────────────────────────────────
def test_a_flag_on_an_older_version_is_refused(users, session, rules, ad):
    sub = ad()
    [old] = flags_of(sub)
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    draft2 = add_version(sub, users.maya, text="Apply today.")
    checked(session, users.maya, draft2, "Apply today.", (), None)
    submit(sub, users.maya)

    with pytest.raises(WorkflowError) as e:
        decide_flag(old, users.priya, "not_an_issue", None)
    assert e.value.status == 409


def test_a_real_issue_saved_by_another_reviewer_mid_request_blocks_approve(users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "not_an_issue", None)
    workflow.review_state(sub)  # this request has read the flags: all "not an issue"
    session.execute(update(Flag).where(Flag.id == flag.id).values(reviewer_decision="real_issue")
                    .execution_options(synchronize_session=False))  # another reviewer's save lands

    with pytest.raises(WorkflowError, match="Approval blocked"):
        decide(sub, users.priya, workflow.latest_submitted(sub).id, "approved", None)


def test_approve_needs_every_flag_decided(users, ad):
    sub = ad(quotes=("Guaranteed approval!", "Lowest rates anywhere."))
    first, _ = flags_of(sub)
    decide_flag(first, users.priya, "not_an_issue", None)
    with pytest.raises(WorkflowError, match="Decide every flag before approving"):
        decide(sub, users.priya, workflow.latest_submitted(sub).id, "approved", None)


def test_a_real_issue_blocks_approve_and_the_comment_survives(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", None)
    login(users.priya)
    response = client.post(f"/review/{sub.id}/decide", data={
        "version_id": str(workflow.latest_submitted(sub).id), "decision": "approved", "comment": "Looks fine to me"})

    assert response.status_code == 400
    html = response.get_data(as_text=True)
    assert "Approval blocked. Resolve the confirmed issue or request changes." in html
    assert "Looks fine to me</textarea>" in html
    session.refresh(sub)
    assert sub.status == "in_review"


def test_approve_once_every_flag_is_not_an_issue(users, session, ad):
    sub = ad()
    version = workflow.latest_submitted(sub)
    for flag in flags_of(sub):
        decide_flag(flag, users.priya, "not_an_issue", None)
    decide(sub, users.priya, version.id, "approved", None)

    session.refresh(sub)
    assert sub.status == "approved"
    review = session.query(Review).filter_by(version_id=version.id).one()
    assert (review.decision, review.reviewer_id, review.comment) == ("approved", users.priya.id, None)
    [event] = session.query(Event).filter_by(submission_id=sub.id, action="decided").all()
    assert event.details == {"decision": "approved", "number": 1, "comment": None}


def test_a_failed_check_can_be_approved_after_manual_review(users, session, ad):
    sub = ad(status="failed")
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "approved", None)
    session.refresh(sub)
    assert sub.status == "approved"


@pytest.mark.parametrize("decision", ["changes_requested", "rejected"])
def test_request_changes_and_reject_need_a_comment(users, session, ad, decision):
    sub = ad()
    with pytest.raises(WorkflowError, match="Add a comment"):
        decide(sub, users.priya, workflow.latest_submitted(sub).id, decision, "   ")
    decide(sub, users.priya, workflow.latest_submitted(sub).id, decision, "Remove the guarantee.")
    session.refresh(sub)
    assert sub.status == decision


def test_a_second_decision_gets_409(client, login, users, session, ad):
    sub = ad()
    version_id = workflow.latest_submitted(sub).id
    decide(sub, users.priya, version_id, "rejected", "Not salvageable.")
    with pytest.raises(WorkflowError) as e:
        decide(sub, users.priya, version_id, "changes_requested", "Try again.")
    assert e.value.status == 409

    login(users.priya)
    response = client.post(f"/review/{sub.id}/decide",
                           data={"version_id": str(version_id), "decision": "approved", "comment": ""})
    assert response.status_code == 302 and response.headers["Location"].endswith(f"/review/{sub.id}")
    session.refresh(sub)
    assert sub.status == "rejected"
    assert session.query(Review).filter_by(version_id=version_id).count() == 1


def test_a_decision_that_landed_first_wins_at_the_unique_index(users, session, ad):
    # Another reviewer's review row exists but this request read the status before it changed.
    sub = ad()
    version = workflow.latest_submitted(sub)
    session.add(Review(version_id=version.id, reviewer_id=users.priya.id, decision="approved"))
    session.commit()
    with pytest.raises(WorkflowError) as e:
        decide(sub, users.priya, version.id, "rejected", "No.")
    assert e.value.status == 409


def test_deciding_a_version_the_reviewer_didnt_see_gets_409(users, ad):
    sub = ad()
    with pytest.raises(WorkflowError) as e:
        decide(sub, users.priya, uuid.uuid4(), "rejected", "No.")
    assert e.value.status == 409


def test_deciding_opens_the_next_ad_then_the_queue(client, login, users, ad, queue_empty):
    first, second = ad("Older ad"), ad("Newer ad")
    login(users.priya)

    response = client.post(f"/review/{first.id}/decide", data={
        "version_id": str(workflow.latest_submitted(first).id), "decision": "rejected", "comment": "No."})
    assert response.headers["Location"].endswith(f"/review/{second.id}")
    assert "Rejected “Older ad”." in page(client, response.headers["Location"])

    response = client.post(f"/review/{second.id}/decide", data={
        "version_id": str(workflow.latest_submitted(second).id), "decision": "changes_requested", "comment": "Fix it."})
    assert response.headers["Location"].endswith("/queue")
    assert "Nothing else is waiting for review." in page(client, "/queue")


# ─── review page ─────────────────────────────────────────────────────────────────────────────
def test_review_page_marks_quotes_and_puts_missing_elements_last(client, login, users, ad):
    sub = ad(quotes=("Lowest rates anywhere.", "Guaranteed approval!"), missing=True)
    login(users.priya)
    html = page(client, f"/review/{sub.id}")

    assert '<a class="n" id="q-1" href="#flag-1">1</a><mark>Guaranteed approval!</mark>' in html
    assert '<a class="n" id="q-2" href="#flag-2">2</a><mark>Lowest rates anywhere.</mark>' in html
    assert html.index("Needs your call") < html.index("Missing from the ad") < html.index('id="flag-3"')
    assert "Rules to check" not in html
    assert "Marketer's note:" in html and "It&#39;s fine." in html
    assert "0 of 3 flags decided" in html


def test_a_failed_check_lists_the_rules_to_check_by_hand(client, login, users, ad):
    sub = ad(status="failed")
    login(users.priya)
    html = page(client, f"/review/{sub.id}")
    assert "AI check failed. Check the ad against the rules yourself." in html
    assert "Rules to check" in html and "The AI didn't check this ad." in html


def test_an_older_version_opens_read_only_from_recently_decided(client, login, users, session, ad, queue_empty):
    sub = ad("Two rounds")
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    v2 = add_version(sub, users.maya, text="Apply today. 7.99% APR.")
    checked(session, users.maya, v2, "Apply today. 7.99% APR.", (), None)
    submit(sub, users.maya)

    login(users.priya)
    queue = page(client, "/queue")
    assert f'/review/{sub.id}?v=1"' in queue
    old = page(client, f"/review/{sub.id}?v=1")
    assert "Changes requested</strong> by Priya Test" in old and "Open v2" in old
    assert 'id="decision-panel"' not in old and 'name="decision"' not in old
    assert 'id="decision-panel"' in page(client, f"/review/{sub.id}")
    assert client.get(f"/review/{sub.id}?v=9").status_code == 403


def test_review_page_says_when_findings_were_dropped(client, login, users, session, ad):
    sub = ad()
    login(users.priya)
    assert "couldn't back with a quote" not in page(client, f"/review/{sub.id}")
    workflow.review_state(sub).check.dropped_flag_count = 2
    session.commit()
    assert "The AI raised 2 more findings it couldn't back with a quote" in page(client, f"/review/{sub.id}")


def test_a_decided_ad_is_read_only(client, login, users, ad):
    sub = ad()
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    login(users.priya)
    html = page(client, f"/review/{sub.id}")
    assert "Changes requested</strong> by Priya Test" in html
    assert 'id="decision-panel"' not in html and 'name="decision"' not in html


def test_highlight_escapes_each_piece_and_keeps_overlapping_quotes():
    text = 'Rates <5% & "no fees" today'
    html = str(highlight(text, [(0, 9, 1), (6, 21, 2)]))
    assert html == ('<a class="n" id="q-1" href="#flag-1">1</a><mark>Rates </mark>'
                    '<a class="n" id="q-2" href="#flag-2">2</a><mark>&lt;5%</mark><mark> &amp; &#34;no fees&#34;</mark> today')


def test_highlight_handles_adjacent_and_identical_quotes():
    text = "It's free. No fees."
    html = str(highlight(text, [(0, 10, 1), (10, 19, 2), (0, 10, 3)]))
    assert html == ('<a class="n" id="q-1" href="#flag-1">1</a><a class="n" id="q-3" href="#flag-3">3</a>'
                    '<mark>It&#39;s free.</mark><a class="n" id="q-2" href="#flag-2">2</a><mark> No fees.</mark>')


def test_review_page_finds_quotes_with_special_characters(client, login, users, ad):
    text = 'Rates <5% & "no fees". It\'s easy.'
    sub = ad(text=text, quotes=('<5% & "no fees"', "It's easy."))
    login(users.priya)
    html = page(client, f"/review/{sub.id}")
    assert '<mark>&lt;5% &amp; &#34;no fees&#34;</mark>' in html
    assert '<mark>It&#39;s easy.</mark>' in html


# ─── permissions ─────────────────────────────────────────────────────────────────────────────
def test_marketers_get_403_on_reviewer_routes(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    login(users.maya)
    assert client.get("/queue").status_code == 403
    assert client.get(f"/review/{sub.id}").status_code == 403
    assert client.post(f"/flags/{flag.id}/decision", data={"decision": "not_an_issue"}, headers=HX).status_code == 403
    assert client.post(f"/review/{sub.id}/decide", data={"decision": "approved"}).status_code == 403
    session.refresh(flag)
    assert flag.reviewer_decision is None and session.get(Submission, sub.id).status == "in_review"


def test_reviewers_cannot_open_a_draft_that_was_never_submitted(client, login, users):
    sub, _ = create_submission(users.maya, "Still a draft", "personal_loan", "social", None, text=AD)
    login(users.priya)
    assert client.get(f"/review/{sub.id}").status_code == 403
    assert client.get(f"/submissions/{sub.id}/history").status_code == 403


def test_marketers_see_the_reviewers_flag_calls_only_after_the_decision(client, login, users, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", "Still a guarantee.")
    login(users.maya)
    assert "Still a guarantee." not in page(client, f"/submissions/{sub.id}/history")
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    assert "Still a guarantee." in page(client, f"/submissions/{sub.id}/history")


def test_earlier_flag_calls_stay_in_history_while_a_resubmission_is_reviewed(client, login, users, session, ad):
    sub = ad()
    [flag] = flags_of(sub)
    decide_flag(flag, users.priya, "real_issue", "Still a guarantee.")
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    v2 = add_version(sub, users.maya, text="Apply today. 7.99% APR.")
    checked(session, users.maya, v2, "Apply today. 7.99% APR.", ("Apply today.",), flag.rule_version)
    submit(sub, users.maya)
    [flag2] = flags_of(sub)
    decide_flag(flag2, users.priya, "not_an_issue", "Fine on v2.")

    login(users.maya)
    html = page(client, f"/submissions/{sub.id}/history")
    assert "Still a guarantee." in html and "Fine on v2." not in html


def test_history_is_owner_only_for_marketers(client, login, users, ad):
    sub = ad()
    login(users.jordan)
    assert client.get(f"/submissions/{sub.id}/history").status_code == 403
    login(users.maya)
    assert "Submitted Draft 1 as v1" in page(client, f"/submissions/{sub.id}/history")


# ─── history ─────────────────────────────────────────────────────────────────────────────────
def test_reviewers_dont_see_drafts_in_progress_in_history(client, login, users, session, ad):
    sub = ad()
    decide(sub, users.priya, workflow.latest_submitted(sub).id, "changes_requested", "Remove the guarantee.")
    add_version(sub, users.maya, text="Apply today.")

    login(users.priya)
    reviewer_view = page(client, f"/submissions/{sub.id}/history")
    assert "Requested changes on v1: “Remove the guarantee.”" in reviewer_view
    assert "Uploaded Draft 2" not in reviewer_view
    login(users.maya)
    assert "Uploaded Draft 2" in page(client, f"/submissions/{sub.id}/history")


def test_history_shows_the_model_prompt_and_rules_a_check_used(client, login, users, monkeypatch):
    monkeypatch.setattr(ai, "review", lambda kind, **kw: AIResult(
        True, output={"legibility": "ok", "flags": []}, model="claude-test", stop_reason="end_turn",
        prompt_sha="abcdef1234567890"))
    sub, version = create_submission(users.maya, "History ad", "personal_loan", "social", None, text=AD)
    pipeline.run_check(version, users.maya)

    login(users.maya)
    html = page(client, f"/submissions/{sub.id}/history")
    assert "Checked Draft 1: 0 flags" in html
    assert "claude-test · prompt abcdef12" in html
    assert "GUARANTEED_APPROVAL v" in html
