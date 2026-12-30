"""Disputed grades: a student's message, the grader's second look and, if they
still disagree, a person's decision.

A message is one grade_disputes row. start() stores it as "checking" and runs
the model call as an in-process task (production: one worker), because a
second look takes as long as a grading; the page polls view(). A higher score
from the model (it can never lower one, app/ai/dispute_parsing.py) applies at
once. When it keeps a grade it has already kept for this student, the message
waits for an admin, who sets the score or keeps it in decide(), with or without
a note to the student.

The same rule as in OMJ appeals: only the submitted work counts. The prompt
(prompts/dispute_review.txt) tells the grader so.

Logs carry ids, statuses and sizes, never the message, the answer or the note.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from ..ai import AIProviderError, create_ai_provider
from ..ai.requests import GradeReview
from ..ai.parsing import is_unreadable_feedback, valid_scores
from ..ai.spend import check_spend_limit, grade_sized_in_flight_seconds
from ..config import settings
from ..db.models import AIUsageDB, GradeDisputeDB, IssueType, SubmissionDB, SubmissionStatus
from ..db.private_tasks import AIUsageRepository
from ..db.repositories import ensure_utc
from ..db.session import SessionLocal
from ..models import DISPUTE_MESSAGE_MAX, DISPUTE_NOTE_MAX, DisputeResult
from ..notifications import record_dispute_waiting
from ..private_tasks.service import record_failed_call, reserve_ai_calls
from ..scoring import get_max_score
from ..storage import get_solution_pdf_path, get_task_pdf_path
from ..uploads import normalize_solution_text

logger = logging.getLogger(__name__)

KIND_DISPUTE = "grade_dispute"  # ai_usage.kind; priced as a grading (ai/spend.py)
MESSAGES_PER_GRADE = 3
MESSAGE_MIN = 3

CHECKING = "checking"
ANSWERED = "answered"
WAITING = "waiting"
APPROVED = "approved"
REJECTED = "rejected"
FAILED = "failed"
OPEN_STATES = (CHECKING, WAITING)
LISTED_STATES = (WAITING, APPROVED, REJECTED)

# Rows younger than this at startup may still be finished by the old container;
# a second pass ends them once it has had this long to finish
RESTART_GRACE_SECONDS = 60

NOT_FOUND = "Nie znaleziono rozwiązania"
BUSY = "Ta ocena jest właśnie sprawdzana. Poczekaj na odpowiedź."
BUSY_ELSEWHERE = "Sprawdzam teraz inną Twoją pracę. Wyślij tę wiadomość, gdy przyjdzie tamta odpowiedź."
CLOSED = "Do tej oceny nie można już wysłać wiadomości."
NO_FILES = "Nie mamy już wszystkich plików tej pracy, więc nie da się jej sprawdzić ponownie."
# Instead of the model's answer: a flagged student is not told what was detected
# (see INJECTION_FEEDBACK and Submission.student_view)
FLAGGED_KEPT_ANSWER = (
    "Praca została sprawdzona jeszcze raz i ocena zostaje. "
    "Upewnij się, że zawiera wyłącznie rozwiązanie zadania, i wyślij ją ponownie."
)
FLAGGED_WAITING_ANSWER = "Praca została sprawdzona jeszcze raz. Program nie zmienił oceny."  # a person is next
# Replaces a comment that said the work could not be graded, when a person raised the score
PERSON_RAISED_FEEDBACK = "Pracę sprawdził człowiek i zmienił ocenę."
TOO_SHORT = "Napisz, z czym się nie zgadzasz."
TOO_LONG = f"Wiadomość jest za długa (maksymalnie {DISPUTE_MESSAGE_MAX} znaków)."
NOTE_TOO_LONG = f"Wiadomość dla ucznia jest za długa (maksymalnie {DISPUTE_NOTE_MAX} znaków)."

session_factory = SessionLocal  # tests replace it
_background: set[asyncio.Task] = set()


def spawn(coro) -> None:
    """Run ``coro`` in the background, keeping a reference so it is not GC'd."""
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ----------------------------------------------------------------------- state


def stale_after_seconds() -> int:
    """How long a check can take: the queue for a grading slot, then both providers."""
    return grade_sized_in_flight_seconds()


def _fail_checks_before(db: Session, moment: datetime) -> int:
    count = (
        db.query(GradeDisputeDB)
        .filter(GradeDisputeDB.status == CHECKING, GradeDisputeDB.created_at < moment)
        .update({"status": FAILED}, synchronize_session=False)
    )
    db.commit()
    return count


def _fail_stale(db: Session) -> int:
    return _fail_checks_before(db, _now() - timedelta(seconds=stale_after_seconds()))


async def release_interrupted() -> None:
    """At startup: checks a restart killed end as failed (they do not count).

    Most of them are younger than the grace, since a check takes under a minute,
    so what is still open after the grace and older than this process ends too.
    """
    started_at = _now()
    _release_before(started_at - timedelta(seconds=RESTART_GRACE_SECONDS))
    await asyncio.sleep(RESTART_GRACE_SECONDS)
    _release_before(started_at)


def _release_before(moment: datetime) -> None:
    """Never raises."""
    db = session_factory()
    try:
        count = _fail_checks_before(db, moment)
        if count:
            logger.info(f"Released {count} grade dispute(s) interrupted by the restart")
    except Exception as e:
        logger.error(f"Could not release interrupted grade disputes: {type(e).__name__}")
    finally:
        db.close()


def owned_submission(db: Session, submission_id: str, user_id: str) -> SubmissionDB:
    submission = db.get(SubmissionDB, submission_id)
    if submission is None or submission.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    return submission


def _rows(db: Session, submission_id: str) -> list[GradeDisputeDB]:
    return (
        db.query(GradeDisputeDB)
        .filter(GradeDisputeDB.submission_id == submission_id)
        .order_by(GradeDisputeDB.id)
        .all()
    )


def _messages_left(rows: list[GradeDisputeDB]) -> int:
    return max(0, MESSAGES_PER_GRADE - sum(1 for r in rows if r.status != FAILED))


def _person_next(earlier: list[GradeDisputeDB]) -> bool:
    """Whether a person decides if the model keeps the grade in answer to the next message.

    Once it has already kept it, or when that message is the last one.
    """
    return any(r.status == ANSWERED for r in earlier) or _messages_left(earlier) <= 1


def _is_closed(submission: SubmissionDB, rows: list[GradeDisputeDB]) -> bool:
    """No more messages: nothing to raise, all used, or a person has decided."""
    return (
        submission.status != SubmissionStatus.COMPLETED
        or submission.score is None
        or submission.score >= get_max_score(submission.etap)
        or _messages_left(rows) == 0
        or any(r.decided_at for r in rows)
    )


def serialize_message(row: GradeDisputeDB) -> dict:
    return {
        "id": row.id,
        "message": row.message,
        "answer": row.answer,
        "status": row.status,
        "score_before": row.score_before,
        "new_score": row.proposed_score,
        "by_person": row.decided_at is not None,
        "note": row.decision_note,
        "created_at": ensure_utc(row.created_at).isoformat(),
    }


def view(db: Session, submission: SubmissionDB) -> dict:
    """What the student sees under a grade."""
    _fail_stale(db)
    rows = _rows(db, submission.id)
    # A failed message is shown only while it is the last one (to send it again)
    shown = [r for i, r in enumerate(rows) if r.status != FAILED or i == len(rows) - 1]
    return {
        "submission_id": submission.id,
        "score": submission.score,
        "max_score": get_max_score(submission.etap),
        "messages": [serialize_message(r) for r in shown],
        "person_next": _person_next(rows),
        "can_send": not _is_closed(submission, rows) and not any(r.status in OPEN_STATES for r in rows),
        "dispute_state": next((r.status for r in reversed(rows) if r.status in LISTED_STATES), None),
    }


def dispute_states(db: Session, submission_ids: list[str]) -> dict[str, str]:
    """Submission id -> "waiting" / "approved" / "rejected" for the history lists.

    A plain answer is not a state: nothing changed and nothing is pending.
    """
    if not submission_ids:
        return {}
    rows = (
        db.query(GradeDisputeDB.submission_id, GradeDisputeDB.status)
        .filter(
            GradeDisputeDB.submission_id.in_(submission_ids),
            GradeDisputeDB.status.in_(LISTED_STATES),
        )
        .order_by(GradeDisputeDB.id)
        .all()
    )
    return {submission_id: state for submission_id, state in rows}  # the latest one wins


# --------------------------------------------------------------------- student


def clean_message(raw: str) -> str:
    message = normalize_solution_text(raw) or ""
    if len(message) < MESSAGE_MIN:
        raise HTTPException(status_code=422, detail=TOO_SHORT)
    if len(message) > DISPUTE_MESSAGE_MAX:
        raise HTTPException(status_code=422, detail=TOO_LONG)
    return message


def build_review(submission: SubmissionDB, message: str, history: list[dict]) -> GradeReview:
    """The grading's own material plus the grade; 409 when a file is gone."""
    gone = HTTPException(status_code=status.HTTP_409_CONFLICT, detail=NO_FILES)
    image_paths = [settings.uploads_dir / relative for relative in submission.images or []]
    if any(not path.is_file() for path in image_paths) or not (image_paths or submission.solution_text):
        raise gone
    common = {
        "score": submission.score,
        "max_score": get_max_score(submission.etap),
        "feedback": submission.feedback or "",
        "message": message,
        "image_paths": image_paths,
        "solution_text": submission.solution_text,
        "issue_type": submission.issue_type.value,
        "history": history,
    }
    if submission.private_task_id:
        # The text it was graded against, not what the student edited it to since
        snapshot = (submission.scoring_meta or {}).get("task_snapshot") or {}
        task = submission.private_task
        content = snapshot.get("content") or (task.content if task else None)
        if not content:
            raise gone
        title = snapshot.get("title") or (task.title if task else "")
        return GradeReview(task_title=title, task_content=content, **common)
    task_pdf = get_task_pdf_path(submission.year, submission.etap)
    if not task_pdf or not task_pdf.exists():
        raise gone
    solution_pdf = get_solution_pdf_path(submission.year, submission.etap)
    return GradeReview(
        etap=submission.etap,
        task_number=submission.task_number,
        task_pdf_path=task_pdf,
        solution_pdf_path=solution_pdf if solution_pdf and solution_pdf.exists() else None,
        **common,
    )


def _history(rows: list[GradeDisputeDB]) -> list[dict]:
    return [{"message": r.message, "answer": r.answer} for r in rows if r.answer]


def _checking_elsewhere(db: Session, row: GradeDisputeDB, user_id: str) -> bool:
    return (
        db.query(GradeDisputeDB.id)
        .join(SubmissionDB, SubmissionDB.id == GradeDisputeDB.submission_id)
        .filter(SubmissionDB.user_id == user_id, GradeDisputeDB.status == CHECKING, GradeDisputeDB.id != row.id)
        .first()
        is not None
    )


def start(db: Session, submission: SubmissionDB, raw_message: str, is_allowlisted: bool) -> None:
    """Store the message and start the check; HTTPException when it cannot be sent."""
    message = clean_message(raw_message)
    _fail_stale(db)
    rows = _rows(db, submission.id)
    if any(r.status in OPEN_STATES for r in rows):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=BUSY)
    if _is_closed(submission, rows):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=CLOSED)
    build_review(submission, message, [])  # refuses a work whose files are gone

    # The open row first: of two parallel requests the index lets one through
    row = GradeDisputeDB(
        submission_id=submission.id, message=message, status=CHECKING,
        score_before=submission.score, created_at=_now(),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=BUSY)
    try:
        # One check at a time per student: they share the slots with everybody's
        # gradings. Counted after the insert, like the limits in reserve_ai_calls.
        if _checking_elsewhere(db, row, submission.user_id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=BUSY_ELSEWHERE)
        [usage] = reserve_ai_calls(
            db, submission.user_id, KIND_DISPUTE, {KIND_DISPUTE},
            settings.rate_limit_disputes_per_user_per_day, is_allowlisted,
        )
    except Exception:
        # Without a task running the row would block the student until it goes stale
        db.rollback()
        db.delete(row)
        db.commit()
        raise
    # An earlier message that got no answer is replaced by this one
    for old in rows:
        if old.status == FAILED:
            db.delete(old)
    db.commit()
    logger.info(f"[Dispute {row.id}] Started for submission {submission.id}, message_chars={len(message)}")
    spawn(run(row.id, usage.id))


async def run(dispute_id: int, usage_id: int) -> None:
    """The model call of one message. Never raises: every outcome ends on the row."""
    from ..websocket.handler import _grading_semaphore

    db = session_factory()
    # Until the model is called a failure is ours and gives the daily slot back
    ai_called = False
    try:
        # As heavy as a grading, so it takes one of the same slots
        semaphore = _grading_semaphore()
        await asyncio.wait_for(semaphore.acquire(), timeout=settings.ai_grading_queue_timeout)
        try:
            review = _prepare(db, dispute_id)
            if review is None:
                _release_usage(db, usage_id)
                return
            provider = create_ai_provider()
            ai_called = True
            result = await provider.review_grade(review)
        finally:
            semaphore.release()
        _save(db, dispute_id, usage_id, result)
    except Exception as e:
        if isinstance(e, (AIProviderError, HTTPException, asyncio.TimeoutError)):
            logger.warning(f"[Dispute {dispute_id}] Failed: {type(e).__name__}")
        else:
            logger.exception(f"[Dispute {dispute_id}] Crashed: {type(e).__name__}")
        try:
            db.rollback()
            row = db.get(GradeDisputeDB, dispute_id)
            if row is not None and row.status == CHECKING:
                row.status = FAILED
                db.commit()
            if not ai_called:
                _release_usage(db, usage_id)
            elif isinstance(e, AIProviderError):
                record_failed_call(db, db.get(AIUsageDB, usage_id), e)
        except Exception as write_error:
            logger.error(f"[Dispute {dispute_id}] Could not record the failure: {type(write_error).__name__}")
            db.rollback()
    finally:
        db.close()


def _release_usage(db: Session, usage_id: int) -> None:
    usage = db.get(AIUsageDB, usage_id)
    if usage is not None:
        AIUsageRepository(db).release([usage])


def _prepare(db: Session, dispute_id: int) -> Optional[GradeReview]:
    """What to send, read once a slot is free; None when there is nothing left to check."""
    row = db.get(GradeDisputeDB, dispute_id)
    if row is None or row.status != CHECKING:
        logger.info(f"[Dispute {dispute_id}] Gone or settled while queued, nothing sent")
        return None
    earlier = [r for r in _rows(db, row.submission_id) if r.id < row.id]
    review = build_review(row.submission, row.message, _history(earlier))
    # Again: the cap may have been reached while this one waited for a slot
    check_spend_limit(db)
    # The model call takes as long as a grading: no transaction stays open meanwhile
    db.commit()
    return review


def _save(db: Session, dispute_id: int, usage_id: int, result: DisputeResult) -> None:
    db.expire_all()
    usage = db.get(AIUsageDB, usage_id)
    if usage is not None:
        usage.meta = result.meta or None
        db.commit()
    # The account or the submission may have been deleted during the call
    row = db.get(GradeDisputeDB, dispute_id)
    if row is None or row.status != CHECKING:
        logger.info(f"[Dispute {dispute_id}] Gone or settled meanwhile, nothing saved")
        return
    submission = row.submission
    if submission.score != row.score_before:
        # Changed meanwhile: the answer is about a grade that is no longer there
        row.status = FAILED
        db.commit()
        logger.info(f"[Dispute {dispute_id}] The grade changed meanwhile, answer dropped")
        return
    if result.raises:
        row.answer = result.answer
        row.status = APPROVED
        row.proposed_score = result.score
        _raise_score(submission, result.score, result.answer)
    else:
        earlier = [r for r in _rows(db, submission.id) if r.id < row.id]
        row.status = WAITING if _person_next(earlier) else ANSWERED
        row.answer = result.answer
        if submission.issue_type == IssueType.INJECTION:
            row.answer = FLAGGED_WAITING_ANSWER if row.status == WAITING else FLAGGED_KEPT_ANSWER
    db.commit()
    if row.status == WAITING:
        record_dispute_waiting()
    logger.info(f"[Dispute {dispute_id}] {row.status}, answer_chars={len(result.answer)}")


def _raise_score(submission: SubmissionDB, score: int, feedback: str) -> None:
    """The new score; the first one stays in scoring_meta["before_dispute"].

    ``feedback`` replaces the comment only when that says the work could not be graded.
    """
    before = {"score": submission.score, "issue_type": submission.issue_type.value}
    if submission.issue_type != IssueType.NONE or is_unreadable_feedback(submission.feedback):
        before["feedback"] = submission.feedback
        submission.feedback = feedback
        submission.issue_type = IssueType.NONE
        submission.abuse_score = 0
    submission.score = score
    # A second change must not overwrite what the grader first gave
    submission.scoring_meta = {"before_dispute": before, **(submission.scoring_meta or {})}


# ----------------------------------------------------------------------- admin


def higher_scores(submission: SubmissionDB) -> list[int]:
    """What an admin can raise the grade to: the rest of the stage's ladder."""
    current = submission.score or 0
    return sorted(s for s in valid_scores(submission.etap or "etap2") if s > current)


def list_for_admin(db: Session, waiting_only: bool, limit: int = 50) -> list[GradeDisputeDB]:
    """Waiting ones oldest first; otherwise the latest messages of any kind."""
    query = db.query(GradeDisputeDB).options(
        joinedload(GradeDisputeDB.submission).joinedload(SubmissionDB.user),
        joinedload(GradeDisputeDB.submission).joinedload(SubmissionDB.private_task),
    )
    if waiting_only:
        query = query.filter(GradeDisputeDB.status == WAITING).order_by(GradeDisputeDB.id)
    else:
        query = query.order_by(GradeDisputeDB.id.desc())
    return query.limit(limit).all()


def graded_feedback(row: GradeDisputeDB) -> Optional[str]:
    """The comment the disputed grade came with, also after _raise_score() replaced it."""
    before = (row.submission.scoring_meta or {}).get("before_dispute") or {}
    if before.get("feedback") and before.get("score") == row.score_before:
        return before["feedback"]
    return row.submission.feedback


def decide(
    db: Session, dispute_id: int, score: Optional[int], raw_note: Optional[str], admin_email: Optional[str]
) -> GradeDisputeDB:
    """Apply an admin's click: a higher ``score``, or None to keep the grade.

    ``raw_note``: what the student reads next to the decision; blank means none.
    404 for an unknown id, 409 when it is not waiting any more, 422 for a note
    that is too long or a score that is not higher or not on the stage's ladder.
    """
    note = normalize_solution_text(raw_note)
    if note and len(note) > DISPUTE_NOTE_MAX:
        raise HTTPException(status_code=422, detail=NOTE_TOO_LONG)
    row = db.query(GradeDisputeDB).filter(GradeDisputeDB.id == dispute_id).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nie znaleziono prośby")
    if row.status != WAITING:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ta prośba jest już rozpatrzona.")
    if score is not None:
        if score not in higher_scores(row.submission):
            db.rollback()
            raise HTTPException(status_code=422, detail="Tej pracy nie można dać takiej oceny.")
        _raise_score(row.submission, score, PERSON_RAISED_FEEDBACK)
        row.proposed_score = score
    row.status = APPROVED if score is not None else REJECTED
    row.decided_at = _now()
    row.decided_by = admin_email
    row.decision_note = note
    db.commit()
    logger.info(f"[Dispute {row.id}] {row.status} for submission {row.submission_id}, note_chars={len(note or '')}")
    return row
