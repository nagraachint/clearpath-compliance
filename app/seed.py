from pathlib import Path

import click
import yaml
from flask.cli import with_appcontext
from sqlalchemy import text

from .models import Rule, RuleVersion, Submission, User, db

RULES_FILE = Path(__file__).resolve().parent.parent / "rules" / "starter_rules.yaml"
RULE_FIELDS = ("kind", "description", "applies_to", "content_types", "quote_policy", "severity", "citation")

USERS = [
    ("priya@clearpath.example", "Priya Patel", "reviewer"),
    ("maya@clearpath.example", "Maya Chen", "marketer"),
    ("jordan@clearpath.example", "Jordan Lee", "marketer"),
]


@click.command("seed")
@click.option("--reset", is_flag=True,
              help="Wipe every table, then load the demo. Operator only; the app has no wipe button.")
@click.option("--demo", is_flag=True, help="Load the demo without wiping. Refused if any submission exists.")
@click.option("--yes", is_flag=True, help="Skip the --reset confirmation.")
@with_appcontext
def seed_command(reset, demo, yes):
    """Plain `flask seed` (the Render pre-deploy step) only adds users and changed rules."""
    if reset:
        host = db.engine.url.host or "local"
        if not yes:
            click.confirm(f"Delete every submission, check and review on {host}?", abort=True)
        tables = ", ".join(t.name for t in db.metadata.sorted_tables)
        db.session.execute(text(f"TRUNCATE {tables} CASCADE"))
    elif demo and db.session.scalar(db.select(Submission.id).limit(1)) is not None:
        raise click.ClickException("Submissions already exist. Use --reset to replace them with the demo.")
    seed_users()
    new_versions = seed_rules()
    if reset or demo:
        from .demo_seed import seed_demo
        db.session.flush()
        made = seed_demo()  # commits the wipe, users, rules and demo together
        click.echo(f"Loaded {len(made)} demo scenarios from fixtures (no API calls).")
    db.session.commit()
    click.echo(f"Seeded {len(USERS)} users; {new_versions} new rule versions.")


def seed_users():
    for email, name, role in USERS:
        user = db.session.scalar(db.select(User).filter_by(email=email))
        if user is None:
            db.session.add(User(email=email, name=name, role=role))


def seed_rules():
    """A rule whose YAML changed gets a new version; unchanged rules are left alone."""
    added = 0
    for spec in yaml.safe_load(RULES_FILE.read_text()):
        rule = db.session.scalar(db.select(Rule).filter_by(key=spec["key"]))
        if rule is None:
            rule = Rule(key=spec["key"], name=spec["name"])
            db.session.add(rule)
        rule.name = spec["name"]
        fields = {f: spec[f].strip() if isinstance(spec[f], str) else spec[f] for f in RULE_FIELDS}
        latest = rule.versions[-1] if rule.versions else None
        if latest and all(getattr(latest, f) == fields[f] for f in RULE_FIELDS):
            continue
        rule.versions.append(RuleVersion(number=latest.number + 1 if latest else 1, **fields))
        added += 1
    return added
