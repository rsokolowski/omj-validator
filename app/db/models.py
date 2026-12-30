"""SQLAlchemy ORM models for OMJ Validator.

These models define the database schema. For API serialization,
use the Pydantic models in app/models.py.
"""

import enum
from datetime import datetime, timezone
from typing import Optional


def utc_now():
    """Return current UTC time (timezone-aware)."""
    return datetime.now(timezone.utc)

from sqlalchemy import (
    Column,
    String,
    Integer,
    Text,
    DateTime,
    ForeignKey,
    Index,
    Enum,
    JSON,
    CheckConstraint,
    Date,
    SmallInteger,
    UniqueConstraint,
    Boolean,
    false as sa_false,
    func,
    text,
)
from sqlalchemy.orm import relationship

from .session import Base


class SubmissionStatus(str, enum.Enum):
    """Status of a submission through the processing pipeline."""
    PENDING = "pending"          # Uploaded, awaiting processing
    PROCESSING = "processing"    # Being analyzed by AI
    COMPLETED = "completed"      # Successfully scored
    FAILED = "failed"            # Processing failed


class IssueType(str, enum.Enum):
    """Type of issue detected in a submission by abuse detection."""
    NONE = "none"              # No issues detected - normal submission
    WRONG_TASK = "wrong_task"  # Student submitted solution to different task
    INJECTION = "injection"    # Prompt injection attempt detected


class UserStatus:
    """Values of users.status (plain strings, no DB enum - easier to extend)."""

    ACTIVE = "active"
    # Under 16 or a login/password account: inert until a parent confirms by e-mail
    PENDING_PARENT = "pending_parent"


# A user signs in with Google, or with a login + password (children without an
# e-mail). Login accounts always have a parent - the only recovery contact.
USER_IDENTITY_CHECK = (
    "google_sub IS NOT NULL OR (login IS NOT NULL AND password_hash IS NOT NULL)"
)
USER_LOGIN_PARENT_CHECK = "login IS NULL OR parent_id IS NOT NULL"


class UserDB(Base):
    """A student account: Google sign-in or login + password.

    ``id`` is our own identifier. For accounts created before login accounts
    existed it equals their Google ``sub`` (the column used to be called
    ``google_sub``), so upload directories and foreign keys never moved; new
    accounts get ``uuid4().hex``.
    """

    __tablename__ = "users"

    id = Column(String(255), primary_key=True)

    # Google's unique user identifier ('sub' claim); NULL for login accounts
    google_sub = Column(String(255), nullable=True, unique=True)

    # Google profile info; login accounts have neither (no child e-mail is collected)
    email = Column(String(255), nullable=True, unique=True, index=True)
    name = Column(String(255), nullable=True)

    # Login accounts: lower-case login and an argon2id hash
    login = Column(String(32), nullable=True, unique=True)
    password_hash = Column(String(255), nullable=True)

    # NULL = not asked yet (accounts created before the age step existed)
    birth_year = Column(SmallInteger, nullable=True)
    status = Column(
        String(16), nullable=False, default=UserStatus.ACTIVE, server_default=UserStatus.ACTIVE
    )
    # Set when entering pending_parent; the account is erased 14 days later
    # unless a parent confirms it (app/retention.py)
    pending_since = Column(DateTime, nullable=True)
    parent_id = Column(String(32), ForeignKey("parents.id"), nullable=True, index=True)
    # Bumped on a password reset; sessions carrying an older value are rejected
    session_version = Column(Integer, nullable=False, default=0, server_default="0")

    # Timestamps
    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    # Relationships
    submissions = relationship("SubmissionDB", back_populates="user", cascade="all, delete-orphan")
    private_tasks = relationship("PrivateTaskDB", back_populates="user", cascade="all, delete-orphan")
    ai_usage = relationship("AIUsageDB", cascade="all, delete-orphan")
    patterns = relationship("PatternDB", back_populates="user", cascade="all, delete-orphan")
    consents = relationship("ConsentDB", cascade="all, delete-orphan")
    push_subscriptions = relationship("PushSubscriptionDB", cascade="all, delete-orphan")
    reminder_settings = relationship("ReminderSettingsDB", cascade="all, delete-orphan")
    # Not deleted with the account: the rows are the per-parent send log and
    # must keep counting for 24 h (user_id becomes NULL, nothing personal is
    # left in them). Retention removes them 30 days after expiry.
    email_tokens = relationship("EmailTokenDB")
    parent = relationship("ParentDB", back_populates="children")

    __table_args__ = (
        CheckConstraint(USER_IDENTITY_CHECK, name="ck_users_identity"),
        CheckConstraint(USER_LOGIN_PARENT_CHECK, name="ck_users_login_parent"),
    )

    @property
    def is_login_account(self) -> bool:
        return self.login is not None

    def __repr__(self) -> str:
        return f"<User {self.id[:8]}>"


class ParentDB(Base):
    """A parent's (or guardian's) e-mail address, shared by siblings.

    No password and no profile: a parent proves control of the address by
    clicking a link we e-mailed (email_tokens). Deleted together with the last
    child pointing at it.
    """

    __tablename__ = "parents"

    id = Column(String(32), primary_key=True)  # uuid4().hex
    email = Column(String(255), nullable=False, unique=True)  # lower-cased, trimmed
    created_at = Column(DateTime, nullable=False, default=utc_now)

    children = relationship("UserDB", back_populates="parent")
    email_tokens = relationship("EmailTokenDB", cascade="all, delete-orphan")

    def __repr__(self) -> str:
        return f"<Parent {self.id[:8]}>"


class ConsentKind:
    SELF = "self"  # 16+, ticked the terms checkbox
    PARENT = "parent"  # a parent clicked "Wyrażam zgodę"


class ConsentDB(Base):
    """Proof of consent (RODO art. 7(1)). No IP, no user agent - minimisation."""

    __tablename__ = "consents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(255), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(8), nullable=False)
    parent_id = Column(String(32), ForeignKey("parents.id", ondelete="SET NULL"), nullable=True)
    terms_version = Column(String(32), nullable=False)
    given_at = Column(DateTime, nullable=False, default=utc_now)


class EmailTokenPurpose:
    CONSENT = "consent"  # 14 days, single use
    PASSWORD_RESET = "password_reset"  # 1 hour, single use
    PARENT_MANAGE = "parent_manage"  # 30 days, reusable until expiry


class EmailTokenDB(Base):
    """A link we e-mailed to a parent. Only the SHA-256 of the token is stored.

    Rows double as the send log for the e-mail rate limits (counted by parent
    or by child in the last 24 h) and are purged 30 days after expiry.
    """

    __tablename__ = "email_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    purpose = Column(String(16), nullable=False)
    # SET NULL, not CASCADE: an erased account's links stay as the parent's
    # send log (rate limits) - see UserDB.email_tokens
    user_id = Column(String(255), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    parent_id = Column(String(32), ForeignKey("parents.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    used_at = Column(DateTime, nullable=True)


class LoginFailureDB(Base):
    """A failed login/password attempt, for the brute-force lockout. Kept 24 h."""

    __tablename__ = "login_failures"

    id = Column(Integer, primary_key=True, autoincrement=True)
    login = Column(String(64), nullable=False, index=True)
    # HMAC of the client IP with the session secret - never the address itself
    ip_hash = Column(String(64), nullable=False, index=True)
    at = Column(DateTime, nullable=False, default=utc_now, index=True)


# A submission points at exactly one task: an OMJ one or a private one
SUBMISSION_TASK_REF_CHECK = (
    "(year IS NOT NULL AND etap IS NOT NULL AND task_number IS NOT NULL "
    "AND private_task_id IS NULL) OR "
    "(year IS NULL AND etap IS NULL AND task_number IS NULL "
    "AND private_task_id IS NOT NULL)"
)


class SubmissionDB(Base):
    """Student solution submission with AI scoring."""

    __tablename__ = "submissions"

    # Primary key (8-char UUID excerpt, matching existing format)
    id = Column(String(8), primary_key=True)

    # Foreign key to user
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    # Task identification: EITHER an OMJ task (year, etap, task_number) OR a
    # private task (private_task_id) - never both, never neither. Enforced by
    # ck_submissions_task_ref, because every OMJ aggregate (progress graph,
    # stats) relies on private rows having NULL OMJ fields.
    year = Column(String(10), nullable=True)
    etap = Column(String(10), nullable=True)
    task_number = Column(Integer, nullable=True)
    private_task_id = Column(
        String(12),
        ForeignKey("private_tasks.id", ondelete="CASCADE"),
        nullable=True,
    )

    # How many hints of a private task the student had revealed before this
    # submission (0 for OMJ tasks, whose hints are revealed client-side only)
    hints_used = Column(Integer, nullable=False, default=0, server_default="0")

    # Pattern practised by this submission ("Rozwiąż zadanie" on a pattern
    # card); the grading result then counts as a review of that pattern
    pattern_id = Column(
        String(12),
        ForeignKey("patterns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Submission data
    timestamp = Column(DateTime, nullable=False, default=utc_now)
    status = Column(
        Enum(SubmissionStatus),
        nullable=False,
        default=SubmissionStatus.COMPLETED
    )

    # Image paths stored as JSON array
    images = Column(JSON, nullable=False)
    # Typed solution: plain text with $LaTeX$ (max settings.submission_text_max_chars
    # code points). A row has images, solution_text or both; images stays NOT NULL
    # ([] for a text-only submission). Never edited after submit, so the column
    # is its own snapshot - nothing goes into scoring_meta for it.
    solution_text = Column(Text, nullable=True)
    # SHA-256 of each photo as uploaded (before sanitizing), in the order of
    # images. Used only to refuse re-grading the same photos and to warn about a
    # photo sent for another task (app/resubmission.py). NULL for rows from
    # before 2026-12-14 - those are never treated as duplicates.
    photo_hashes = Column(JSON, nullable=True)

    # Scoring results (nullable for failed submissions)
    score = Column(Integer, nullable=True)
    feedback = Column(Text, nullable=True)

    # Error tracking
    error_message = Column(Text, nullable=True)

    # Abuse detection
    issue_type = Column(
        Enum(IssueType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=IssueType.NONE,
        index=True  # For admin filtering
    )
    abuse_score = Column(Integer, nullable=False, default=0)  # 0-100 confidence

    # LLM metadata (model, tokens, cost, timing, raw response, etc.)
    scoring_meta = Column(JSON, nullable=True)

    # Row timestamp
    created_at = Column(DateTime, nullable=False, default=utc_now)

    # Relationships
    user = relationship("UserDB", back_populates="submissions")
    private_task = relationship("PrivateTaskDB", back_populates="submissions")
    disputes = relationship(
        "GradeDisputeDB", back_populates="submission", cascade="all, delete-orphan",
        order_by="GradeDisputeDB.id",
    )

    # Indexes for common queries
    __table_args__ = (
        # Progress queries: get user's best score per task
        Index("ix_submissions_user_task", "user_id", "year", "etap", "task_number"),
        # Task stats: get all submissions for a task
        Index("ix_submissions_task", "year", "etap", "task_number"),
        # Private task history
        Index("ix_submissions_user_private_task", "user_id", "private_task_id"),
        CheckConstraint(SUBMISSION_TASK_REF_CHECK, name="ck_submissions_task_ref"),
    )

    def __repr__(self) -> str:
        return f"<Submission {self.id} task={self.year}/{self.etap}/{self.task_number} score={self.score}>"


class PrivateTaskDB(Base):
    """A task a student added themselves - from a photo or typed in.

    Visible only to its owner. The statement is text the student confirmed
    (possibly after AI extraction from a photo of a booklet page), so it may be
    third-party material: it is never shared, listed or indexed, and it expires
    with retention_private_task_months after the last activity.
    """

    __tablename__ = "private_tasks"

    # secrets.token_urlsafe(9) - 12 URL-safe chars, unguessable
    id = Column(String(12), primary_key=True)

    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    title = Column(String(120), nullable=False)
    content = Column(Text, nullable=False)
    source_label = Column(String(120), nullable=True)
    category = Column(String(20), nullable=True)
    difficulty = Column(Integer, nullable=True)

    # Up to 4 progressive hints. Revealed one at a time through the API so
    # "solved with a hint" can be recorded honestly.
    hints = Column(JSON, nullable=False, default=list)
    # Highest hint number ever revealed - a reload shows these again
    hints_revealed = Column(Integer, nullable=False, default=0, server_default="0")
    # Highest hint revealed since the last submission; copied onto the next
    # submission's hints_used and reset
    pending_hints_used = Column(Integer, nullable=False, default=0, server_default="0")

    # Relative paths of the original photos of the problem ([] when typed)
    source_images = Column(JSON, nullable=False, default=list)
    origin = Column(String(10), nullable=False)  # "photo" | "typed"

    # Model, tokens, cost of the extraction/hint calls. A "thinking" key, if
    # present, is stripped by retention like submissions.scoring_meta.
    extraction_meta = Column(JSON, nullable=True)

    # Drill exercise generated for a pattern ("Ćwiczenia do wzorca"): the
    # pattern it drills, "easy" | "medium", and a short final answer. NULL for
    # tasks the student added. Deleting the pattern deletes its exercises in
    # code (photos too); SET NULL is only the database's fallback.
    pattern_id = Column(
        String(12),
        ForeignKey("patterns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    exercise_level = Column(String(8), nullable=True)
    answer = Column(Text, nullable=True)
    # Worked solution using the pattern (exercises generated since 2026-10-22)
    solution = Column(Text, nullable=True)
    # The student marked the exercise as broken ("Zadanie jest błędne") - never offered again
    rejected_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    # Bumped on create, edit and every submission - drives retention
    last_activity_at = Column(DateTime, nullable=False, default=utc_now, index=True)

    user = relationship("UserDB", back_populates="private_tasks")
    submissions = relationship(
        "SubmissionDB",
        back_populates="private_task",
        cascade="all, delete-orphan",
    )
    pattern_links = relationship(
        "PatternLinkDB",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # The pattern an exercise drills (None for the student's own tasks)
    pattern = relationship("PatternDB", foreign_keys=[pattern_id])

    __table_args__ = (
        Index("ix_private_tasks_user_activity", "user_id", "last_activity_at"),
    )

    def __repr__(self) -> str:
        return f"<PrivateTask {self.id}>"


class GradeDisputeDB(Base):
    """One message of a student who disagrees with a grade, and the answer to it.

    status: checking (the model is looking) -> approved (it raised the grade),
    answered (the grade stays) or waiting (it stays again: an admin decides ->
    approved / rejected, with decided_at); failed = no answer came, the message
    does not count.
    """

    __tablename__ = "grade_disputes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    submission_id = Column(
        String(8), ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message = Column(Text, nullable=False)
    answer = Column(Text, nullable=True)
    status = Column(String(10), nullable=False, default="checking")
    score_before = Column(SmallInteger, nullable=False)
    proposed_score = Column(SmallInteger, nullable=True)  # the new score, from the model or an admin
    created_at = Column(DateTime, nullable=False, default=utc_now)
    decided_at = Column(DateTime, nullable=True)  # only when a person decided
    decided_by = Column(String(255), nullable=True)  # admin e-mail
    decision_note = Column(Text, nullable=True)  # the admin's words to the student

    submission = relationship("SubmissionDB", back_populates="disputes")

    __table_args__ = (
        # At most one message being checked or waiting for the admin per grade
        Index(
            "uq_grade_disputes_open",
            "submission_id",
            unique=True,
            postgresql_where=text("status IN ('checking', 'waiting')"),
            sqlite_where=text("status IN ('checking', 'waiting')"),
        ),
    )


class AIUsageDB(Base):
    """One AI call that is not a submission (task extraction, hint generation).

    Submissions are rate-limited by counting submission rows. The calls made
    while creating a private task have no such row, so without this table they
    would be unlimited - a public page that turns any photo into a Gemini call.
    Holds no content: kind, time, and model/token/cost numbers only.
    """

    __tablename__ = "ai_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # "private_extract" | "private_create" | "private_regen"
    kind = Column(String(32), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    meta = Column(JSON, nullable=True)

    def __repr__(self) -> str:
        return f"<AIUsage {self.kind} at {self.created_at}>"


# A pattern link points at exactly one task: an OMJ one or a private one
PATTERN_LINK_REF_CHECK = (
    "(task_key IS NOT NULL AND private_task_id IS NULL) OR "
    "(task_key IS NULL AND private_task_id IS NOT NULL)"
)


class PatternDB(Base):
    """A problem-solving pattern a student wrote down ("Wzorce").

    "When I see <trigger> in a problem, try <action>". Private to its owner,
    reviewed with spaced repetition (app/patterns/srs.py) and linked to tasks
    that exercise it. Expires with retention_pattern_months after the last
    activity.
    """

    __tablename__ = "patterns"

    # secrets.token_urlsafe(9) - 12 URL-safe chars, unguessable
    id = Column(String(12), primary_key=True)
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    trigger = Column(Text, nullable=False)
    action = Column(Text, nullable=False)
    example = Column(Text, nullable=True)
    category = Column(String(20), nullable=True)
    # Up to 3 ids from data/skills.json - used to find OMJ tasks to link
    skills = Column(JSON, nullable=False, default=list)
    origin = Column(String(16), nullable=False)  # "own" | "ai_suggested"
    # Refine rounds with the AI (at most 10, oldest dropped first)
    refinement = Column(JSON, nullable=False, default=list)

    # Spaced repetition: level 1-3, 4 = maintenance; streak = successes in a
    # row at this level (0/1); due_on = Europe/Warsaw calendar day
    srs_level = Column(SmallInteger, nullable=False, default=1, server_default="1")
    srs_streak = Column(SmallInteger, nullable=False, default=0, server_default="0")
    due_on = Column(Date, nullable=False, index=True)
    review_count = Column(Integer, nullable=False, default=0, server_default="0")
    lapse_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_reviewed_at = Column(DateTime, nullable=True)
    # Paused: kept, but out of the review queue
    archived_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    # Bumped by edits, refine rounds, reviews and practice results - drives retention
    last_activity_at = Column(DateTime, nullable=False, default=utc_now, index=True)

    user = relationship("UserDB", back_populates="patterns")
    links = relationship(
        "PatternLinkDB",
        back_populates="pattern",
        cascade="all, delete-orphan",
        order_by="PatternLinkDB.id",
    )
    reviews = relationship(
        "PatternReviewDB",
        back_populates="pattern",
        cascade="all, delete-orphan",
        order_by="PatternReviewDB.id",
    )
    # Submissions keep their row when the pattern goes (FK SET NULL)
    submissions = relationship("SubmissionDB", passive_deletes=True)

    __table_args__ = (Index("ix_patterns_user_due", "user_id", "due_on"),)

    def __repr__(self) -> str:
        return f"<Pattern {self.id}>"


class PatternExerciseBatchDB(Base):
    """One background generation of drill exercises for a pattern.

    ``running`` while the model call is in flight (at most one per pattern),
    then ``done`` (``created_count`` exercises saved) or ``failed`` with an
    ``error`` code. ``acknowledged`` once the student saw the "ready" popup.
    """

    __tablename__ = "pattern_exercise_batches"

    # secrets.token_urlsafe(9) - 12 URL-safe chars
    id = Column(String(12), primary_key=True)
    pattern_id = Column(
        String(12),
        ForeignKey("patterns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String(10), nullable=False)  # "running" | "done" | "failed"
    requested = Column(Integer, nullable=False)
    created_count = Column(Integer, nullable=False, default=0, server_default="0")
    # "off_topic" | "refused" | "empty" | "ai_error" | "interrupted" | "pattern_deleted"
    error = Column(String(32), nullable=True)
    acknowledged = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    created_at = Column(DateTime, nullable=False, default=utc_now)
    finished_at = Column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return f"<PatternExerciseBatch {self.id} {self.status}>"


class PatternLinkDB(Base):
    """A task connected to a pattern: where it came from, or where to practise it."""

    __tablename__ = "pattern_links"

    id = Column(Integer, primary_key=True, autoincrement=True)
    pattern_id = Column(
        String(12),
        ForeignKey("patterns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Both indexed: "patterns of this task" lists and the private task cascade
    task_key = Column(String(32), nullable=True, index=True)  # OMJ "{year}_{etap}_{num}"
    private_task_id = Column(
        String(12),
        ForeignKey("private_tasks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    role = Column(String(10), nullable=False)  # "source" | "practice"
    origin = Column(String(8), nullable=False)  # "ai" | "manual"
    # "rejected" rows stay so the AI never suggests the same task again
    status = Column(String(10), nullable=False)  # "suggested" | "accepted" | "rejected"
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)

    pattern = relationship("PatternDB", back_populates="links")

    __table_args__ = (
        CheckConstraint(PATTERN_LINK_REF_CHECK, name="ck_pattern_links_ref"),
        UniqueConstraint("pattern_id", "task_key", name="uq_pattern_links_task_key"),
        UniqueConstraint("pattern_id", "private_task_id", name="uq_pattern_links_private_task"),
    )


class PatternReviewDB(Base):
    """One review of a pattern: a recall card or a graded practice task."""

    __tablename__ = "pattern_reviews"

    id = Column(Integer, primary_key=True, autoincrement=True)
    pattern_id = Column(
        String(12),
        ForeignKey("patterns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind = Column(String(8), nullable=False)  # "exercise" | "recall" | legacy "task"
    outcome = Column(String(8), nullable=False)  # "fail" | "hard" | "ok"
    # What the student typed from memory (recall reviews only)
    recall_text = Column(Text, nullable=True)
    submission_id = Column(
        String(8),
        ForeignKey("submissions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    level_before = Column(SmallInteger, nullable=False)
    level_after = Column(SmallInteger, nullable=False)
    due_before = Column(Date, nullable=False)
    due_after = Column(Date, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    # Exercise reviews: the exercise shown, and whether the trigger was visible
    private_task_id = Column(
        String(12),
        ForeignKey("private_tasks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    trigger_shown = Column(Boolean, nullable=True)

    pattern = relationship("PatternDB", back_populates="reviews")


class DeletedAccountQuotaDB(Base):
    """Rate-limit residue left behind when a user erases their account.

    Deleting an account removes its submissions, and the submission rows are
    what the 24h rate limits count. Without this table a user who hit the daily
    cap could delete the account, sign in again with the same Google account and
    get a fresh budget - repeatedly, until the whole global daily budget (and
    the Gemini bill that goes with it) was gone.

    So erasure leaves a tombstone: an HMAC of the Google sub (irreversible, and
    useless without the server-side salt), how many submissions were inside the
    window, and when the window ends. It carries no name, no e-mail, no readable
    identifier, and it is deleted as soon as the window closes - typically 24h.
    """

    __tablename__ = "deleted_account_quota"

    # HMAC-SHA256 of repositories.quota_identity() (the Google sub for Google
    # accounts, the account id otherwise), hex - see repositories.hash_user_id
    user_hash = Column(String(64), primary_key=True)

    # Submissions the deleted account made inside the rate limit window
    submission_count = Column(Integer, nullable=False, default=0)

    # Non-submission AI calls (ai_usage rows) inside the window - same reason
    ai_usage_count = Column(Integer, nullable=False, default=0, server_default="0")

    # Oldest counted submission, used for Retry-After / reset headers
    oldest_submission_at = Column(DateTime, nullable=True)

    # When this tombstone stops counting and may be deleted
    expires_at = Column(DateTime, nullable=False, index=True)

    created_at = Column(DateTime, nullable=False, default=utc_now)

    def __repr__(self) -> str:
        return (
            f"<DeletedAccountQuota {self.user_hash[:8]}... "
            f"count={self.submission_count} expires={self.expires_at}>"
        )


class AdminAccessLogDB(Base):
    """Who looked at whose data in the admin panel (RODO art. 5(2)).

    An admin can read every submission, every uploaded photo and search users.
    Without a record of that there is no way to demonstrate accountability or to
    notice an admin browsing a particular child's work.

    Deliberately minimal: it stores identifiers and a resource label, never any
    content - no feedback text, no scores, no file bytes - so the audit trail
    cannot become the next place personal data leaks from. It is not exposed
    through any API; it is read directly from the database during an audit, and
    it expires like everything else (retention_admin_audit_months).
    """

    __tablename__ = "admin_access_log"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # The admin who looked. Staff acting in a professional capacity, and the
    # whole point of the record is that they are identifiable.
    admin_email = Column(String(255), nullable=False, index=True)

    # Whose data was looked at. NULL for listings not scoped to one user.
    # Replaced with an irreversible digest if that user later erases the account.
    subject_user_id = Column(String(255), nullable=True, index=True)

    # What was accessed, e.g. "admin_submissions_list", "upload", "user_search"
    resource = Column(String(64), nullable=False)

    # Optional identifier of the concrete object (submission id, upload path).
    # Never free-form user input - a search query would itself be personal data.
    resource_id = Column(String(255), nullable=True)

    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)

    def __repr__(self) -> str:
        return (
            f"<AdminAccessLog {self.resource} by {self.admin_email} "
            f"at {self.created_at}>"
        )


class PushSubscriptionDB(Base):
    """One device that accepts Web Push reminders (app/push).

    ``endpoint`` is the push service URL the browser gave us (Apple, FCM,
    Mozilla, Microsoft - checked on the way in and before every send); ``p256dh``
    and ``auth`` encrypt the payload for that device only. Deleted on "Wyłącz",
    with the account, when the push service answers 404/410 and when the
    endpoint no longer passes the check.
    """

    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    endpoint = Column(Text, nullable=False, unique=True)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    # users.session_version when the device was switched on: a password reset
    # (which bumps it) silences devices until they are switched on again
    session_version = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, nullable=False, default=utc_now)
    last_success_at = Column(DateTime, nullable=True)


class ReminderSettingsDB(Base):
    """When to remind a user about due patterns. No row = the defaults.

    ``last_run_on`` (Europe/Warsaw day) is claimed before sending, so a user
    gets at most one reminder a day.
    """

    __tablename__ = "reminder_settings"

    user_id = Column(
        String(255),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    weekday_time = Column(String(5), nullable=False)  # "HH:MM", Europe/Warsaw
    weekend_time = Column(String(5), nullable=False)
    last_run_on = Column(Date, nullable=True)


class AppSettingDB(Base):
    """Runtime settings an admin can change without a deploy.

    Only "ai_model" ({"provider", "model"}) today. Secrets never go here - API
    keys stay in the environment.
    """

    __tablename__ = "app_settings"

    key = Column(String(64), primary_key=True)
    value = Column(JSON, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    updated_by = Column(String, nullable=True)
