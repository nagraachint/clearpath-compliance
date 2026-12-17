from app.models import Submission, db


def test_rollback_isolation(session, users, rules):
    db.session.add(Submission(title="isolation probe", product="personal_loan", channel="social",
                              status="draft", submitted_by=users.maya.id))
    db.session.commit()
    assert db.session.scalar(db.select(Submission).filter_by(title="isolation probe"))
    assert "APR_DISCLOSURE" in rules


def test_probe_rolled_back(session):
    assert db.session.scalar(db.select(Submission).filter_by(title="isolation probe")) is None


def test_login_and_request(users, client, login):
    login(users.maya)
    assert client.get("/").status_code == 200
    assert users.maya.name  # still usable after a request
