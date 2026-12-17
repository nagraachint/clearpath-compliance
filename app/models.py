import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, Index, MetaData, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

# Alembic needs every constraint named to alter or drop it later.
db = SQLAlchemy(metadata=MetaData(naming_convention={
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}))

ROLES = ("marketer", "reviewer")
PRODUCTS = ("personal_loan", "credit_card", "mortgage")
CHANNELS = ("social", "search_display", "email", "landing_page", "direct_mail", "affiliate")
SUBMISSION_STATUSES = ("draft", "in_review", "changes_requested", "approved", "rejected")
CONTENT_TYPES = ("image", "pdf", "text")
CHECK_STATUSES = ("running", "done", "failed")
TEXT_SOURCES = ("pasted", "pdf_text_layer", "ai_transcription")
LEGIBILITY = ("ok", "partly_illegible", "unreadable", "not_an_ad")
UNREADABLE = ("unreadable", "not_an_ad")
ERROR_CODES = ("timeout", "provider_error", "refusal", "max_tokens", "invalid_response", "stale")
FLAG_SOURCES = ("code", "ai")
FLAG_DECISIONS = ("real_issue", "not_an_issue")
REVIEW_DECISIONS = ("approved", "changes_requested", "rejected")
RULE_KINDS = ("code", "ai")
QUOTE_POLICIES = ("required", "optional", "keep_unverified")
SEVERITIES = ("high", "medium", "low")


DISPLAY_TZ = ZoneInfo("America/New_York")


def now():
    return datetime.now(timezone.utc)


def one_of(column, values):
    """A CHECK constraint instead of a Postgres ENUM: autogenerate doesn't track ENUM changes."""
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=column)


def pk():
    return db.Column(Uuid, primary_key=True, default=uuid.uuid4)


def fk(target, nullable=False, **kw):
    return db.Column(Uuid, db.ForeignKey(target), nullable=nullable, **kw)


class User(db.Model):
    __tablename__ = "users"
    __table_args__ = (one_of("role", ROLES),)

    id = pk()
    email = db.Column(db.String, nullable=False, unique=True)
    name = db.Column(db.String, nullable=False)
    role = db.Column(db.String, nullable=False)


class Submission(db.Model):
    __tablename__ = "submissions"
    __table_args__ = (
        one_of("product", PRODUCTS),
        one_of("channel", CHANNELS),
        one_of("status", SUBMISSION_STATUSES),
        CheckConstraint("channel <> 'affiliate' OR affiliate_partner IS NOT NULL", name="affiliate_partner"),
        Index(None, "status", "updated_at"),
        Index(None, "submitted_by", "updated_at"),
    )

    id = pk()
    title = db.Column(db.String, nullable=False)
    product = db.Column(db.String, nullable=False)
    channel = db.Column(db.String, nullable=False)
    affiliate_partner = db.Column(db.String)
    status = db.Column(db.String, nullable=False, default="draft")
    submitted_by = fk("users.id")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now, onupdate=now)

    author = db.relationship("User")
    versions = db.relationship("Version", back_populates="submission", order_by="Version.seq")


class Version(db.Model):
    __tablename__ = "versions"
    __table_args__ = (
        one_of("content_type", CONTENT_TYPES),
        UniqueConstraint("submission_id", "seq"),
        UniqueConstraint("submission_id", "number"),
    )

    id = pk()
    submission_id = fk("submissions.id")
    created_by = fk("users.id")
    content_type = db.Column(db.String, nullable=False)
    file_path = db.Column(db.String)
    file_hash = db.Column(db.String)
    file_mime = db.Column(db.String)
    page_count = db.Column(db.Integer)
    text_body = db.Column(db.Text)
    seq = db.Column(db.Integer, nullable=False)
    number = db.Column(db.Integer)  # null = draft
    submitted_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)

    submission = db.relationship("Submission", back_populates="versions")
    checks = db.relationship("Check", back_populates="version", order_by="Check.started_at")


check_rule_versions = db.Table(
    "check_rule_versions",
    db.Column("check_id", Uuid, db.ForeignKey("checks.id"), primary_key=True),
    db.Column("rule_version_id", Uuid, db.ForeignKey("rule_versions.id"), primary_key=True),
)


class Check(db.Model):
    __tablename__ = "checks"
    __table_args__ = (
        one_of("status", CHECK_STATUSES),
        one_of("text_source", TEXT_SOURCES),
        one_of("legibility", LEGIBILITY),
        one_of("error_code", ERROR_CODES),
        Index("uq_checks_one_live_per_version", "version_id", unique=True,
              postgresql_where=text("status IN ('running', 'done')")),
        Index(None, "version_id"),
        Index(None, "triggered_by", "started_at"),
    )

    id = pk()
    version_id = fk("versions.id")
    triggered_by = fk("users.id")
    status = db.Column(db.String, nullable=False, default="running")
    text_source = db.Column(db.String)
    extracted_pages = db.Column(JSONB)
    legibility = db.Column(db.String)
    raw_response = db.Column(JSONB)
    model = db.Column(db.String)
    effort = db.Column(db.String)
    prompt_sha = db.Column(db.String)
    stop_reason = db.Column(db.String)
    input_tokens = db.Column(db.Integer)
    output_tokens = db.Column(db.Integer)
    latency_ms = db.Column(db.Integer)
    dropped_flag_count = db.Column(db.Integer, nullable=False, default=0)
    error_code = db.Column(db.String)
    error = db.Column(db.Text)
    build_sha = db.Column(db.String)
    started_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)
    finished_at = db.Column(db.DateTime(timezone=True))

    version = db.relationship("Version", back_populates="checks")
    flags = db.relationship("Flag", back_populates="check")
    rule_versions = db.relationship("RuleVersion", secondary=check_rule_versions)

    @property
    def unreadable(self):
        return self.legibility in UNREADABLE


class Flag(db.Model):
    __tablename__ = "flags"
    __table_args__ = (
        one_of("source", FLAG_SOURCES),
        one_of("reviewer_decision", FLAG_DECISIONS),
        Index(None, "check_id"),
    )

    id = pk()
    check_id = fk("checks.id")
    rule_version_id = fk("rule_versions.id")
    source = db.Column(db.String, nullable=False)
    page = db.Column(db.Integer)
    quote = db.Column(db.Text)
    quote_verified = db.Column(db.Boolean, nullable=False, default=False)
    explanation = db.Column(db.Text, nullable=False)
    suggested_fix = db.Column(db.Text)
    marketer_note = db.Column(db.Text)
    reviewer_decision = db.Column(db.String)
    reviewer_note = db.Column(db.Text)
    reviewed_by = fk("users.id", nullable=True)
    reviewed_at = db.Column(db.DateTime(timezone=True))

    check = db.relationship("Check", back_populates="flags")
    rule_version = db.relationship("RuleVersion")


class Review(db.Model):
    __tablename__ = "reviews"
    __table_args__ = (
        one_of("decision", REVIEW_DECISIONS),
        CheckConstraint("decision = 'approved' OR comment IS NOT NULL", name="comment_required"),
        Index(None, "reviewer_id", "decided_at"),
    )

    id = pk()
    version_id = fk("versions.id", unique=True)  # one decision per submitted version
    reviewer_id = fk("users.id")
    decision = db.Column(db.String, nullable=False)
    comment = db.Column(db.Text)
    decided_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)

    version = db.relationship("Version")
    reviewer = db.relationship("User")


class Rule(db.Model):
    __tablename__ = "rules"

    id = pk()
    key = db.Column(db.String, nullable=False, unique=True)
    name = db.Column(db.String, nullable=False)

    versions = db.relationship("RuleVersion", back_populates="rule", order_by="RuleVersion.number")


class RuleVersion(db.Model):
    __tablename__ = "rule_versions"
    __table_args__ = (
        one_of("kind", RULE_KINDS),
        one_of("quote_policy", QUOTE_POLICIES),
        one_of("severity", SEVERITIES),
        UniqueConstraint("rule_id", "number"),
    )

    id = pk()
    rule_id = fk("rules.id")
    number = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String, nullable=False)
    description = db.Column(db.Text, nullable=False)
    applies_to = db.Column(ARRAY(db.String), nullable=False)
    content_types = db.Column(ARRAY(db.String), nullable=False)
    quote_policy = db.Column(db.String, nullable=False)
    severity = db.Column(db.String, nullable=False)
    citation = db.Column(db.String, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)

    rule = db.relationship("Rule", back_populates="versions")


class Event(db.Model):
    __tablename__ = "events"
    __table_args__ = (Index(None, "submission_id", "created_at"),)

    id = pk()
    submission_id = fk("submissions.id")
    version_id = fk("versions.id", nullable=True)
    actor_id = fk("users.id")
    action = db.Column(db.String, nullable=False)
    details = db.Column(JSONB, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=now)

    actor = db.relationship("User")
