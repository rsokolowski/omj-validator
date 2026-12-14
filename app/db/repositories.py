"""Repository pattern for data access in OMJ Validator.

Repositories abstract database operations and convert between
SQLAlchemy models and Pydantic models.
"""

import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from .models import AdminAccessLogDB, AppSettingDB, DeletedAccountQuotaDB, UserDB, SubmissionDB, SubmissionStatus, IssueType
from ..models import Submission, SubmissionStatus as PydanticSubmissionStatus, IssueType as PydanticIssueType
from ..config import settings
from ..privacy import mask_email, mask_user_id


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Ensure datetime has UTC timezone for proper frontend localization.

    PostgreSQL DateTime columns without timezone=True return naive datetimes.
    JavaScript interprets ISO strings without timezone as local time, so we
    must explicitly add UTC timezone before serialization.

    Note: This codebase stores all timestamps as UTC (using utc_now() default).
    Naive datetimes are assumed to be UTC and get the UTC timezone attached.
    Already timezone-aware datetimes are returned unchanged.

    Args:
        dt: A datetime object (may be naive, timezone-aware, or None)

    Returns:
        A timezone-aware datetime in UTC, or None if input was None
    """
    if dt is None:
        return dt
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt

logger = logging.getLogger(__name__)

# Submissions older than this are considered stale and marked as failed: the
# longest a healthy grading can take - waiting for a grading slot, the primary
# provider's timeout and, after a failover, the backup's - plus a buffer.
SUBMISSION_TIMEOUT_SECONDS = (
    settings.ai_grading_queue_timeout
    + settings.gemini_timeout
    + settings.anthropic_timeout
    + 60
)

# scoring_meta key on a FAILED submission we refused on our side before any AI
# call (grading queue full, daily AI budget spent, task PDF missing). Value:
# the reason. Such a row stays in the history with its error message but does
# not count toward any submission limit - see counts_toward_limits().
QUOTA_RELEASED_KEY = "quota_released"


def counts_toward_limits():
    """Filter clause: submissions that use up a daily slot (not released ones).

    Missing key, SQL NULL and JSON null scoring_meta all extract as NULL.
    """
    return SubmissionDB.scoring_meta[QUOTA_RELEASED_KEY].as_string().is_(None)


def hash_user_id(user_id: str) -> str:
    """Irreversible, salted digest of a Google sub.

    Used for the rate-limit tombstone left behind by account erasure: it must be
    possible to recognise the same person coming back within the window, but the
    stored value must not identify anyone on its own. HMAC (not a plain hash)
    so that guessing candidate ids cannot reproduce the digest without the
    server-side key.
    """
    key = (settings.session_secret_key or "").encode("utf-8")
    return hmac.new(key, user_id.encode("utf-8"), hashlib.sha256).hexdigest()


class AdminAccessLogRepository:
    """Audit trail of admin access to other users' data (see AdminAccessLogDB)."""

    def __init__(self, db: Session):
        self.db = db

    def record(
        self,
        admin_email: str,
        resource: str,
        subject_user_id: Optional[str] = None,
        resource_id: Optional[str] = None,
        admin_user_id: Optional[str] = None,
    ) -> Optional[AdminAccessLogDB]:
        """Record one admin access. Returns None when nothing was recorded.

        An admin looking at their own submissions is noise, not an audit event,
        so it is skipped. Failures are swallowed and logged: an audit write must
        never break the page an admin is trying to open.
        """
        if subject_user_id and admin_user_id and subject_user_id == admin_user_id:
            return None

        try:
            entry = AdminAccessLogDB(
                admin_email=admin_email,
                subject_user_id=subject_user_id,
                resource=resource,
                resource_id=resource_id,
            )
            self.db.add(entry)
            self.db.commit()
            return entry
        except Exception as e:
            self.db.rollback()
            logger.warning(f"Admin access audit write failed: {type(e).__name__}: {e}")
            return None

    def pseudonymize_subject(self, user_id: str) -> int:
        """Replace a subject's raw id with an irreversible digest.

        Called when that user erases their account: the accountability record of
        "an admin looked at somebody's data" survives, but the identifier of the
        erased account does not. Returns the number of rows updated.
        """
        return (
            self.db.query(AdminAccessLogDB)
            .filter(AdminAccessLogDB.subject_user_id == user_id)
            .update({AdminAccessLogDB.subject_user_id: hash_user_id(user_id)})
        )


class AppSettingsRepository:
    """Key/value runtime settings (app_settings)."""

    def __init__(self, db: Session):
        self.db = db

    def get(self, key: str) -> Optional[AppSettingDB]:
        return self.db.get(AppSettingDB, key)

    def set(self, key: str, value: dict, updated_by: Optional[str]) -> AppSettingDB:
        row = self.get(key)
        if row is None:
            row = AppSettingDB(key=key, value=value, updated_by=updated_by)
            self.db.add(row)
        else:
            row.value = value
            row.updated_by = updated_by  # updated_at: column onupdate
        self.db.commit()
        self.db.refresh(row)
        return row


def quota_identity(db: Session, user_id: str) -> str:
    """Who stands behind an account, for the erasure tombstone.

    Erasing an account and registering again must not hand out a fresh daily
    budget, so a Google account's tombstone is keyed by its Google sub: the
    same Google account registering again gets a new random id but the same
    key. Accounts created before login accounts existed have
    ``id == google_sub``, so their key - and every tombstone written before -
    is unchanged. Login accounts are keyed by their id: a new login account
    needs a fresh parent confirmation, which is friction enough.

    ``db.get`` reads the identity map first, so on a request path where the
    account is already loaded (current_account) this costs no query.
    """
    user = db.get(UserDB, user_id)
    if user is not None and user.google_sub:
        return user.google_sub
    return user_id


class DeletedAccountQuotaRepository:
    """Rate-limit tombstones for erased accounts (see DeletedAccountQuotaDB).

    Every method takes the account id and keys the tombstone by
    quota_identity(), so record (before erasure) and lookup (from the new
    account) meet. The key is computed once per account per repository.
    """

    def __init__(self, db: Session):
        self.db = db
        self._keys: dict[str, str] = {}

    def _key(self, user_id: str) -> str:
        if user_id not in self._keys:
            self._keys[user_id] = hash_user_id(quota_identity(self.db, user_id))
        return self._keys[user_id]

    def record_deletion(
        self,
        user_id: str,
        submission_count: int,
        oldest_submission_at: Optional[datetime],
        newest_submission_at: Optional[datetime] = None,
        window_hours: int = 24,
        ai_usage_count: int = 0,
        ai_usage_newest_at: Optional[datetime] = None,
    ) -> Optional[DeletedAccountQuotaDB]:
        """Remember how much quota an erased account had already used.

        No-op when the account made no submissions inside the window - there is
        nothing to carry over and no reason to store anything.

        Expiry is anchored on the NEWEST submission, not the oldest. The whole
        count is carried as one block, so anchoring it on the oldest would hand
        every slot back at once well before a surviving account would have got
        them: 30 submissions spread across the window, oldest at T-23h, would
        release all 30 at T+1h instead of trickling out until T+24h. Anchoring
        on the newest errs the other way - conservative, which is the right
        direction for an abuse guard.

        oldest_submission_at is still stored, because that is what the reset /
        Retry-After headers should point at (when the FIRST slot frees up).

        ai_usage_count carries the non-submission AI calls (private task
        extraction and hint generation) the same way; the block expires at the
        later of the two newest timestamps.
        """
        submission_count = max(0, submission_count or 0)
        ai_usage_count = max(0, ai_usage_count or 0)
        if submission_count <= 0 and ai_usage_count <= 0:
            return None

        now = datetime.now(timezone.utc)
        anchors = [
            a for a in (
                ensure_utc(newest_submission_at) or ensure_utc(oldest_submission_at),
                ensure_utc(ai_usage_newest_at),
            ) if a is not None
        ]
        anchor = max(anchors) if anchors else now
        expires_at = (anchor + timedelta(hours=window_hours)).replace(tzinfo=None)
        user_hash = self._key(user_id)

        tombstone = (
            self.db.query(DeletedAccountQuotaDB)
            .filter(DeletedAccountQuotaDB.user_hash == user_hash)
            .first()
        )
        if tombstone:
            # Same person deleting again inside the window - quota accumulates
            tombstone.submission_count += submission_count
            tombstone.ai_usage_count = (tombstone.ai_usage_count or 0) + ai_usage_count
            if tombstone.expires_at < expires_at:
                tombstone.expires_at = expires_at
            # Reset headers should still point at the earliest counted submission
            new_oldest = ensure_utc(oldest_submission_at)
            if new_oldest is not None:
                naive_oldest = new_oldest.replace(tzinfo=None)
                if tombstone.oldest_submission_at is None or naive_oldest < tombstone.oldest_submission_at:
                    tombstone.oldest_submission_at = naive_oldest
        else:
            tombstone = DeletedAccountQuotaDB(
                user_hash=user_hash,
                submission_count=submission_count,
                ai_usage_count=ai_usage_count,
                oldest_submission_at=(
                    ensure_utc(oldest_submission_at).replace(tzinfo=None)
                    if oldest_submission_at
                    else None
                ),
                expires_at=expires_at,
            )
            self.db.add(tombstone)

        self.db.commit()
        logger.info(
            f"Recorded rate-limit tombstone for erased account "
            f"({submission_count} submissions, {ai_usage_count} AI calls, "
            f"expires {expires_at})"
        )
        return tombstone

    def get_user_carryover(self, user_id: str) -> tuple[int, Optional[datetime]]:
        """(count, expires_at) still counting against a returning user.

        The second element is when the carried-over quota is released, NOT the
        oldest submission behind it. The whole count is one block that expires
        at once (see record_deletion), so expires_at is the only moment at which
        anything actually frees up - which is what Retry-After has to report.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        tombstone = (
            self.db.query(DeletedAccountQuotaDB)
            .filter(
                DeletedAccountQuotaDB.user_hash == self._key(user_id),
                DeletedAccountQuotaDB.expires_at > now,
            )
            .first()
        )
        if not tombstone:
            return 0, None
        return tombstone.submission_count, tombstone.expires_at

    def get_user_ai_usage_carryover(self, user_id: str) -> int:
        """AI calls (ai_usage rows) an erased account made that still count."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        tombstone = (
            self.db.query(DeletedAccountQuotaDB)
            .filter(
                DeletedAccountQuotaDB.user_hash == self._key(user_id),
                DeletedAccountQuotaDB.expires_at > now,
            )
            .first()
        )
        return (tombstone.ai_usage_count or 0) if tombstone else 0

    def get_global_carryover_blocks(self) -> list[tuple[int, datetime]]:
        """Every live tombstone as a (count, expires_at) block.

        Kept as separate blocks rather than one sum, because each is released at
        its own moment and the reset calculation needs them individually.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rows = (
            self.db.query(
                DeletedAccountQuotaDB.submission_count,
                DeletedAccountQuotaDB.expires_at,
            )
            .filter(DeletedAccountQuotaDB.expires_at > now)
            .all()
        )
        return [(int(count or 0), expires_at) for count, expires_at in rows]

    def purge_expired(self) -> int:
        """Delete tombstones whose window has closed. Returns how many went."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        count = (
            self.db.query(DeletedAccountQuotaDB)
            .filter(DeletedAccountQuotaDB.expires_at <= now)
            .delete()
        )
        if count:
            self.db.commit()
            logger.debug(f"Purged {count} expired rate-limit tombstones")
        return count


class UserRepository:
    """Repository for user data access."""

    def __init__(self, db: Session):
        self.db = db

    def get(self, user_id: str) -> Optional[UserDB]:
        """Get user by our own id (``users.id``)."""
        return self.db.get(UserDB, user_id)

    def get_by_google_sub(self, google_sub: str) -> Optional[UserDB]:
        """Get user by Google identity ('sub' claim)."""
        return self.db.query(UserDB).filter(UserDB.google_sub == google_sub).first()

    def get_by_login(self, login: str) -> Optional[UserDB]:
        """Get a login/password account (logins are stored lower-case)."""
        return self.db.query(UserDB).filter(UserDB.login == login.strip().lower()).first()

    def get_by_email(self, email: str) -> Optional[UserDB]:
        """Get user by email address."""
        return self.db.query(UserDB).filter(UserDB.email == email).first()

    def update_google_profile(self, user: UserDB, email: str, name: Optional[str]) -> UserDB:
        """Refresh the Google profile on every Google login."""
        user.email = email
        user.name = name
        user.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(user)
        logger.debug(f"Updated user: {mask_email(email)}")
        return user

    def create_or_update(
        self,
        google_sub: str,
        email: str,
        name: Optional[str] = None,
        **fields,
    ) -> UserDB:
        """Create a Google user (``id == google_sub``) or refresh its profile.

        Used for the dev "anonymous" account and by tests; real Google
        registrations go through app/accounts/service.py, which gives new
        users a random id.
        """
        user = self.get_by_google_sub(google_sub)

        if user:
            return self.update_google_profile(user, email, name)

        user = UserDB(id=google_sub, google_sub=google_sub, email=email, name=name, **fields)
        self.db.add(user)
        logger.info(f"Created new user: {mask_email(email)}")
        self.db.commit()
        self.db.refresh(user)
        return user

    def delete(self, user_id: str) -> bool:
        """Delete a user and all their submissions (cascade)."""
        user = self.get(user_id)
        if user:
            self.db.delete(user)
            self.db.commit()
            logger.info(f"Deleted user: {mask_user_id(user_id)}")
            return True
        return False

    def count_recent_users(self, hours: int = 24, with_parent: Optional[bool] = None) -> int:
        """Count users created in the last N hours (for rate limiting).

        with_parent: True - only accounts registered with a parent's address
        (pending or since approved), False - only the others, None - all.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        query = self.db.query(func.count(UserDB.id)).filter(UserDB.created_at >= threshold)
        if with_parent is True:
            query = query.filter(UserDB.parent_id.isnot(None))
        elif with_parent is False:
            query = query.filter(UserDB.parent_id.is_(None))
        return query.scalar() or 0

    def get_rate_limit_info(self, hours: int = 24) -> tuple[int, Optional[datetime]]:
        """Get rate limit info: (count, oldest_timestamp) for new users.

        Returns:
            Tuple of (count of recent users, timestamp of oldest user in window).
            The oldest timestamp can be used to calculate when the rate limit resets.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = (
            self.db.query(
                func.count(UserDB.id),
                func.min(UserDB.created_at),
            )
            .filter(UserDB.created_at >= threshold)
            .first()
        )
        count = result[0] or 0
        oldest = result[1]
        return count, oldest

    def search_by_email(self, query: str, limit: int = 10) -> list[UserDB]:
        """Search users by email or login prefix (case-insensitive).

        Used for admin panel autocomplete.

        Args:
            query: Search query (prefix match, minimum 2 characters)
            limit: Maximum number of results

        Returns:
            List of matching users ordered by email.
        """
        # Require minimum 2 characters to prevent scanning all users
        if not query or len(query) < 2:
            return []
        return (
            self.db.query(UserDB)
            .filter(UserDB.email.ilike(f"{query}%") | UserDB.login.ilike(f"{query}%"))
            .order_by(UserDB.email, UserDB.login)
            .limit(limit)
            .all()
        )

    def get_all(self) -> list[UserDB]:
        """Get all users ordered by email.

        Used for admin panel user filter dropdown.
        """
        return self.db.query(UserDB).order_by(UserDB.email).all()

    def get_by_ids(self, user_ids: list[str]) -> dict[str, UserDB]:
        """Get multiple users by id in a single query.

        Returns:
            Dict mapping users.id to UserDB
        """
        if not user_ids:
            return {}
        users = (
            self.db.query(UserDB)
            .filter(UserDB.id.in_(user_ids))
            .all()
        )
        return {user.id: user for user in users}


class SubmissionRepository:
    """Repository for submission data access."""

    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        id: str,
        user_id: str,
        year: Optional[str],
        etap: Optional[str],
        task_number: Optional[int],
        images: list[str],
        score: Optional[int] = None,
        feedback: Optional[str] = None,
        status: SubmissionStatus = SubmissionStatus.COMPLETED,
        error_message: Optional[str] = None,
        issue_type: IssueType = IssueType.NONE,
        abuse_score: int = 0,
        scoring_meta: Optional[dict] = None,
        private_task_id: Optional[str] = None,
        hints_used: int = 0,
        solution_text: Optional[str] = None,
        pattern_id: Optional[str] = None,
        photo_hashes: Optional[list[str]] = None,
    ) -> SubmissionDB:
        """Create a new submission.

        Pass year/etap/task_number for an OMJ task, or leave them None and pass
        private_task_id for a private task (ck_submissions_task_ref).
        """
        submission = SubmissionDB(
            id=id,
            user_id=user_id,
            year=year,
            etap=etap,
            task_number=task_number,
            private_task_id=private_task_id,
            hints_used=hints_used,
            pattern_id=pattern_id,
            images=images,
            solution_text=solution_text,
            photo_hashes=photo_hashes,
            score=score,
            feedback=feedback,
            status=status,
            error_message=error_message,
            issue_type=issue_type,
            abuse_score=abuse_score,
            scoring_meta=scoring_meta,
        )
        self.db.add(submission)
        self.db.commit()
        self.db.refresh(submission)
        logger.debug(
            f"Created submission {id} for user {mask_user_id(user_id)} "
            f"(issue_type={issue_type.value})"
        )
        return submission

    def get_by_id(self, submission_id: str) -> Optional[SubmissionDB]:
        """Get submission by ID."""
        return self.db.query(SubmissionDB).filter(SubmissionDB.id == submission_id).first()

    def get_user_submissions_for_task(
        self,
        user_id: str,
        year: str,
        etap: str,
        task_number: int,
    ) -> list[SubmissionDB]:
        """Get all submissions by a user for a specific task.

        Returns submissions ordered by timestamp descending (most recent first).
        Also marks stale pending/processing submissions as failed.
        """
        submissions = (
            self.db.query(SubmissionDB)
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.private_task_id.is_(None),
                SubmissionDB.year == year,
                SubmissionDB.etap == etap,
                SubmissionDB.task_number == task_number,
            )
            .order_by(SubmissionDB.timestamp.desc())
            .all()
        )

        # Mark stale submissions as failed
        self._mark_stale_submissions_failed(submissions)

        return submissions

    def _mark_stale_submissions_failed(self, submissions: list[SubmissionDB]) -> None:
        """Mark pending/processing submissions that are past timeout as failed."""
        now = datetime.now(timezone.utc)
        timeout_threshold = now - timedelta(seconds=SUBMISSION_TIMEOUT_SECONDS)
        updated = False

        for submission in submissions:
            if submission.status in (SubmissionStatus.PENDING, SubmissionStatus.PROCESSING):
                # Handle timezone-naive timestamps from DB
                submission_time = submission.timestamp
                if submission_time.tzinfo is None:
                    submission_time = submission_time.replace(tzinfo=timezone.utc)

                if submission_time < timeout_threshold:
                    submission.status = SubmissionStatus.FAILED
                    submission.error_message = "Przekroczono limit czasu przetwarzania. Spróbuj ponownie."
                    updated = True
                    logger.info(f"Marked stale submission {submission.id} as failed")

        if updated:
            self.db.commit()

    def get_user_progress(self, user_id: str) -> dict[str, int]:
        """Get best scores for all tasks by user.

        Returns a dict mapping task_key (e.g., "2024_etap1_3") to best score.
        Only includes tasks where the user has at least one submission.

        Uses efficient SQL aggregation instead of loading all submissions.
        """
        results = (
            self.db.query(
                SubmissionDB.year,
                SubmissionDB.etap,
                SubmissionDB.task_number,
                func.max(SubmissionDB.score).label("best_score"),
            )
            .filter(
                SubmissionDB.user_id == user_id,
                # Private tasks are not part of the OMJ progression graph
                SubmissionDB.private_task_id.is_(None),
                SubmissionDB.status == SubmissionStatus.COMPLETED,
                SubmissionDB.score.isnot(None),
            )
            .group_by(SubmissionDB.year, SubmissionDB.etap, SubmissionDB.task_number)
            .all()
        )

        return {
            f"{r.year}_{r.etap}_{r.task_number}": r.best_score
            for r in results
        }

    def get_task_stats(
        self,
        user_id: str,
        year: str,
        etap: str,
        task_number: int,
    ) -> tuple[int, int]:
        """Get submission count and highest score for a user's task.

        Returns (submission_count, highest_score).
        """
        submissions = self.get_user_submissions_for_task(user_id, year, etap, task_number)

        if not submissions:
            return (0, 0)

        completed = [s for s in submissions if s.status == SubmissionStatus.COMPLETED and s.score is not None]
        highest_score = max((s.score for s in completed), default=0)

        return (len(submissions), highest_score)

    def to_pydantic(self, db_submission: SubmissionDB) -> Submission:
        """Convert SQLAlchemy model to Pydantic model."""
        return Submission(
            id=db_submission.id,
            user_id=db_submission.user_id,
            year=db_submission.year,
            etap=db_submission.etap,
            task_number=db_submission.task_number,
            private_task_id=db_submission.private_task_id,
            hints_used=db_submission.hints_used or 0,
            pattern_id=db_submission.pattern_id,
            timestamp=ensure_utc(db_submission.timestamp),
            status=PydanticSubmissionStatus(db_submission.status.value),
            images=db_submission.images,
            solution_text=db_submission.solution_text,
            score=db_submission.score,
            feedback=db_submission.feedback,
            error_message=db_submission.error_message,
            issue_type=PydanticIssueType(db_submission.issue_type.value),
            abuse_score=db_submission.abuse_score,
            scoring_meta=db_submission.scoring_meta,
        )

    def to_pydantic_list(self, db_submissions: list[SubmissionDB]) -> list[Submission]:
        """Convert list of SQLAlchemy models to Pydantic models."""
        return [self.to_pydantic(s) for s in db_submissions]

    def update_status(
        self,
        submission_id: str,
        status: SubmissionStatus,
        error_message: Optional[str] = None,
        scoring_meta_update: Optional[dict] = None,
    ) -> Optional[SubmissionDB]:
        """Update submission status (``scoring_meta_update`` is merged into scoring_meta)."""
        submission = self.get_by_id(submission_id)
        if not submission:
            return None
        submission.status = status
        if error_message is not None:
            submission.error_message = error_message
        if scoring_meta_update:
            submission.scoring_meta = {**(submission.scoring_meta or {}), **scoring_meta_update}
        self.db.commit()
        self.db.refresh(submission)
        return submission

    def release_quota(self, submission_id: str, reason: str, error_message: str) -> list[str]:
        """FAILED with ``error_message`` and no longer counted toward the limits.

        For a submission we never graded through no fault of the student
        (queue full, spend cap, restart): the student keeps the slot, the
        history still shows what happened. The row lets go of its photos -
        never graded, and the student sends them again - and returns their
        paths for the caller to delete (retention.delete_unreferenced_uploads:
        an admin rerun can share them).
        """
        submission = self.get_by_id(submission_id)
        if not submission:
            return []
        freed = self._release(submission, reason, error_message)
        self.db.commit()
        return freed

    @staticmethod
    def _release(submission: SubmissionDB, reason: str, error_message: str) -> list[str]:
        freed = list(submission.images or [])
        submission.status = SubmissionStatus.FAILED
        submission.error_message = error_message
        submission.images = []
        submission.scoring_meta = {**(submission.scoring_meta or {}), QUOTA_RELEASED_KEY: reason}
        return freed

    def release_interrupted(self, grace_seconds: int, error_message: str) -> tuple[int, list[str]]:
        """At startup: release every PENDING/PROCESSING row older than ``grace_seconds``.

        Grading jobs are asyncio tasks of the single worker process, so a
        restart kills them all; their rows would otherwise stay PENDING and
        count as in flight for SUBMISSION_TIMEOUT_SECONDS, locking students
        out until _mark_stale_submissions_failed noticed them. Released with
        quota_released="restart". Returns (rows released, photo paths freed).
        """
        threshold = datetime.now(timezone.utc) - timedelta(seconds=grace_seconds)
        rows = (
            self.db.query(SubmissionDB)
            .filter(
                SubmissionDB.status.in_([SubmissionStatus.PENDING, SubmissionStatus.PROCESSING]),
                SubmissionDB.timestamp < threshold,
            )
            .all()
        )
        freed: list[str] = []
        for row in rows:
            freed.extend(self._release(row, "restart", error_message))
        self.db.commit()
        return len(rows), freed

    def update_result(
        self,
        submission_id: str,
        score: int,
        feedback: str,
        status: SubmissionStatus = SubmissionStatus.COMPLETED,
        issue_type: IssueType = IssueType.NONE,
        abuse_score: int = 0,
        scoring_meta: Optional[dict] = None,
    ) -> Optional[SubmissionDB]:
        """Update submission with final results."""
        submission = self.get_by_id(submission_id)
        if not submission:
            return None
        submission.status = status
        submission.score = score
        submission.feedback = feedback
        submission.issue_type = issue_type
        submission.abuse_score = abuse_score
        if scoring_meta is not None:
            submission.scoring_meta = scoring_meta
        self.db.commit()
        self.db.refresh(submission)
        return submission

    def attach_solution(
        self,
        submission: SubmissionDB,
        images: list[str],
        solution_text: Optional[str],
        hints_used: Optional[int] = None,
        photo_hashes: Optional[list[str]] = None,
    ) -> None:
        """Fill a reserved submission row in once its photos are on disk."""
        submission.images = images
        submission.solution_text = solution_text
        submission.photo_hashes = photo_hashes
        if hints_used is not None:
            submission.hints_used = hints_used
        self.db.commit()

    def count_user_in_flight(self, user_id: str) -> int:
        """Submissions of a user waiting for or in grading.

        Rows older than the longest grading can take are left out: a worker
        that died leaves them PENDING until someone opens the history, and they
        must not lock the user out until then. The window is the one after
        which such a row is marked stale (SUBMISSION_TIMEOUT_SECONDS: queue
        wait, primary and backup provider).
        """
        threshold = datetime.now(timezone.utc) - timedelta(seconds=SUBMISSION_TIMEOUT_SECONDS)
        return (
            self.db.query(func.count(SubmissionDB.id))
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.status.in_([SubmissionStatus.PENDING, SubmissionStatus.PROCESSING]),
                SubmissionDB.timestamp >= threshold,
            )
            .scalar()
        ) or 0

    def count_user_recent_submissions(self, user_id: str, hours: int = 24) -> int:
        """Count submissions by user in the last N hours (for rate limiting)."""
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        return (
            self.db.query(func.count(SubmissionDB.id))
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.timestamp >= threshold,
                counts_toward_limits(),
            )
            .scalar()
        ) or 0

    def get_user_rate_limit_info(
        self, user_id: str, hours: int = 24
    ) -> tuple[int, Optional[datetime]]:
        """Get rate limit info: (count, oldest_timestamp) for user submissions.

        Returns:
            Tuple of (count of recent submissions, timestamp of oldest submission in window).
            The oldest timestamp can be used to calculate when the rate limit resets.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = (
            self.db.query(
                func.count(SubmissionDB.id),
                func.min(SubmissionDB.timestamp),
            )
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.timestamp >= threshold,
                counts_toward_limits(),
            )
            .first()
        )
        count = result[0] or 0
        oldest = result[1]
        return count, oldest

    def get_user_submission_timestamps(
        self, user_id: str, hours: int = 24
    ) -> list[datetime]:
        """Ascending timestamps of a user's submissions inside the window.

        Only needed when a deleted-account carryover is in play, so the ordinary
        submit path never pays for it.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        rows = (
            self.db.query(SubmissionDB.timestamp)
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.timestamp >= threshold,
                counts_toward_limits(),
            )
            .order_by(SubmissionDB.timestamp)
            .all()
        )
        return [row[0] for row in rows]

    def get_all_submission_timestamps(self, hours: int = 24) -> list[datetime]:
        """Ascending timestamps of all submissions inside the window."""
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        rows = (
            self.db.query(SubmissionDB.timestamp)
            .filter(SubmissionDB.timestamp >= threshold, counts_toward_limits())
            .order_by(SubmissionDB.timestamp)
            .all()
        )
        return [row[0] for row in rows]

    def get_user_rate_limit_window(
        self, user_id: str, hours: int = 24
    ) -> tuple[int, Optional[datetime], Optional[datetime]]:
        """(count, oldest, newest) submission timestamps inside the window.

        Like get_user_rate_limit_info, but also returns the newest timestamp -
        needed when erasing an account, because that is when the last of the
        carried-over quota would have aged out had the account survived.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = (
            self.db.query(
                func.count(SubmissionDB.id),
                func.min(SubmissionDB.timestamp),
                func.max(SubmissionDB.timestamp),
            )
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.timestamp >= threshold,
                counts_toward_limits(),
            )
            .first()
        )
        return (result[0] or 0), result[1], result[2]

    def count_recent_submissions(self, hours: int = 24) -> int:
        """Count all submissions in the last N hours (for rate limiting)."""
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        return (
            self.db.query(func.count(SubmissionDB.id))
            .filter(SubmissionDB.timestamp >= threshold, counts_toward_limits())
            .scalar()
        ) or 0

    def get_global_rate_limit_info(self, hours: int = 24) -> tuple[int, Optional[datetime]]:
        """Get rate limit info: (count, oldest_timestamp) for all submissions.

        Returns:
            Tuple of (count of recent submissions, timestamp of oldest submission in window).
            The oldest timestamp can be used to calculate when the rate limit resets.
        """
        threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = (
            self.db.query(
                func.count(SubmissionDB.id),
                func.min(SubmissionDB.timestamp),
            )
            .filter(SubmissionDB.timestamp >= threshold, counts_toward_limits())
            .first()
        )
        count = result[0] or 0
        oldest = result[1]
        return count, oldest

    def delete_all_user_submissions(self, user_id: str) -> int:
        """Delete all submissions for a user.

        Used for E2E testing to reset rate limits.

        Returns:
            Number of submissions deleted.
        """
        count = (
            self.db.query(SubmissionDB)
            .filter(SubmissionDB.user_id == user_id)
            .delete()
        )
        self.db.commit()
        logger.info(f"Deleted {count} submissions for user {mask_user_id(user_id)}")
        return count

    def delete_all_submissions(self) -> int:
        """Delete all submissions.

        Used for E2E testing to reset the global rate limit.

        Returns:
            Number of submissions deleted.
        """
        count = self.db.query(SubmissionDB).delete()
        self.db.commit()
        logger.info(f"Deleted all {count} submissions")
        return count

    def get_all_submissions_paginated(
        self,
        offset: int = 0,
        limit: int = 20,
        user_id_filter: Optional[str] = None,
        status_filter: Optional[str] = None,
        issue_type_filter: Optional[str] = None,
    ) -> tuple[list[SubmissionDB], int]:
        """Get all submissions with pagination and filters.

        Used for admin panel to view all submissions across users.

        Args:
            offset: Number of records to skip
            limit: Maximum number of records to return
            user_id_filter: Filter by user_id (exact match)
            status_filter: Filter by status (pending/processing/completed/failed)
            issue_type_filter: Filter by issue_type (none/wrong_task/injection)

        Returns:
            Tuple of (submissions list, total count matching filters).
        """
        query = self.db.query(SubmissionDB)

        # Apply filters
        if user_id_filter:
            query = query.filter(SubmissionDB.user_id == user_id_filter)

        if status_filter:
            try:
                status_enum = SubmissionStatus(status_filter)
                query = query.filter(SubmissionDB.status == status_enum)
            except ValueError:
                # Invalid status, ignore filter
                pass

        if issue_type_filter:
            try:
                issue_type_enum = IssueType(issue_type_filter)
                query = query.filter(SubmissionDB.issue_type == issue_type_enum)
            except ValueError:
                # Invalid issue_type, ignore filter but log for debugging
                logger.debug(f"Invalid issue_type filter ignored: {issue_type_filter}")

        # Get total count before pagination
        total_count = query.count()

        # Apply ordering and pagination
        submissions = (
            query
            .order_by(SubmissionDB.timestamp.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        return submissions, total_count

    def get_user_submissions_paginated(
        self,
        user_id: str,
        offset: int = 0,
        limit: int = 20,
        year_filter: Optional[str] = None,
        etap_filter: Optional[str] = None,
        hide_errors: bool = False,
    ) -> tuple[list[SubmissionDB], int]:
        """Get user's submissions with pagination and filters.

        Used for "Moje rozwiązania" (My Solutions) panel.

        Args:
            user_id: User's Google sub
            offset: Number of records to skip
            limit: Maximum number of records to return
            year_filter: Filter by year (e.g., "2024")
            etap_filter: Filter by etap (etap1/etap2/etap3)
            hide_errors: If True, exclude failed submissions (default False)

        Returns:
            Tuple of (submissions list, total count matching filters).
        """
        query = self.db.query(SubmissionDB).filter(SubmissionDB.user_id == user_id)

        # Apply filters. A year/etap filter is an OMJ filter - private tasks
        # have neither, so they are excluded explicitly rather than by NULL
        # happening not to match.
        if year_filter or etap_filter:
            query = query.filter(SubmissionDB.private_task_id.is_(None))

        if year_filter:
            query = query.filter(SubmissionDB.year == year_filter)

        if etap_filter:
            query = query.filter(SubmissionDB.etap == etap_filter)

        if hide_errors:
            query = query.filter(SubmissionDB.status != SubmissionStatus.FAILED)

        # Get total count before pagination
        total_count = query.count()

        # Apply ordering and pagination
        submissions = (
            query
            .order_by(SubmissionDB.timestamp.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        return submissions, total_count

    def get_user_aggregate_stats(self, user_id: str) -> dict:
        """Get aggregate statistics for a user's submissions.

        Used for "Moje rozwiązania" dashboard stats cards.

        Args:
            user_id: User's Google sub

        Returns:
            Dictionary with:
            - total_submissions: Total number of submissions
            - completed_count: Number of completed submissions
            - failed_count: Number of failed submissions
            - pending_count: Number of pending/processing submissions
            - avg_score: Average score of completed submissions (None if no completed)
            - best_score: Highest score achieved (None if no completed)
            - tasks_attempted: Number of unique tasks attempted
            - tasks_mastered: Number of unique tasks with best_score >= mastery threshold
        """
        # Count by status
        status_counts = (
            self.db.query(
                SubmissionDB.status,
                func.count(SubmissionDB.id).label("count")
            )
            .filter(SubmissionDB.user_id == user_id)
            .group_by(SubmissionDB.status)
            .all()
        )

        status_map = {row.status: row.count for row in status_counts}
        total = sum(status_map.values())
        completed = status_map.get(SubmissionStatus.COMPLETED, 0)
        failed = status_map.get(SubmissionStatus.FAILED, 0)
        pending = (
            status_map.get(SubmissionStatus.PENDING, 0) +
            status_map.get(SubmissionStatus.PROCESSING, 0)
        )

        # Score stats (only for completed submissions with score)
        score_stats = (
            self.db.query(
                func.avg(SubmissionDB.score).label("avg_score"),
                func.max(SubmissionDB.score).label("best_score")
            )
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.status == SubmissionStatus.COMPLETED,
                SubmissionDB.score.isnot(None)
            )
            .first()
        )

        avg_score = round(score_stats.avg_score, 2) if score_stats.avg_score else None
        best_score = score_stats.best_score

        # Unique tasks attempted (any status): OMJ tasks plus private tasks
        omj_attempted = (
            self.db.query(SubmissionDB.year, SubmissionDB.etap, SubmissionDB.task_number)
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.private_task_id.is_(None),
            )
            .distinct()
            .count()
        )
        private_attempted = (
            self.db.query(SubmissionDB.private_task_id)
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.private_task_id.isnot(None),
            )
            .distinct()
            .count()
        )
        tasks_attempted = omj_attempted + private_attempted

        # Tasks mastered: best score >= mastery threshold per task
        # etap1: mastery = 2, etap2/etap3: mastery = 5
        # We use get_user_progress() which already calculates best scores
        user_progress = self.get_user_progress(user_id)
        tasks_mastered = 0
        for task_key, best in user_progress.items():
            # task_key format: "2024_etap1_3"
            parts = task_key.split("_")
            if len(parts) >= 2:
                etap = parts[1]
                # Mastery threshold: 2 for etap1, 5 for etap2/3
                threshold = 2 if etap == "etap1" else 5
                if best >= threshold:
                    tasks_mastered += 1

        # Private tasks are graded on the 0/2/5/6 ladder, mastery = 5
        private_best = (
            self.db.query(
                SubmissionDB.private_task_id,
                func.max(SubmissionDB.score).label("best_score"),
            )
            .filter(
                SubmissionDB.user_id == user_id,
                SubmissionDB.private_task_id.isnot(None),
                SubmissionDB.status == SubmissionStatus.COMPLETED,
                SubmissionDB.score.isnot(None),
            )
            .group_by(SubmissionDB.private_task_id)
            .all()
        )
        tasks_mastered += sum(1 for row in private_best if row.best_score >= 5)

        return {
            "total_submissions": total,
            "completed_count": completed,
            "failed_count": failed,
            "pending_count": pending,
            "avg_score": avg_score,
            "best_score": best_score,
            "tasks_attempted": tasks_attempted,
            "tasks_mastered": tasks_mastered,
        }
