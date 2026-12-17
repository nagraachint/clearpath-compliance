"""Review and workspace pages after the UX polish: navigation back to each role's home, severity
badges that keep their words, the Upload revision shortcut, folded check details in history, and
no "found no issues" when the quote check dropped findings."""
from sqlalchemy import update

from app.checker import ai, pipeline
from app.checker.ai import AIResult
from app.models import Check
from app.workflow import create_submission, decide, latest_submitted

from test_reviewer import AD, ad, checked, queue_empty  # noqa: F401  (fixtures)


def test_reviewer_page_links_back_to_the_queue_and_colors_severity(client, login, users, ad):
    sub = ad()
    login(users.priya)
    html = client.get(f"/review/{sub.id}").get_data(as_text=True)
    assert "← Back to queue" in html
    assert 'class="status severity-high">High severity<' in html


def test_marketer_nav_and_upload_revision_shortcut(client, login, users, session, ad):
    sub = ad()
    decide(sub, users.priya, latest_submitted(sub).id, "changes_requested", "Add the APR.")
    login(users.maya)
    html = client.get(f"/submissions/{sub.id}").get_data(as_text=True)
    assert "← My submissions" in html and ">My submissions</a>" in html
    assert '<a href="#new-version" role="button">Upload revision</a>' in html and 'id="new-version"' in html
    home = client.get("/").get_data(as_text=True)
    assert 'aria-current="page">My submissions</a>' in home


def test_no_upload_shortcut_once_the_ad_is_decided(client, login, users, ad):
    sub = ad()
    decide(sub, users.priya, latest_submitted(sub).id, "rejected", "Not for us.")
    login(users.maya)
    assert "Upload revision" not in client.get(f"/submissions/{sub.id}").get_data(as_text=True)


def test_no_clean_ad_message_when_findings_were_dropped(client, login, users, session, ad):
    sub = ad(quotes=())
    login(users.priya)
    assert "The AI found no issues" in client.get(f"/review/{sub.id}").get_data(as_text=True)
    session.execute(update(Check).where(Check.version_id == latest_submitted(sub).id).values(dropped_flag_count=2))
    session.commit()
    html = client.get(f"/review/{sub.id}").get_data(as_text=True)
    assert "The AI found no issues" not in html and "2 more findings" in html


def test_history_folds_check_details(client, login, users, monkeypatch):
    monkeypatch.setattr(ai, "review", lambda kind, **kw: AIResult(
        True, output={"legibility": "ok", "flags": []}, model="claude-test", stop_reason="end_turn",
        prompt_sha="abcdef1234567890"))
    sub, version = create_submission(users.maya, "History ad", "personal_loan", "social", None, text=AD)
    pipeline.run_check(version, users.maya)
    login(users.maya)
    html = client.get(f"/submissions/{sub.id}/history").get_data(as_text=True)
    assert "<summary>Check details</summary>" in html and "← My submissions" in html
    assert "claude-test · prompt abcdef12" in html and "GUARANTEED_APPROVAL v" in html


def test_add_to_feedback_only_while_the_version_is_undecided(client, login, users, ad):
    sub = ad()
    login(users.priya)
    assert 'id="quote-to-comment"' in client.get(f"/review/{sub.id}").get_data(as_text=True)
    decide(sub, users.priya, latest_submitted(sub).id, "changes_requested", "Add the APR.")
    assert 'id="quote-to-comment"' not in client.get(f"/review/{sub.id}").get_data(as_text=True)
